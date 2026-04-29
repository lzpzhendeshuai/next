# -*- coding: utf-8 -*-
"""
VRI core algorithms for center-pivot prescription generation.
This module is independent from Streamlit and can run inside an ECS worker.

Input: aligned single-band GeoTIFF paths for Red/Green/RedEdge/NIR, optional Blue/Thermal.
Output: polar prescription matrix, speed table, sprinkler PWM table, zip package.
"""
from __future__ import annotations

import io
import math
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import rasterio
from rasterio.windows import Window

ProgressFn = Optional[Callable[[float, str], None]]


@dataclass
class MachineConfig:
    span_length_m: float = 55.0
    span_count: int = 1
    sprinkler_spacing_m: float = 3.0
    first_sprinkler_radius_m: float = 3.0
    sector_deg: float = 1.0
    spray_radius_m: float = 4.5
    radial_width_m: float = 3.0
    rotation_time_100_hr: float = 24.0
    speed_levels_percent: List[float] = None
    pwm_period_s: float = 30.0
    duty_levels_percent: List[float] = None
    min_effective_duty_percent: float = 5.0
    target_standard_depth_100_mm: float = 12.0
    flow_mode: str = "auto"  # auto or fixed
    fixed_flow_lpm: float = 2.0
    weighting_mode: str = "gaussian"  # gaussian or uniform
    center_x: float = 0.0
    center_y: float = 0.0

    def __post_init__(self):
        if self.speed_levels_percent is None:
            self.speed_levels_percent = [40, 60, 80, 100]
        if self.duty_levels_percent is None:
            self.duty_levels_percent = [0, 25, 50, 75, 100]


@dataclass
class RemoteSensingConfig:
    reflectance_scale: float = 10000.0
    coordinate_mode: str = "geotiff"  # geotiff or local
    pixel_size_m: float = 0.5
    sample_step: int = 5
    stats_sample_step: int = 20
    block_size: int = 1024
    ndvi_threshold: float = 0.25
    max_depth_mm: float = 30.0
    min_depth_mm: float = 0.0
    p_low: float = 5.0
    p_high: float = 95.0
    w_ndvi: float = 0.30
    w_ndre: float = 0.30
    w_gndvi: float = 0.20
    w_evi: float = 0.10
    w_thermal: float = 0.40
    thermal_is_celsius: bool = True
    use_manual_cwsi: bool = False
    wet_temp_c: float = 22.0
    dry_temp_c: float = 38.0
    stretch_stress: bool = False
    non_veg_to_zero: bool = True


def safe_div(num: np.ndarray, den: np.ndarray, eps: float = 1e-6) -> np.ndarray:
    out = np.full(num.shape, np.nan, dtype=np.float32)
    mask = np.isfinite(num) & np.isfinite(den) & (np.abs(den) > eps)
    out[mask] = num[mask] / den[mask]
    return out


def iter_windows(width: int, height: int, block_size: int) -> Iterable[Window]:
    for row_off in range(0, height, block_size):
        for col_off in range(0, width, block_size):
            yield Window(
                col_off=col_off,
                row_off=row_off,
                width=min(block_size, width - col_off),
                height=min(block_size, height - row_off),
            )


def read_window_band(src, window: Window, scale: float = 1.0, sample_step: int = 1, convert_to_float: bool = True) -> np.ndarray:
    arr = src.read(1, window=window)
    if convert_to_float:
        arr = arr.astype(np.float32)
        if src.nodata is not None:
            arr[arr == src.nodata] = np.nan
        arr[~np.isfinite(arr)] = np.nan
        if scale and abs(scale - 1.0) > 1e-12:
            arr = arr / float(scale)
    if sample_step > 1:
        arr = arr[::sample_step, ::sample_step]
    return arr.astype(np.float32, copy=False)


