"""view_image 工具、web_extract 图片提示、双轨路由与 agent_loop 附件透传测试。"""

import asyncio
import io
import json
from dataclasses import replace
from unittest.mock import Mock

import httpx
from PIL import Image, ImageDraw

from server.agent.events import ToolEndEvent, decode_event, encode_event, to_sse
from server.agent.loop import agent_loop
from server.attachments.store import AttachmentStore
from server.db import agents as agent_store
from server.db import attachments as att_store
from server.db import sessions as session_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import ModelConfig, ProviderConfig, Settings
from server.tests.helpers import MemoryObjectStorage
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext, ToolDispatcher
from server.tools.registry import ToolRegistry
from server.tools.view_image import make_view_image_tool
from server.tools.web_extract import make_web_extract_tool


def _png_bytes(size=(160, 120), color=(30, 90, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _gif_bytes() -> bytes:
    frames = []
    colors = [(240, 240, 240), (20, 20, 20), (200, 30, 30), (30, 180, 30), (30, 30, 200)]
    for i, c in enumerate(colors):
        im = Image.new("RGB", (80, 60), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((i * 10, 5, i * 10 + 30, 55), fill=c)
        frames.append(im.convert("P", palette=Image.Palette.ADAPTIVE))
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=400, loop=0)
    return buf.getvalue()


async def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _settings(*, main_vision: bool = True, vision_model: str = "") -> Settings:
    models = {
        "main": ModelConfig("main", "p", "main", input_modalities=("text", "image") if main_vision else ("text",)),
    }
    if vision_model:
        models[vision_model] = ModelConfig(vision_model, "p", vision_model, input_modalities=("text", "image"))
    return Settings(
        api_key="sk-test",
        base_url=None,
        model="main",
        default_model="main",
        vision_model=vision_model,
        input_modalities=("text", "image") if main_vision else ("text",),
        providers={"p": ProviderConfig("p", "sk-test", None)},
        models=models,
        workspace_root="/tmp",
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )


class _FakeVisionLLM:
    def __init__(self, reply: str = "图中显示 Format Document 菜单项"):
        self.reply = reply
        self.calls: list[tuple[str, list]] = []
        self._bound = "main"

    def for_model(self, model_id: str):
        clone = _FakeVisionLLM(self.reply)
        clone.calls = self.calls
        clone._bound = model_id
        return clone

    async def stream(self, messages, tools, **_kw):
        self.calls.append((self._bound, messages))
        yield TextDelta(content=self.reply)
        yield Finish(reason="stop")


# 参数互斥与工作区路径围栏:0 参或多参均拒绝;合法 path 落 S3/DB 并返回轻量 attachments;越界路径拒绝
async def test_view_image_mutex_args_and_workspace_path(tmp_path, session_factory):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    await ws.write_bytes("shot.png", _png_bytes((2000, 1000)))
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    async with session_factory() as s:
        user = await user_store.create_user(s, "u1", "h")
        ag = await agent_store.create_agent(s, "bot")
        sess, _ = await session_store.create_session_and_run(
            s, user.id, ag.id, "t", "hi", [{"role": "user", "content": "hi"}],
        )

    ctx = ExecutionContext(
        user_id=user.id, agent_id=ag.id, session_id=sess.id, workspace=ws,
        settings=_settings(main_vision=True), session_factory=session_factory,
        attachment_store=att_store_obj, model_supports_image=True,
    )
    disp = ToolDispatcher(ctx)
    disp.register(make_view_image_tool(ctx))

    # 0 参或多参组合拒绝
    assert not (await disp.dispatch("view_image", {})).ok
    assert not (await disp.dispatch("view_image", {"path": "shot.png", "url": "https://example.com/a.png"})).ok
    assert not (await disp.dispatch("view_image", {"path": "../outside.png"})).ok

    # 合法工作区图片:缩放至 <= 1280px,落 S3 与 DB,mode=image_url
    outcome = await disp.dispatch("view_image", {"path": "shot.png"})
    assert outcome.ok
    assert outcome.value["mode"] == "image_url"
    assert outcome.attachments and len(outcome.attachments) == 1
    assert outcome.attachments[0]["width"] == 1280
    assert outcome.attachments[0]["height"] == 640
    assert "data:image/" not in json.dumps(outcome.value)
    assert await storage.exists(outcome.attachments[0]["storage_key"])


# 常用 path:首次只打开一次,同一内容并发/重复查看只存一次;同路径换图、换会话不得命中旧引用。
async def test_repeated_static_path_checks_content_and_ownership(tmp_path, session_factory, monkeypatch):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path))
    raw = _png_bytes()
    await ws.write_bytes("shot.png", raw)
    storage = MemoryObjectStorage()
    ctx = ExecutionContext(
        user_id="u", session_id="s", workspace=ws, session_factory=session_factory,
        attachment_store=AttachmentStore(storage), model_supports_image=True,
    )
    tool = make_view_image_tool(ctx)
    view = tool.fn
    opened = Mock(wraps=Image.open)
    monkeypatch.setattr(Image, "open", opened)
    args = {"path": "shot.png"}
    a, b = await asyncio.gather(view(args), view(args))
    assert a.attachments == b.attachments == (await view(args)).attachments
    assert len(storage.objects) == 1 and opened.call_count == 1
    assert (await make_view_image_tool(replace(ctx, session_id="other")).fn(args)).attachments != a.attachments
    await ws.write_bytes("shot.png", _png_bytes(color=(200, 90, 30)))
    c = await view(args)
    assert c.attachments != a.attachments
    with Image.open(io.BytesIO(storage.objects[c.attachments[0]["storage_key"]])) as img:
        assert img.getpixel((0, 0)) == (200, 90, 30)
    await ws.delete_file("shot.png")
    disp = ToolDispatcher(ctx)
    disp.register(tool)
    assert not (await disp.dispatch("view_image", args)).ok


