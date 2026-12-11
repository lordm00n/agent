"""storage 模块:完整 key 校验、前缀强制、本地与 S3 实现的读写契约。"""

import io

import pytest
from botocore.exceptions import ClientError

from server.storage.base import StorageError, normalize_key
from server.storage.local import LocalObjectStorage
from server.storage.s3 import S3ObjectStorage


class _FakeS3Client:
    """内存 S3 fake:模拟 boto3 client 的 put/get/head/delete 与分页 list_objects_v2。"""

    def __init__(self):
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes):
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {}

    def delete_object(self, Bucket: str, Key: str):
        self.objects.pop((Bucket, Key), None)

    def get_paginator(self, name: str):
        assert name == "list_objects_v2"
        objects = self.objects

        class _Paginator:
            def paginate(self, Bucket: str, Prefix: str):
                matched = sorted(k for (b, k) in objects if b == Bucket and k.startswith(Prefix))
                # 分两页返回,验证翻页聚合逻辑
                mid = max(1, len(matched) // 2) if matched else 0
                if not matched:
                    yield {}
                else:
                    yield {"Contents": [{"Key": k} for k in matched[:mid]]}
                    if matched[mid:]:
                        yield {"Contents": [{"Key": k} for k in matched[mid:]]}

        return _Paginator()


# 正常 key:以 agent/ 开头且无越界段时原样规范化
def test_normalize_key_accepts_prefixed_key():
    assert normalize_key("agent/skills/a/artifact.tar.gz") == "agent/skills/a/artifact.tar.gz"


# 越界 key:`..`、绝对路径、错前缀必须被拒(沙箱/前端不得借此读任意对象)
@pytest.mark.parametrize("key", ["agent/../secret", "/agent/skills/x", "other/skills/x", "agent//../x"])
def test_normalize_key_rejects_escape_and_wrong_prefix(key):
    with pytest.raises(StorageError):
        normalize_key(key)


# full_key:逻辑路径自动拼 agent/ 前缀,DB 里存的因此永远是完整 key
def test_local_storage_full_key_prepends_prefix(tmp_path):
    storage = LocalObjectStorage(tmp_path)
    assert storage.full_key("skills/s1/versions/v1/artifact.tar.gz") == "agent/skills/s1/versions/v1/artifact.tar.gz"


# 本地实现往返:put→exists→get→list→delete 全链路一致
async def test_local_storage_roundtrip(tmp_path):
    storage = LocalObjectStorage(tmp_path)
    key = storage.full_key("skills/s1/versions/v1/artifact.tar.gz")
    await storage.put(key, b"payload")
    assert await storage.exists(key) is True
    assert await storage.get(key) == b"payload"
    assert await storage.list("agent/skills/s1") == [key]
    await storage.delete(key)
    assert await storage.exists(key) is False


# 读不存在对象:报 StorageError 而不是裸露文件系统异常
async def test_local_storage_get_missing_raises(tmp_path):
    storage = LocalObjectStorage(tmp_path)
    with pytest.raises(StorageError):
        await storage.get("agent/skills/missing/artifact.tar.gz")


# S3 必填配置缺失:AK/SK/bucket/endpoint 任一缺失构造即明确报错
@pytest.mark.parametrize(
    "args",
    [
        ("", "sk", "my-bucket", "https://s3.example.com"),
        ("ak", "", "my-bucket", "https://s3.example.com"),
        ("ak", "sk", "", "https://s3.example.com"),
        ("ak", "sk", "my-bucket", ""),
    ],
)
def test_s3_requires_credentials_and_endpoint(args):
    with pytest.raises(StorageError, match="not configured"):
        S3ObjectStorage(*args)


# S3 实现往返:put→exists→get→list(含分页)→delete 全链路一致,不存在的对象 exists 返回 False
async def test_s3_storage_roundtrip():
    storage = S3ObjectStorage("ak", "sk", "my-bucket", "https://s3.example.com", client=_FakeS3Client())
    k1 = storage.full_key("skills/s1/drafts/d1/files/SKILL.md")
    k2 = storage.full_key("skills/s1/drafts/d1/files/README.md")
    assert await storage.exists(k1) is False
    await storage.put(k1, b"skill-body")
    await storage.put(k2, b"readme-body")
    assert await storage.exists(k1) is True
    assert await storage.get(k1) == b"skill-body"
    assert await storage.list("agent/skills/s1/drafts/d1/files") == sorted([k1, k2])
    await storage.delete(k1)
    assert await storage.exists(k1) is False


# S3 读不存在对象与非 404 错误:统一收敛为 StorageError,不向外裸露 boto3 异常
async def test_s3_storage_wraps_errors():
    fake = _FakeS3Client()
    storage = S3ObjectStorage("ak", "sk", "my-bucket", "https://s3.example.com", client=fake)
    with pytest.raises(StorageError, match="s3 download failed"):
        await storage.get("agent/skills/missing/artifact.tar.gz")

    def _forbidden(**kwargs):
        raise ClientError({"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject")

    fake.head_object = _forbidden
    with pytest.raises(StorageError, match="s3 exists check failed"):
        await storage.exists("agent/skills/s1/artifact.tar.gz")


# S3 默认构造:验证真实 boto3 client 与 SigV4 / checksum Config 兼容当前 SDK 版本
def test_s3_builds_real_boto3_client():
    storage = S3ObjectStorage(
        access_key="ak",
        secret_key="sk",
        bucket="my-bucket",
        endpoint_url="https://s3.cn-south-1.qiniucs.com",
        region="cn-south-1",
    )
    assert storage._client.meta.endpoint_url == "https://s3.cn-south-1.qiniucs.com"
    assert storage._client.meta.region_name == "cn-south-1"
