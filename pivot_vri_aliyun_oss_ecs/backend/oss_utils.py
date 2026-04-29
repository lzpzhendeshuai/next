# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

import oss2
from aliyunsdkcore.client import AcsClient
from aliyunsdksts.request.v20150401.AssumeRoleRequest import AssumeRoleRequest

from config import settings


def _require_oss_env():
    missing = []
    for name, value in [
        ("OSS_BUCKET", settings.oss_bucket),
        ("OSS_ACCESS_KEY_ID", settings.oss_access_key_id),
        ("OSS_ACCESS_KEY_SECRET", settings.oss_access_key_secret),
    ]:
        if not value:
            missing.append(name)
    if missing:
        raise RuntimeError("缺少 OSS 配置环境变量：" + ", ".join(missing))


def get_bucket(endpoint: Optional[str] = None) -> oss2.Bucket:
    _require_oss_env()
    auth = oss2.Auth(settings.oss_access_key_id, settings.oss_access_key_secret)
    return oss2.Bucket(auth, endpoint or settings.oss_read_endpoint, settings.oss_bucket)


def assume_upload_role(prefix: str = "raw/") -> Dict:
    """Return STS credentials for browser direct multipart upload to OSS.

    The role policy limits upload to the requested prefix. In production, prefix should
    include user_id/project_id/session_id to isolate permissions.
    """
    _require_oss_env()
    if not settings.oss_role_arn:
        raise RuntimeError("缺少 OSS_ROLE_ARN，无法签发前端直传 STS 临时凭证。")

    region_id = settings.oss_region.replace("oss-", "") if settings.oss_region.startswith("oss-") else settings.oss_region
    client = AcsClient(settings.oss_access_key_id, settings.oss_access_key_secret, region_id)
    req = AssumeRoleRequest()
    req.set_accept_format("json")
    req.set_RoleArn(settings.oss_role_arn)
    req.set_RoleSessionName(settings.oss_role_session_name)
    req.set_DurationSeconds(settings.oss_sts_duration_seconds)

    # Least-privilege policy for browser upload and read metadata under a prefix.
    resource_prefix = prefix.strip("/") + "/*"
    policy = {
        "Version": "1",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "oss:PutObject",
                    "oss:InitiateMultipartUpload",
                    "oss:UploadPart",
                    "oss:CompleteMultipartUpload",
                    "oss:AbortMultipartUpload",
                    "oss:ListParts",
                    "oss:GetObject"
                ],
                "Resource": [f"acs:oss:*:*:{settings.oss_bucket}/{resource_prefix}"]
            }
        ]
    }
    import json
    req.set_Policy(json.dumps(policy, ensure_ascii=False))
    resp = client.do_action_with_exception(req)
    data = json.loads(resp.decode("utf-8"))
    cred = data["Credentials"]
    return {
        "accessKeyId": cred["AccessKeyId"],
        "accessKeySecret": cred["AccessKeySecret"],
        "stsToken": cred["SecurityToken"],
        "expiration": cred["Expiration"],
        "bucket": settings.oss_bucket,
        "region": settings.oss_region,
        "endpoint": settings.oss_endpoint,
        "prefix": prefix,
    }


def download_object(key: str, local_path: str) -> str:
    bucket = get_bucket()
    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    bucket.get_object_to_file(key, local_path)
    return local_path


def upload_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    bucket = get_bucket()
    bucket.put_object(key, data, headers={"Content-Type": content_type})
    return key


def upload_file(key: str, local_path: str, content_type: str = "application/octet-stream") -> str:
    bucket = get_bucket()
    bucket.put_object_from_file(key, local_path, headers={"Content-Type": content_type})
    return key


def presigned_download_url(key: str, expires: int = 3600) -> str:
    bucket = get_bucket(endpoint=settings.oss_endpoint)
    return bucket.sign_url("GET", key, expires)


def object_exists(key: str) -> bool:
    bucket = get_bucket()
    try:
        return bucket.object_exists(key)
    except Exception:
        return False
