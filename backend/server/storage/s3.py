"""S3 兼容对象存储实现:全程走 AK/SK SigV4 鉴权,适配私有空间(七牛 S3 / MinIO / AWS S3)。

boto3 为同步调用,统一 asyncio.to_thread 包装,不阻塞事件循环。
"""

import asyncio

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .base import StorageError, normalize_key


class S3ObjectStorage:
    def __init__(
        self,
        access_key: str,
        secret_key: str,
        bucket: str,
        endpoint_url: str,
        region: str = "",
        prefix: str = "agent/",
        client=None,
    ):
        if client is None and not (access_key and secret_key and bucket and endpoint_url):
            raise StorageError(
                "S3 storage is not configured: S3_ACCESS_KEY / S3_SECRET_KEY / S3_BUCKET / S3_ENDPOINT_URL is missing"
            )
        if not bucket:
            raise StorageError("S3 storage is not configured: S3_BUCKET is missing")
        self._bucket = bucket
        self.prefix = prefix if prefix.endswith("/") else prefix + "/"
        self._client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region or None,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            # boto3 新版默认开启 flexible checksum,第三方 S3 兼容服务需关闭以免 put 报校验错
            config=Config(
                signature_version="s3v4",
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    async def aclose(self) -> None:
        await asyncio.to_thread(self._client.close)

    def full_key(self, logical: str) -> str:
        if logical.startswith(self.prefix):
            return normalize_key(logical, self.prefix)
        logical = logical.lstrip("/")
        if ".." in logical.split("/"):
            raise StorageError(f"invalid logical key: {logical!r}")
        return normalize_key(f"{self.prefix}{logical}", self.prefix)

    async def put(self, key: str, data: bytes) -> None:
        key = normalize_key(key, self.prefix)
        try:
            await asyncio.to_thread(self._client.put_object, Bucket=self._bucket, Key=key, Body=data)
        except Exception as e:
            raise StorageError(f"s3 upload failed for {key}: {e}") from e

    async def get(self, key: str) -> bytes:
        key = normalize_key(key, self.prefix)

        def _get() -> bytes:
            resp = self._client.get_object(Bucket=self._bucket, Key=key)
            return resp["Body"].read()

        try:
            return await asyncio.to_thread(_get)
        except Exception as e:
            raise StorageError(f"s3 download failed for {key}: {e}") from e

    async def exists(self, key: str) -> bool:
        key = normalize_key(key, self.prefix)

        def _exists() -> bool:
            try:
                self._client.head_object(Bucket=self._bucket, Key=key)
                return True
            except ClientError as e:
                code = str(e.response.get("Error", {}).get("Code", ""))
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if code in ("404", "NoSuchKey", "NotFound") or status == 404:
                    return False
                raise

        try:
            return await asyncio.to_thread(_exists)
        except Exception as e:
            raise StorageError(f"s3 exists check failed for {key}: {e}") from e

    async def delete(self, key: str) -> None:
        key = normalize_key(key, self.prefix)
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except Exception as e:
            raise StorageError(f"s3 delete failed for {key}: {e}") from e

    async def list(self, prefix_key: str) -> list[str]:
        def _list() -> list[str]:
            keys: list[str] = []
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix_key):
                keys.extend(obj["Key"] for obj in page.get("Contents", []))
            return keys

        try:
            return await asyncio.to_thread(_list)
        except Exception as e:
            raise StorageError(f"s3 list failed for {prefix_key}: {e}") from e
