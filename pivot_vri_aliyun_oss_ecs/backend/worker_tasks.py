# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, Optional

from rq import get_current_job

from config import settings
from oss_utils import download_object, upload_bytes
from vri_core import MachineConfig, RemoteSensingConfig, run_prescription


def _progress(pct: float, message: str):
    job = get_current_job()
    if job is not None:
        job.meta["progress"] = max(0, min(100, int(pct * 100)))
        job.meta["message"] = message
        job.save_meta()


def _maybe_cog(src_path: str, out_path: str) -> str:
    """Optional GeoTIFF -> COG conversion. If GDAL is unavailable, fallback to original."""
    if not settings.enable_cog:
        return src_path
    try:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "gdal_translate", src_path, out_path,
            "-of", "COG",
            "-co", "COMPRESS=DEFLATE",
            "-co", "BLOCKSIZE=512",
            "-co", "BIGTIFF=IF_SAFER",
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return out_path
    except Exception as e:
        _progress(0.10, f"COG 转换失败，改用原始 GeoTIFF：{e}")
        return src_path


def _download_band(job_dir: Path, band: str, key: Optional[str]) -> Optional[str]:
    if not key:
        return None
    suffix = Path(key).suffix or ".tif"
    local = job_dir / "raw" / f"{band}{suffix}"
    _progress(0.03, f"正在从 OSS 下载 {band}：{key}")
    download_object(key, str(local))
    cog = job_dir / "cog" / f"{band}_cog.tif"
    return _maybe_cog(str(local), str(cog))


def run_vri_job(job_payload: Dict) -> Dict:
    """RQ background task executed on ECS worker."""
    job = get_current_job()
    job_id = job.id if job else f"manual_{int(time.time())}"
    job_dir = Path(settings.data_dir) / "jobs" / job_id
    result_key = f"{settings.result_prefix}/{job_id}/pivot_vri_outputs.zip"
    meta_key = f"{settings.result_prefix}/{job_id}/job_meta.json"

    try:
        _progress(0.01, "任务已启动，准备下载影像到 ECS 本地缓存")
        job_dir.mkdir(parents=True, exist_ok=True)
        object_keys = job_payload["object_keys"]
        paths = {
            "red": _download_band(job_dir, "red", object_keys.get("red")),
            "green": _download_band(job_dir, "green", object_keys.get("green")),
            "rededge": _download_band(job_dir, "rededge", object_keys.get("rededge")),
            "nir": _download_band(job_dir, "nir", object_keys.get("nir")),
            "blue": _download_band(job_dir, "blue", object_keys.get("blue")),
            "thermal": _download_band(job_dir, "thermal", object_keys.get("thermal")),
        }
        _progress(0.12, "影像已缓存到 ECS，开始分块计算处方图")

        machine = MachineConfig(**job_payload["machine"])
        rs = RemoteSensingConfig(**job_payload["remote_sensing"])

        def cb(pct, msg):
            # Map algorithm progress to 12-95%.
            _progress(0.12 + pct * 0.83, msg)

        files, meta = run_prescription(paths, machine, rs, progress=cb)
        _progress(0.96, "正在上传结果 ZIP 到 OSS")
        upload_bytes(result_key, files["pivot_vri_outputs.zip"], content_type="application/zip")

        job_meta = {
            "job_id": job_id,
            "project_name": job_payload.get("project_name", ""),
            "result_key": result_key,
            "raster_meta": meta,
            "finished_at": time.time(),
        }
        upload_bytes(meta_key, json.dumps(job_meta, ensure_ascii=False, indent=2).encode("utf-8"), content_type="application/json")
        _progress(1.0, "任务完成，结果已上传 OSS")
        return {"result_key": result_key, "meta_key": meta_key}
    except Exception as e:
        _progress(0.0, f"任务失败：{e}")
        raise
    finally:
        # Keep results in OSS; local cache can be removed to save ECS disk.
        if os.getenv("KEEP_LOCAL_CACHE", "false").lower() not in {"1", "true", "yes"}:
            shutil.rmtree(job_dir, ignore_errors=True)