def window_xy_arrays(src, window: Window, arr_shape: Tuple[int, int], sample_step: int, rs_cfg: RemoteSensingConfig) -> Tuple[np.ndarray, np.ndarray]:
    h, w = arr_shape
    rows = int(window.row_off) + np.arange(0, int(window.height), sample_step)[:h]
    cols = int(window.col_off) + np.arange(0, int(window.width), sample_step)[:w]
    cc, rr = np.meshgrid(cols, rows)

    if rs_cfg.coordinate_mode == "geotiff":
        transform = src.transform
        x = transform.c + transform.a * (cc + 0.5) + transform.b * (rr + 0.5)
        y = transform.f + transform.d * (cc + 0.5) + transform.e * (rr + 0.5)
    else:
        px = float(rs_cfg.pixel_size_m)
        x = (cc + 0.5) * px
        y = (src.height - rr - 0.5) * px
    return x.astype(np.float32), y.astype(np.float32)


def robust_norm_by_percentile(x: np.ndarray, p_low: float, p_high: float, inverse: bool = False) -> np.ndarray:
    out = (x - p_low) / max(p_high - p_low, 1e-6)
    out = np.clip(out, 0.0, 1.0)
    if inverse:
        out = 1.0 - out
    return out.astype(np.float32)


def compute_indices_from_bands(red, green, rededge, nir, blue=None):
    ndvi = safe_div(nir - red, nir + red)
    ndre = safe_div(nir - rededge, nir + rededge)
    gndvi = safe_div(nir - green, nir + green)
    if blue is not None:
        evi = safe_div(2.5 * (nir - red), nir + 6.0 * red - 7.5 * blue + 1.0)
        evi_name = "EVI"
    else:
        evi = safe_div(2.5 * (nir - red), nir + 2.4 * red + 1.0)
        evi_name = "EVI2"
    return ndvi, ndre, gndvi, evi, evi_name


def validate_raster_shapes(paths: Dict[str, Optional[str]]) -> dict:
    required = ["red", "green", "rededge", "nir"]
    for key in required:
        if not paths.get(key):
            raise ValueError(f"缺少必选波段：{key}")

    meta = {}
    ref_shape = None
    ref_transform = None
    ref_crs = None
    ref_res = None
    warnings = []

    for key, path in paths.items():
        if not path:
            continue
        with rasterio.open(path) as src:
            shape = (src.height, src.width)
            if ref_shape is None:
                ref_shape = shape
                ref_transform = src.transform
                ref_crs = src.crs
                ref_res = src.res
                meta = {
                    "width": src.width,
                    "height": src.height,
                    "crs": str(src.crs) if src.crs else "None",
                    "transform": str(src.transform),
                    "res": src.res,
                    "bounds": tuple(src.bounds),
                    "warnings": warnings,
                }
            else:
                if shape != ref_shape:
                    raise ValueError(f"{key} 影像尺寸 {shape} 与参考影像 {ref_shape} 不一致，请先重采样对齐。")
                if src.res != ref_res:
                    warnings.append(f"{key} 像元大小 {src.res} 与参考影像 {ref_res} 不一致，建议先统一重采样。")
                if src.crs != ref_crs:
                    warnings.append(f"{key} 坐标系与参考影像不一致，建议先统一投影。")
                if src.transform != ref_transform:
                    warnings.append(f"{key} 仿射变换与参考影像不完全一致，若波段未严格配准，指数计算会有偏差。")
    return meta


def generate_sprinklers(cfg: MachineConfig) -> pd.DataFrame:
    total_radius = cfg.span_length_m * cfg.span_count
    radii = np.arange(cfg.first_sprinkler_radius_m, total_radius + 0.001, cfg.sprinkler_spacing_m, dtype=float)
    omega_100 = 2.0 * math.pi / (cfg.rotation_time_100_hr * 60.0)

    if cfg.flow_mode == "auto":
        flows = cfg.target_standard_depth_100_mm * omega_100 * radii * cfg.radial_width_m
        flows = np.maximum(flows, 0.01)
    else:
        flows = np.full_like(radii, cfg.fixed_flow_lpm, dtype=float)

    return pd.DataFrame({
        "sprinkler_id": [f"P{i + 1:03d}" for i in range(len(radii))],
        "radius_m": radii,
        "flow_lpm": flows,
        "spray_radius_m": cfg.spray_radius_m,
        "radial_width_m": cfg.radial_width_m,
    })