# GIF:上传有界并发,反序完成不影响标签和图片顺序;任一失败先收完所有上传,不建半批 DB 记录。
async def test_gif_uploads_overlap_keep_order_and_drain_failure(tmp_path, session_factory, monkeypatch):
    from server.attachments.image_ops import extract_gif_keyframes

    raw = _gif_bytes()
    frames, _ = extract_gif_keyframes(raw, max_frames=5)
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path))
    await ws.write_bytes("demo.gif", raw)
    storage = MemoryObjectStorage()
    ctx = ExecutionContext(
        user_id="u", session_id="s", workspace=ws, session_factory=session_factory,
        attachment_store=AttachmentStore(storage), model_supports_image=True,
    )
    active = peak = 0
    fail = False
    put = storage.put

    async def upload(key, data):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if fail and data == frames[1].data:
                raise OSError("S3 unavailable")
            await asyncio.sleep(0.01 if data == frames[0].data else 0)
            await put(key, data)
        finally:
            active -= 1

    monkeypatch.setattr(storage, "put", upload)
    disp = ToolDispatcher(ctx)
    disp.register(make_view_image_tool(ctx))
    result = await disp.dispatch("view_image", {"path": "demo.gif", "max_frames": 5})
    assert result.ok and 1 < peak <= 4
    assert [(r["label"], storage.objects[r["storage_key"]]) for r in result.attachments] == [
        (f.label, f.data) for f in frames
    ]
    fail = True
    monkeypatch.setattr(att_store, "create_attachments_batch", Mock(side_effect=AssertionError("partial commit")))
    failed = await disp.dispatch("view_image", {"path": "demo.gif", "max_frames": 4})
    assert not failed.ok and "S3 unavailable" in failed.error and active == 0
    att_store.create_attachments_batch.assert_not_called()


# 纯文本兜底:复用持久化后的静图,但每个新问题必须重新调用 vision_model。
async def test_repeat_path_reuses_image_not_vision_prompt(tmp_path, session_factory):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path))
    await ws.write_bytes("shot.png", _png_bytes())
    llm, storage = _FakeVisionLLM(), MemoryObjectStorage()
    view = make_view_image_tool(ExecutionContext(
        user_id="u", session_id="s", workspace=ws, session_factory=session_factory,
        attachment_store=AttachmentStore(storage), llm=llm, settings=_settings(main_vision=False, vision_model="vl"),
    )).fn
    a = await view({"path": "shot.png", "prompt": "标题?"})
    b = await view({"path": "shot.png", "prompt": "金额?"})
    assert a.attachments == b.attachments and len(storage.objects) == 1
    assert [(model, messages[-1]["content"]) for model, messages in llm.calls] == [("vl", "标题?"), ("vl", "金额?")]


# URL 抓取安全与 GIF 关键帧:拦截私网 SSRF 与 blocked_urls,公网 GIF 抽帧带时间戳并入库
async def test_view_image_url_ssrf_blocked_and_gif_keyframes(tmp_path, session_factory):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    gif = _gif_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=gif, headers={"content-type": "image/gif"})

    client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    settings = _settings(main_vision=True)
    settings = Settings(**{**settings.__dict__, "web_blocked_urls": ("blocked.example.com",)})
    ctx = ExecutionContext(
        user_id="u1", agent_id="a1", session_id="s1", workspace=ws,
        settings=settings, session_factory=session_factory,
        attachment_store=att_store_obj, model_supports_image=True,
    )
    disp = ToolDispatcher(ctx)
    disp.register(make_view_image_tool(ctx, client_factory=client_factory, resolver=_public_resolver))

    # 私网与 blocked_urls 均拦截
    assert not (await disp.dispatch("view_image", {"url": "http://127.0.0.1/a.png"})).ok
    assert not (await disp.dispatch("view_image", {"url": "https://blocked.example.com/a.gif"})).ok

    # 公网 GIF 抽帧返回多张带时间戳 PNG 附件
    out = await disp.dispatch("view_image", {"url": "https://example.com/formatting.gif", "max_frames": 4})
    assert out.ok
    assert out.value["is_gif"] is True
    assert out.attachments and len(out.attachments) == 4
    assert all(a["media_type"] == "image/png" for a in out.attachments)
    assert all("Frame " in (a.get("label") or "") for a in out.attachments)


