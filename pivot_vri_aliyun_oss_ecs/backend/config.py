# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass
class Settings:
    redis_url: str = os.getenv("REDIS_URL", "redis://redis:6379/0")
    data_dir: str = os.getenv("DATA_DIR", "/data")
    oss_bucket: str = os.getenv("OSS_BUCKET", "")
    oss_region: str = os.getenv("OSS_REGION", "oss-cn-hangzhou")
    oss_endpoint: str = os.getenv("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
    oss_internal_endpoint: str = os.getenv("OSS_INTERNAL_ENDPOINT", "")
    oss_access_key_id: str = os.getenv("OSS_ACCESS_KEY_ID", "")
    oss_access_key_secret: str = os.getenv("OSS_ACCESS_KEY_SECRET", "")
    oss_role_arn: str = os.getenv("OSS_ROLE_ARN", "")
    oss_role_session_name: str = os.getenv("OSS_ROLE_SESSION_NAME", "pivot-vri-web")
    oss_sts_duration_seconds: int = int(os.getenv("OSS_STS_DURATION_SECONDS", "3600"))
    raw_prefix: str = os.getenv("RAW_PREFIX", "raw")
    result_prefix: str = os.getenv("RESULT_PREFIX", "results")
    enable_cog: bool = os.getenv("ENABLE_COG", "false").lower() in {"1", "true", "yes", "y"}
    cors_allow_origins: str = os.getenv("CORS_ALLOW_ORIGINS", "*")

    @property
    def oss_read_endpoint(self) -> str:
        return self.oss_internal_endpoint or self.oss_endpoint


settings = Settings()
