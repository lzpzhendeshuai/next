# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import time
from typing import Dict
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from redis import Redis
from rq import Queue
from rq.job import Job

from config import settings
from oss_utils import assume_upload_role, presigned_download_url
from schemas import CreateJobRequest, CreateJobResponse, UploadCompleteRequest
from worker_tasks import run_vri_job

app = FastAPI(title="Pivot VRI Aliyun OSS + ECS API", version="1.0.0")

origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins if origins else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

redis_conn = Redis.from_url(settings.redis_url)
queue = Queue("vri", connection=redis_conn, default_timeout=24 * 3600)


def upload_session_key(session_id: str) -> str:
    return f"upload_session:{session_id}"


@app.get("/health")
def health():
    return {"ok": True, "time": time.time()}


@app.get("/api/oss/sts")
def get_oss_sts(prefix: str = Query("raw/", description="OSS prefix allowed for upload")):
    try:
        return assume_upload_role(prefix=prefix)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/uploads/{session_id}/complete")
def upload_complete(session_id: str, req: UploadCompleteRequest):
    # Store object keys from browser OSS upload so Streamlit can query them.
    redis_conn.set(upload_session_key(session_id), json.dumps(req.object_keys, ensure_ascii=False), ex=24 * 3600)
    return {"ok": True, "session_id": session_id, "object_keys": req.object_keys}


@app.get("/api/uploads/{session_id}")
def get_upload_session(session_id: str):
    raw = redis_conn.get(upload_session_key(session_id))
    if not raw:
        return {"ready": False, "object_keys": {}}
    return {"ready": True, "object_keys": json.loads(raw)}


@app.post("/api/jobs", response_model=CreateJobResponse)
def create_job(req: CreateJobRequest):
    # Validate required keys early.
    required = ["red", "green", "rededge", "nir"]
    missing = [k for k in required if not req.object_keys.get(k)]
    if missing:
        raise HTTPException(status_code=400, detail="缺少必选波段 object_key：" + ", ".join(missing))
    payload = req.model_dump()
    job = queue.enqueue(run_vri_job, payload, job_timeout=24 * 3600, result_ttl=7 * 24 * 3600, failure_ttl=7 * 24 * 3600)
    job.meta["progress"] = 0
    job.meta["message"] = "任务已进入队列"
    job.save_meta()
    return CreateJobResponse(job_id=job.id, status="queued", message="任务已创建，ECS Worker 将在后台计算。")


@app.get("/api/jobs/{job_id}/status")
def job_status(job_id: str):
    try:
        job = Job.fetch(job_id, connection=redis_conn)
    except Exception:
        raise HTTPException(status_code=404, detail="任务不存在")

    status = job.get_status(refresh=True)
    resp: Dict = {
        "job_id": job_id,
        "status": status,
        "progress": job.meta.get("progress", 0),
        "message": job.meta.get("message", ""),
    }
    if job.is_finished:
        resp["result"] = job.result
        if isinstance(job.result, dict) and job.result.get("result_key"):
            resp["download_url"] = presigned_download_url(job.result["result_key"], expires=3600)
    if job.is_failed:
        resp["error"] = str(job.exc_info)[-3000:] if job.exc_info else "unknown error"
    return resp


@app.get("/api/jobs/{job_id}/download")
def job_download(job_id: str):
    try:
        job = Job.fetch(job_id, connection=redis_conn)
    except Exception:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not job.is_finished or not isinstance(job.result, dict) or not job.result.get("result_key"):
        raise HTTPException(status_code=400, detail="任务尚未完成或没有结果文件")
    return {"download_url": presigned_download_url(job.result["result_key"], expires=3600)}