def sector_table(cfg: MachineConfig) -> pd.DataFrame:
    starts = np.arange(0.0, 360.0, cfg.sector_deg)
    ends = np.minimum(starts + cfg.sector_deg, 360.0)
    mids = (starts + ends) / 2.0
    return pd.DataFrame({
        "sector_id": np.arange(1, len(starts) + 1),
        "angle_start_deg": starts,
        "angle_end_deg": ends,
        "angle_mid_deg": mids,
    })


def collect_index_percentiles(paths: Dict[str, Optional[str]], rs_cfg: RemoteSensingConfig, progress: ProgressFn = None) -> pd.DataFrame:
    samples: Dict[str, List[np.ndarray]] = {"NDVI": [], "NDRE": [], "GNDVI": [], "EVI": [], "EVI2": [], "Tc_C": []}
    max_samples_per_index = 600_000

    with rasterio.open(paths["red"]) as red_src, \
         rasterio.open(paths["green"]) as green_src, \
         rasterio.open(paths["rededge"]) as rededge_src, \
         rasterio.open(paths["nir"]) as nir_src:

        blue_src = rasterio.open(paths["blue"]) if paths.get("blue") else None
        thermal_src = rasterio.open(paths["thermal"]) if paths.get("thermal") else None
        windows = list(iter_windows(red_src.width, red_src.height, rs_cfg.block_size))

        try:
            for idx, window in enumerate(windows, start=1):
                red = read_window_band(red_src, window, rs_cfg.reflectance_scale, rs_cfg.stats_sample_step)
                green = read_window_band(green_src, window, rs_cfg.reflectance_scale, rs_cfg.stats_sample_step)
                rededge = read_window_band(rededge_src, window, rs_cfg.reflectance_scale, rs_cfg.stats_sample_step)
                nir = read_window_band(nir_src, window, rs_cfg.reflectance_scale, rs_cfg.stats_sample_step)
                blue = read_window_band(blue_src, window, rs_cfg.reflectance_scale, rs_cfg.stats_sample_step) if blue_src is not None else None

                ndvi, ndre, gndvi, evi, evi_name = compute_indices_from_bands(red, green, rededge, nir, blue)
                veg = np.isfinite(ndvi) & (ndvi >= rs_cfg.ndvi_threshold)

                if np.any(veg):
                    for name, arr in [("NDVI", ndvi), ("NDRE", ndre), ("GNDVI", gndvi), (evi_name, evi)]:
                        vals = arr[veg & np.isfinite(arr)]
                        if vals.size:
                            if vals.size > 10000:
                                pick = np.linspace(0, vals.size - 1, 10000).astype(int)
                                vals = vals[pick]
                            samples[name].append(vals.astype(np.float32, copy=False))

                    if thermal_src is not None:
                        tc = read_window_band(thermal_src, window, 1.0, rs_cfg.stats_sample_step)
                        if not rs_cfg.thermal_is_celsius:
                            tc = tc - 273.15
                        vals = tc[veg & np.isfinite(tc)]
                        if vals.size:
                            if vals.size > 10000:
                                pick = np.linspace(0, vals.size - 1, 10000).astype(int)
                                vals = vals[pick]
                            samples["Tc_C"].append(vals.astype(np.float32, copy=False))

                if progress:
                    progress(idx / len(windows) * 0.35, f"第一遍抽样估算分位数：{idx}/{len(windows)} 块")

                for key, arrs in samples.items():
                    total = sum(a.size for a in arrs)
                    if total > max_samples_per_index:
                        samples[key] = [np.concatenate(arrs)[:: max(1, total // max_samples_per_index)]]
        finally:
            if blue_src is not None:
                blue_src.close()
            if thermal_src is not None:
                thermal_src.close()

    records = []
    for name, arrs in samples.items():
        if not arrs:
            continue
        vals = np.concatenate(arrs)
        vals = vals[np.isfinite(vals)]
        if vals.size < 10:
            continue
        records.append({
            "index": name,
            "p_low": float(np.nanpercentile(vals, rs_cfg.p_low)),
            "p_high": float(np.nanpercentile(vals, rs_cfg.p_high)),
            "p05": float(np.nanpercentile(vals, 5)),
            "p50": float(np.nanpercentile(vals, 50)),
            "p95": float(np.nanpercentile(vals, 95)),
            "mean": float(np.nanmean(vals)),
            "sample_n": int(vals.size),
        })
    return pd.DataFrame(records)


def _stats_lookup(stats_df: pd.DataFrame, index_name: str) -> Optional[Tuple[float, float]]:
    sub = stats_df[stats_df["index"] == index_name]
    if sub.empty:
        return None
    return float(sub.iloc[0]["p_low"]), float(sub.iloc[0]["p_high"])


def process_big_raster_to_polar(paths: Dict[str, Optional[str]], cfg: MachineConfig, rs_cfg: RemoteSensingConfig,
                                sprinklers: pd.DataFrame, sectors: pd.DataFrame, stats_df: pd.DataFrame,
                                progress: ProgressFn = None) -> pd.DataFrame:
    n_sectors = len(sectors)
    n_sprinklers = len(sprinklers)
    sum_depth_weight = np.zeros((n_sectors, n_sprinklers), dtype=np.float64)
    sum_weight = np.zeros((n_sectors, n_sprinklers), dtype=np.float64)

    weights_cfg = {
        "NDVI": rs_cfg.w_ndvi,
        "NDRE": rs_cfg.w_ndre,
        "GNDVI": rs_cfg.w_gndvi,
        "EVI": rs_cfg.w_evi,
        "EVI2": rs_cfg.w_evi,
        "CWSI": rs_cfg.w_thermal,
    }

    stat_ranges = {name: _stats_lookup(stats_df, name) for name in ["NDVI", "NDRE", "GNDVI", "EVI", "EVI2", "Tc_C"]}
    evi_name = "EVI" if paths.get("blue") else "EVI2"

    if paths.get("thermal") and rs_cfg.use_manual_cwsi:
        twet, tdry = rs_cfg.wet_temp_c, rs_cfg.dry_temp_c
    elif paths.get("thermal") and stat_ranges.get("Tc_C") is not None:
        tc_row = stats_df[stats_df["index"] == "Tc_C"].iloc[0]
        twet, tdry = float(tc_row["p05"]), float(tc_row["p95"])
    else:
        twet, tdry = np.nan, np.nan

    with rasterio.open(paths["red"]) as red_src, \
         rasterio.open(paths["green"]) as green_src, \
         rasterio.open(paths["rededge"]) as rededge_src, \
         rasterio.open(paths["nir"]) as nir_src:

        blue_src = rasterio.open(paths["blue"]) if paths.get("blue") else None
        thermal_src = rasterio.open(paths["thermal"]) if paths.get("thermal") else None
        windows = list(iter_windows(red_src.width, red_src.height, rs_cfg.block_size))
        rmax = cfg.span_length_m * cfg.span_count
        radii = sprinklers["radius_m"].to_numpy(dtype=np.float32)
        spray_radii = sprinklers["spray_radius_m"].to_numpy(dtype=np.float32)

        try:
            for idx, window in enumerate(windows, start=1):
                red = read_window_band(red_src, window, rs_cfg.reflectance_scale, rs_cfg.sample_step)
                green = read_window_band(green_src, window, rs_cfg.reflectance_scale, rs_cfg.sample_step)
                rededge = read_window_band(rededge_src, window, rs_cfg.reflectance_scale, rs_cfg.sample_step)
                nir = read_window_band(nir_src, window, rs_cfg.reflectance_scale, rs_cfg.sample_step)
                blue = read_window_band(blue_src, window, rs_cfg.reflectance_scale, rs_cfg.sample_step) if blue_src is not None else None

                ndvi, ndre, gndvi, evi, _ = compute_indices_from_bands(red, green, rededge, nir, blue)
                veg = np.isfinite(ndvi) & (ndvi >= rs_cfg.ndvi_threshold)
                stress_sum = np.zeros(ndvi.shape, dtype=np.float32)
                wsum = np.zeros(ndvi.shape, dtype=np.float32)

                for name, arr in [("NDVI", ndvi), ("NDRE", ndre), ("GNDVI", gndvi), (evi_name, evi)]:
                    stat = stat_ranges.get(name)
                    w = float(weights_cfg.get(name, 0.0))
                    if stat is None or w <= 0:
                        continue
                    layer = robust_norm_by_percentile(arr, stat[0], stat[1], inverse=True)
                    valid = veg & np.isfinite(layer)
                    stress_sum[valid] += w * layer[valid]
                    wsum[valid] += w

                if thermal_src is not None:
                    tc = read_window_band(thermal_src, window, 1.0, rs_cfg.sample_step)
                    if not rs_cfg.thermal_is_celsius:
                        tc = tc - 273.15
                    if np.isfinite(twet) and np.isfinite(tdry) and abs(tdry - twet) > 1e-6:
                        cwsi = np.clip((tc - twet) / (tdry - twet), 0.0, 1.0).astype(np.float32)
                        valid = veg & np.isfinite(cwsi)
                        w = float(rs_cfg.w_thermal)
                        stress_sum[valid] += w * cwsi[valid]
                        wsum[valid] += w

                score = np.full(ndvi.shape, np.nan, dtype=np.float32)
                ok = veg & (wsum > 0)
                score[ok] = stress_sum[ok] / np.maximum(wsum[ok], 1e-6)
                score = np.clip(score, 0.0, 1.0)

                if rs_cfg.stretch_stress:
                    vals = score[ok & np.isfinite(score)]
                    if vals.size > 20:
                        lo = np.nanpercentile(vals, 2)
                        hi = np.nanpercentile(vals, 98)
                        if abs(hi - lo) > 1e-6:
                            score = np.clip((score - lo) / (hi - lo), 0.0, 1.0)

                water_mm = rs_cfg.min_depth_mm + score * (rs_cfg.max_depth_mm - rs_cfg.min_depth_mm)
                if rs_cfg.non_veg_to_zero:
                    water_mm[~veg] = 0.0
                water_mm[~np.isfinite(water_mm)] = 0.0

                x, y = window_xy_arrays(red_src, window, water_mm.shape, rs_cfg.sample_step, rs_cfg)
                dx = x - cfg.center_x
                dy = y - cfg.center_y
                r = np.sqrt(dx * dx + dy * dy).astype(np.float32)
                theta = (np.degrees(np.arctan2(dy, dx)) + 360.0) % 360.0
                sector_idx = np.floor(theta / cfg.sector_deg).astype(np.int32)
                sector_idx = np.clip(sector_idx, 0, n_sectors - 1)

                valid_base = np.isfinite(water_mm) & np.isfinite(r) & (r <= rmax)
                if not np.any(valid_base):
                    if progress:
                        progress(0.35 + idx / len(windows) * 0.60, f"第二遍分块生成处方矩阵：{idx}/{len(windows)} 块")
                    continue

                for j in range(n_sprinklers):
                    ri = radii[j]
                    sr = spray_radii[j]
                    radial_dist = np.abs(r - ri)
                    mask = valid_base & (radial_dist <= sr)
                    if not np.any(mask):
                        continue
                    if cfg.weighting_mode == "uniform":
                        ww = np.ones(np.count_nonzero(mask), dtype=np.float32)
                    else:
                        sigma = max(float(sr) / 2.0, 1e-6)
                        ww = np.exp(-0.5 * (radial_dist[mask] / sigma) ** 2).astype(np.float32)

                    sec = sector_idx[mask]
                    depth = water_mm[mask].astype(np.float32, copy=False)
                    np.add.at(sum_depth_weight[:, j], sec, depth * ww)
                    np.add.at(sum_weight[:, j], sec, ww)

                if progress:
                    progress(0.35 + idx / len(windows) * 0.60, f"第二遍分块生成处方矩阵：{idx}/{len(windows)} 块")
        finally:
            if blue_src is not None:
                blue_src.close()
            if thermal_src is not None:
                thermal_src.close()

    target_mm = np.divide(sum_depth_weight, sum_weight, out=np.zeros_like(sum_depth_weight), where=sum_weight > 0)

    records = []
    for s_idx, sec in sectors.iterrows():
        for j, sp in sprinklers.iterrows():
            records.append({
                "sector_id": int(sec["sector_id"]),
                "angle_start_deg": float(sec["angle_start_deg"]),
                "angle_end_deg": float(sec["angle_end_deg"]),
                "angle_mid_deg": float(sec["angle_mid_deg"]),
                "sprinkler_id": sp["sprinkler_id"],
                "radius_m": float(sp["radius_m"]),
                "flow_lpm": float(sp["flow_lpm"]),
                "radial_width_m": float(sp["radial_width_m"]),
                "target_mm": float(target_mm[s_idx, j]),
            })
    if progress:
        progress(0.97, "正在整理处方矩阵和控制表...")
    return pd.DataFrame(records)


def select_sector_speed_and_duty(polar_df: pd.DataFrame, cfg: MachineConfig) -> Tuple[pd.DataFrame, pd.DataFrame]:
    omega_100 = 2.0 * math.pi / (cfg.rotation_time_100_hr * 60.0)
    speed_levels = sorted(cfg.speed_levels_percent)
    duty_levels = np.array(sorted(cfg.duty_levels_percent), dtype=float)

    out_records = []
    speed_records = []

    for sector_id, g in polar_df.groupby("sector_id", sort=True):
        candidate_stats = []
        for spd in speed_levels:
            omega = omega_100 * spd / 100.0
            duty = (
                g["target_mm"].to_numpy(dtype=float)
                * omega
                * g["radius_m"].to_numpy(dtype=float)
                * g["radial_width_m"].to_numpy(dtype=float)
                / np.maximum(g["flow_lpm"].to_numpy(dtype=float), 1e-6)
            )
            p95 = float(np.nanpercentile(duty, 95)) if len(duty) else 0.0
            pmax = float(np.nanmax(duty)) if len(duty) else 0.0
            candidate_stats.append((spd, p95, pmax))

        feasible = [item for item in candidate_stats if item[1] <= 1.0]
        selected_speed = max([item[0] for item in feasible]) if feasible else min(speed_levels)
        sec_meta = g.iloc[0]
        speed_records.append({
            "sector_id": int(sector_id),
            "angle_start_deg": float(sec_meta["angle_start_deg"]),
            "angle_end_deg": float(sec_meta["angle_end_deg"]),
            "angle_mid_deg": float(sec_meta["angle_mid_deg"]),
            "target_mean_mm": float(g["target_mm"].mean()),
            "target_p95_mm": float(g["target_mm"].quantile(0.95)),
            "speed_percent": float(selected_speed),
        })

        omega = omega_100 * selected_speed / 100.0
        for _, row in g.iterrows():
            raw_duty = row["target_mm"] * omega * row["radius_m"] * row["radial_width_m"] / max(row["flow_lpm"], 1e-6)
            raw_duty_percent = float(np.clip(raw_duty * 100.0, 0.0, 100.0))
            if raw_duty_percent < cfg.min_effective_duty_percent:
                quantized = 0.0
            else:
                quantized = float(duty_levels[np.argmin(np.abs(duty_levels - raw_duty_percent))])
            on_seconds = cfg.pwm_period_s * quantized / 100.0
            off_seconds = cfg.pwm_period_s - on_seconds
            out_records.append({
                "sector_id": int(sector_id),
                "angle_start_deg": float(row["angle_start_deg"]),
                "angle_end_deg": float(row["angle_end_deg"]),
                "angle_mid_deg": float(row["angle_mid_deg"]),
                "speed_percent": float(selected_speed),
                "sprinkler_id": row["sprinkler_id"],
                "radius_m": float(row["radius_m"]),
                "flow_lpm": float(row["flow_lpm"]),
                "radial_width_m": float(row["radial_width_m"]),
                "target_mm": float(row["target_mm"]),
                "raw_duty_percent": raw_duty_percent,
                "duty_percent": quantized,
                "on_seconds": float(on_seconds),
                "off_seconds": float(off_seconds),
            })

    return pd.DataFrame(out_records), pd.DataFrame(speed_records)


def make_wide_matrix(control_long: pd.DataFrame) -> pd.DataFrame:
    base = control_long[["sector_id", "angle_start_deg", "angle_end_deg", "speed_percent"]].drop_duplicates()
    pivot = control_long.pivot_table(index="sector_id", columns="sprinkler_id", values="duty_percent", aggfunc="mean").reset_index()
    out = base.merge(pivot, on="sector_id", how="left")
    return out.sort_values("sector_id")


def df_to_csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig")


def make_zip(files: Dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, content in files.items():
            zf.writestr(filename, content)
    return buffer.getvalue()


def run_prescription(paths: Dict[str, Optional[str]], machine: MachineConfig, rs: RemoteSensingConfig,
                     progress: ProgressFn = None) -> Tuple[Dict[str, bytes], dict]:
    meta = validate_raster_shapes(paths)
    sprinklers = generate_sprinklers(machine)
    sectors = sector_table(machine)
    stats_df = collect_index_percentiles(paths, rs, progress=progress)
    if stats_df.empty:
        raise ValueError("无法从影像中提取有效植被像元，请检查反射率缩放系数、NDVI 阈值和波段顺序。")
    polar_df = process_big_raster_to_polar(paths, machine, rs, sprinklers, sectors, stats_df, progress=progress)
    control_long, speed_df = select_sector_speed_and_duty(polar_df, machine)
    control_wide = make_wide_matrix(control_long)
    summary = pd.DataFrame([
        {"item": "width", "value": meta["width"]},
        {"item": "height", "value": meta["height"]},
        {"item": "block_size", "value": rs.block_size},
        {"item": "sample_step", "value": rs.sample_step},
        {"item": "stats_sample_step", "value": rs.stats_sample_step},
        {"item": "sector_deg", "value": machine.sector_deg},
        {"item": "sprinkler_count", "value": len(sprinklers)},
        {"item": "sector_count", "value": len(sectors)},
        {"item": "blue_used", "value": bool(paths.get("blue"))},
        {"item": "thermal_used", "value": bool(paths.get("thermal"))},
        {"item": "coordinate_mode", "value": rs.coordinate_mode},
        {"item": "center_x", "value": machine.center_x},
        {"item": "center_y", "value": machine.center_y},
    ])
    files = {
        "01_sprinkler_parameters.csv": df_to_csv_bytes(sprinklers),
        "02_polar_target_depth.csv": df_to_csv_bytes(polar_df),
        "03_sector_speed_prescription.csv": df_to_csv_bytes(speed_df),
        "04_sprinkler_control_long.csv": df_to_csv_bytes(control_long),
        "05_duty_matrix_wide.csv": df_to_csv_bytes(control_wide),
        "06_index_percentile_stats.csv": df_to_csv_bytes(stats_df),
        "07_run_summary.csv": df_to_csv_bytes(summary),
    }
    zip_bytes = make_zip(files)
    files["pivot_vri_outputs.zip"] = zip_bytes
    meta["warnings"] = meta.get("warnings", [])
    return files, meta