# attachment_id 跨会话隔离 + 纯文本模型走 vision_model 双轨路由(仍附带 attachments 供卡片回显)
async def test_view_image_attachment_isolation_and_vision_model_fallback(tmp_path, session_factory):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    _, k_mine = await att_store_obj.put_image(_gif_bytes(), ext="gif", attachment_id="att-mine")
    _, k_other = await att_store_obj.put_image(_png_bytes(), ext="png", attachment_id="att-other")

    async with session_factory() as s:
        await att_store.create_attachment(
            s, id="att-mine", user_id="u1", session_id="s1", source="upload",
            storage_key=k_mine, media_type="image/gif", byte_size=100, width=80, height=60, sha256="1" * 64,
        )
        await att_store.create_attachment(
            s, id="att-other", user_id="u1", session_id="s2", source="upload",
            storage_key=k_other, media_type="image/png", byte_size=100, width=80, height=60, sha256="2" * 64,
        )

    fake_llm = _FakeVisionLLM("右键菜单点击了 Format Document")
    ctx = ExecutionContext(
        user_id="u1", agent_id="a1", session_id="s1", workspace=ws,
        settings=_settings(main_vision=False, vision_model="gpt-4o-mini"),
        session_factory=session_factory,
        attachment_store=att_store_obj,
        llm=fake_llm,
        model_supports_image=False,
    )
    disp = ToolDispatcher(ctx)
    disp.register(make_view_image_tool(ctx))

    # 跨会话 attachment_id 拒绝
    denied = await disp.dispatch("view_image", {"attachment_id": "att-other", "prompt": "这是什么"})
    assert not denied.ok

    # 本会话 GIF 附件经 vision_model 识图并返回文字结论 + 抽帧 attachments
    ok = await disp.dispatch("view_image", {"attachment_id": "att-mine", "prompt": "点了什么菜单?", "max_frames": 3})
    assert ok.ok
    assert ok.value["mode"] == "vision_model"
    assert ok.value["vision_model"] == "gpt-4o-mini"
    assert "Format Document" in ok.value["analysis"]
    assert ok.attachments and len(ok.attachments) == 3
    assert len(fake_llm.calls) == 1
    assert fake_llm.calls[0][0] == "gpt-4o-mini"
    assert fake_llm.calls[0][1][-1]["attachments"] == ok.attachments


# 注册条件与 web_extract 提示:主模型无视觉且无 vision_model 时不注册 view_image;web_extract 遇 image/* 提示切 view_image
async def test_builtin_registration_and_web_extract_image_hint(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg_none = build_registry(ws, context=ExecutionContext(
        workspace=ws, settings=_settings(main_vision=False, vision_model=""), model_supports_image=False,
    ))
    assert "view_image" not in reg_none.dispatcher.tools

    reg_vision = build_registry(ws, context=ExecutionContext(
        workspace=ws, settings=_settings(main_vision=True), model_supports_image=True,
    ))
    assert "view_image" in reg_vision.dispatcher.tools

    reg_fallback = build_registry(ws, context=ExecutionContext(
        workspace=ws, settings=_settings(main_vision=False, vision_model="gpt-4o-mini"), model_supports_image=False,
    ))
    assert "view_image" in reg_fallback.dispatcher.tools

    # web_extract 遇 image/gif 且启用 view_image 提示时明确引导切换 view_image
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.tavily.com":
            return httpx.Response(200, json={
                "results": [],
                "failed_results": [{"url": "https://example.com/a.gif", "error": "Failed to fetch url"}],
            })
        return httpx.Response(200, content=b"GIF89a", headers={"content-type": "image/gif"})

    extract_reg = ToolRegistry()
    extract_reg.register(make_web_extract_tool(
        "tvly-k",
        suggest_view_image=True,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False),
        resolver=_public_resolver,
    ))
    out = json.loads(await extract_reg.execute("web_extract", {"url": "https://example.com/a.gif"}))
    assert "view_image" in out["error"]


