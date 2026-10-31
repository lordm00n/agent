"""storage 模块:完整 key 校验、前缀强制、本地实现的读写契约。"""

import pytest

from server.storage.base import StorageError, normalize_key
from server.storage.local import LocalObjectStorage
from server.storage.qiniu import QiniuObjectStorage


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


# 七牛 list:SDK 7.x 返回 (ret, eof, info) 三元组,ret['items'] 才是文件列表;
# 按四元组解包会在保存草稿刷新 manifest 时报 not enough values to unpack
async def test_qiniu_list_unpacks_sdk_triple(monkeypatch):
    import qiniu

    class FakeInfo:
        status_code = 200

    class FakeBucketManager:
        def __init__(self, auth):
            pass

        def list(self, bucket, prefix=None, limit=None):
            assert prefix == "agent/skills/s1/drafts/d1/files"
            return {"items": [{"key": "agent/skills/s1/drafts/d1/files/SKILL.md"}]}, True, FakeInfo()

    monkeypatch.setattr(qiniu, "BucketManager", FakeBucketManager)
    storage = QiniuObjectStorage("ak", "sk", "lordmoon-space")
    assert await storage.list("agent/skills/s1/drafts/d1/files") == [
        "agent/skills/s1/drafts/d1/files/SKILL.md"
    ]


# 七牛未配置 AK/SK:构造即明确报未配置,不等到上传时神秘失败(spec 验收)
def test_qiniu_requires_credentials():
    with pytest.raises(StorageError, match="not configured"):
        QiniuObjectStorage("", "", "lordmoon-space")
