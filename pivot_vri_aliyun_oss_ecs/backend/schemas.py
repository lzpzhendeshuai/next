# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Dict, Optional, List
from pydantic import BaseModel, Field


class UploadCompleteRequest(BaseModel):
    object_keys: Dict[str, Optional[str]] = Field(..., description="band name to OSS object key")


class MachineParams(BaseModel):
    span_length_m: float = 55.0
    span_count: int = 1
    sprinkler_spacing_m: float = 3.0
    first_sprinkler_radius_m: float = 3.0
    sector_deg: float = 1.0
    spray_radius_m: float = 4.5
    radial_width_m: float = 3.0
    rotation_time_100_hr: float = 24.0
    speed_levels_percent: List[float] = [40, 60, 80, 100]
    pwm_period_s: float = 30.0
    duty_levels_percent: List[float] = [0, 25, 50, 75, 100]
    min_effective_duty_percent: float = 5.0
    target_standard_depth_100_mm: float = 12.0
    flow_mode: str = "auto"
    fixed_flow_lpm: float = 2.0
    weighting_mode: str = "gaussian"
    center_x: float = 0.0
    center_y: float = 0.0


class RemoteSensingParams(BaseModel):
    reflectance_scale: float = 10000.0
    coordinate_mode: str = "geotiff"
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


class CreateJobRequest(BaseModel):
    project_name: str = "pivot_vri_project"
    object_keys: Dict[str, Optional[str]]
    machine: MachineParams = MachineParams()
    remote_sensing: RemoteSensingParams = RemoteSensingParams()


class CreateJobResponse(BaseModel):
    job_id: str
    status: str
    message: str
