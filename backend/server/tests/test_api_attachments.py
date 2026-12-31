"""图片附件上传/读取端点与带 attachment_ids 发起 Run 的 API 集成测试。"""

import io

import httpx
from PIL import Image

from server.api.app import create_app
from server.api.deps import get_current_user
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta
from server.tests.helpers import MemoryObjectStorage, auth_bypass


def _png_bytes(size=(300, 150)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (40, 100, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _gif_bytes() -> bytes:
    f1 = Image.new("RGB", (60, 40), (20, 20, 20)).convert("P")
    f2 = Image.new("RGB", (60, 40), (200, 200, 200)).convert("P")
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=300, loop=0)
    return buf.getvalue()


class _RecordingLLM:
    def __init__(self):
        self.seen_messages: list[list[dict]] = []

    async def stream(self, messages, tools):
        self.seen_messages.append([dict(m) for m in messages])
        yield TextDelta(content="收到图片")
        yield Finish(reason="stop")


# 未配置 S3 时上传接口显式返回 503(不做本地磁盘静默回退),鉴权拦截未登录请求 401
async def test_upload_requires_auth_and_returns_503_without_s3(session_factory):
    app = create_app(session_factory=session_factory, llm=_RecordingLLM(), storage=None)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        res = await anon.post("/api/v1/attachments/images", files={"file": ("a.png", _png_bytes(), "image/png")})
        assert res.status_code == 401

    await auth_bypass(app, session_factory)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post("/api/v1/attachments/images", files={"file": ("a.png", _png_bytes(), "image/png")})
        assert res.status_code == 503
        assert "S3" in res.json()["detail"] or "存储" in res.json()["detail"]


# 上传 PNG/GIF、读取预览与用户归属隔离:合法图返回 201 元数据,非图片 400,超 10MB 413,他人读取 404
async def test_upload_fetch_validation_and_ownership(session_factory):
    storage = MemoryObjectStorage()
    app = create_app(session_factory=session_factory, llm=_RecordingLLM(), storage=storage)
    user1 = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        user2 = await user_store.create_user(s, "bob", hash_password("password123"))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 合法 PNG
        r_png = await client.post("/api/v1/attachments/images", files={"file": ("shot.png", _png_bytes(), "image/png")})
        assert r_png.status_code == 201
        body = r_png.json()
        aid = body["attachment_id"]
        assert body["id"] == aid
        assert body["media_type"] == "image/png"
        assert (body["width"], body["height"]) == (300, 150)
        assert body["preview_url"] == f"/api/v1/attachments/{aid}"

        # 合法 GIF
        r_gif = await client.post("/api/v1/attachments/images", files={"file": ("demo.gif", _gif_bytes(), "image/gif")})
        assert r_gif.status_code == 201
        assert r_gif.json()["media_type"] == "image/gif"

        # 非图片格式 -> 400
        r_bad = await client.post("/api/v1/attachments/images", files={"file": ("doc.pdf", b"%PDF-1.7", "application/pdf")})
        assert r_bad.status_code == 400

        # 超 10MB -> 413
        big = b"\x89PNG" + b"0" * (10 * 1024 * 1024 + 1)
        r_big = await client.post("/api/v1/attachments/images", files={"file": ("big.png", big, "image/png")})
        assert r_big.status_code == 413

        # 属主读取 200
        r_get = await client.get(f"/api/v1/attachments/{aid}")
        assert r_get.status_code == 200
        assert r_get.headers["content-type"].startswith("image/png")
        assert len(r_get.content) == body["byte_size"]

        # 其他用户读取同一附件 -> 404
        app.dependency_overrides[get_current_user] = lambda: user2
        r_other = await client.get(f"/api/v1/attachments/{aid}")
        assert r_other.status_code == 404
        app.dependency_overrides[get_current_user] = lambda: user1


# 携带 attachment_ids 发起 Run:支持纯图发送、历史重建透传 attachments、防二次绑定、空内容无图与超 8 张返 422
async def test_runs_with_attachment_ids_bind_pure_image_and_guards(session_factory):
    storage = MemoryObjectStorage()
    llm = _RecordingLLM()
    app = create_app(session_factory=session_factory, llm=llm, storage=storage)
    await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, "bot")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 空白文本且无图 -> 422
        r_empty = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "   "})
        assert r_empty.status_code == 422

        # 超过 8 张 -> 422
        r_many = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "hi", "attachment_ids": [f"id-{i}" for i in range(9)]},
        )
        assert r_many.status_code == 422

        # 上传一张图并以纯图方式(content="")发起新会话
        up = (await client.post("/api/v1/attachments/images", files={"file": ("only.png", _png_bytes(), "image/png")})).json()
        aid = up["attachment_id"]

        r_run = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "", "attachment_ids": [aid]},
        )
        assert r_run.status_code == 200
        sid = r_run.headers["x-session-id"]

        # LLM 首轮收到的 user 消息含 attachments 轻量引用
        assert llm.seen_messages
        user_msg = llm.seen_messages[0][-1]
        assert user_msg["role"] == "user"
        assert user_msg["attachments"][0]["id"] == aid

        # 详情接口返回历史消息中的 attachments(不含 base64)且标题自动兜底为「图片消息」
        detail = (await client.get(f"/api/v1/sessions/{sid}")).json()
        assert detail["title"] == "图片消息"
        stored_user = detail["runs"][0]["messages"][0]
        assert stored_user["attachments"][0]["id"] == aid
        assert "data:image/" not in str(stored_user)

        # 重复使用已绑定的 attachment_id -> 400 拒绝且不建新会话
        r_dup = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "reuse", "attachment_ids": [aid]},
        )
        assert r_dup.status_code == 400
        assert len((await client.get("/api/v1/sessions")).json()) == 1