# agent_loop 与 SSE 事件:ToolEndEvent 与 role=tool 消息携带轻量 attachments,绝不含 base64
async def test_agent_loop_propagates_tool_attachments_and_event_serialization(tmp_path, session_factory):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    await ws.write_bytes("demo.png", _png_bytes((100, 80)))
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    ctx = ExecutionContext(
        user_id="u1", agent_id="a1", session_id="s1", workspace=ws,
        settings=_settings(main_vision=True), session_factory=session_factory,
        attachment_store=att_store_obj, model_supports_image=True,
    )
    reg = ToolRegistry(ToolDispatcher(ctx))
    reg.register(make_view_image_tool(ctx))

    class _LoopLLM:
        def __init__(self):
            self.turn = 0

        async def stream(self, messages, tools):
            self.turn += 1
            if self.turn == 1:
                yield ToolCallDelta(index=0, id="tc1", name="view_image", args_fragment='{"path": "demo.png"}')
                yield Finish(reason="tool_calls")
            else:
                yield TextDelta(content="已看完图片")
                yield Finish(reason="stop")

    messages = [{"role": "user", "content": "看下 demo.png"}]
    persisted = []

    async def on_message(msg, usage_tokens=None):
        persisted.append(msg)

    events = [ev async for ev in agent_loop(messages, _LoopLLM(), reg, on_message=on_message)]
    tool_ends = [ev for ev in events if isinstance(ev, ToolEndEvent)]
    assert len(tool_ends) == 1
    assert tool_ends[0].attachments and len(tool_ends[0].attachments) == 1
    # SSE 与 Redis 编解码无损往返且不含 base64
    sse_line = to_sse(tool_ends[0], seq=2)
    assert "attachments" in sse_line and "data:image/" not in sse_line
    assert decode_event(encode_event(tool_ends[0])) == tool_ends[0]
    # 落库 tool 消息含轻量 attachments
    tool_msgs = [m for m in persisted if m["role"] == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["attachments"] == tool_ends[0].attachments


# 回归测试:当 ctx.llm 是绑定纯文本主模型的 _BoundModelClient 时,view_image 必须经 for_model 切到 vision_model 并发送真实 image_url 而非占位文本
async def test_view_image_switches_from_bound_text_client_to_vision_model(tmp_path, session_factory, monkeypatch):
    from server.llm.openai_client import OpenAIClient
    from server.tests.test_llm_client import FakeStream, _text_chunk

    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    _, key = await att_store_obj.put_image(_png_bytes((120, 80)), ext="png", attachment_id="att-bound")
    async with session_factory() as s:
        await att_store.create_attachment(
            s, id="att-bound", user_id="u1", session_id="s1", source="upload",
            storage_key=key, media_type="image/png", byte_size=100, width=120, height=80, sha256="3" * 64,
        )

    settings = _settings(main_vision=False, vision_model="Xing-VL2.0")
    root_client = OpenAIClient(settings, attachment_store=att_store_obj)
    bound_text_client = root_client.for_model("main")

    captured = {}

    async def fake_create(**kw):
        captured.update(kw)
        return FakeStream([_text_chunk("画面是示例问题列表"), _text_chunk(None, "stop")])

    monkeypatch.setattr(root_client._client.chat.completions, "create", fake_create)

    ctx = ExecutionContext(
        user_id="u1", agent_id="a1", session_id="s1", workspace=ws,
        settings=settings, session_factory=session_factory,
        attachment_store=att_store_obj, llm=bound_text_client, model_supports_image=False,
    )
    disp = ToolDispatcher(ctx)
    disp.register(make_view_image_tool(ctx))

    out = await disp.dispatch("view_image", {"attachment_id": "att-bound", "prompt": "图中是什么内容?"})
    assert out.ok
    assert out.value["mode"] == "vision_model"
    assert out.value["analysis"] == "画面是示例问题列表"
    # 必须真正路由到 vision_model,且 wire 消息携带 data:image/png;base64,... 而非纯文本占位,并带简洁 system 约束与 max_tokens 上限
    assert captured["model"] == "Xing-VL2.0"
    assert captured["max_tokens"] == 512
    assert captured["messages"][0]["role"] == "system"
    wire_content = captured["messages"][1]["content"]
    assert isinstance(wire_content, list)
    assert any(
        part.get("type") == "image_url" and part["image_url"]["url"].startswith("data:image/png;base64,")
        for part in wire_content
    )


# 工具 schema 分流:视觉主模型不暴露无用的 prompt 参数且明示禁止对已内联图片调 view_image;纯文本主模型保留 prompt 参数
def test_view_image_schema_tailored_to_model_modality(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    vision_tool = make_view_image_tool(ExecutionContext(workspace=ws, model_supports_image=True))
    assert "prompt" not in vision_tool.parameters["properties"]
    assert "Do NOT call" in vision_tool.description

    text_tool = make_view_image_tool(ExecutionContext(workspace=ws, model_supports_image=False))
    assert "prompt" in text_tool.parameters["properties"]
