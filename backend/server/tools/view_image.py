"""view_image 工具:支持工作区 path / 公开 url / 本会话 attachment_id 互斥三参看图与 GIF 抽帧。"""

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Callable
from urllib.parse import urljoin
from weakref import WeakValueDictionary

import httpx

from server.attachments.image_ops import (
    DEFAULT_GIF_MAX_FRAMES,
    MAX_UPLOAD_BYTES,
    NormalizedImage,
    extract_gif_keyframes,
    has_gif_header,
    normalize_static_image,
)
from server.db import attachments as att_store
from server.db.models import Attachment
from server.llm.openai_client import TextDelta
from server.tools.dispatcher import ExecutionContext, Tool, ToolResultWithAttachments
from server.tools.web_url import (
    DEFAULT_TIMEOUT,
    MAX_REDIRECTS,
    USER_AGENT,
    HostResolver,
    default_resolve,
    validate_public_url,
)

_DEFAULT_VISION_PROMPT = (
    "Describe the visual content accurately and concisely, including any visible text, UI elements, "
    "numbers, errors, or key actions across frames."
)
_VISION_SYSTEM_PROMPT = (
    "You are an image inspection helper for another AI agent. "
    "Answer directly and concisely with observable facts only: exact visible text, UI elements, numbers, "
    "errors, and frame-by-frame actions if multiple frames are shown. "
    "No filler, no speculation, no decorative headings/tables/emoji. Keep the response brief (under 250 words)."
)
_VISION_MAX_TOKENS = 512


async def _fetch_public_image_bytes(
    url: str,
    *,
    resolver: HostResolver,
    blocked_urls: tuple[str, ...],
    client_factory: Callable[[], httpx.AsyncClient] | None,
) -> tuple[bytes, str]:
    current_url = await validate_public_url(url, resolver, blocked_urls=blocked_urls)
    headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.1"}
    client = (
        client_factory()
        if client_factory is not None
        else httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=False)
    )
    async with client:
        for _ in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise RuntimeError("redirect response missing Location header")
                    current_url = await validate_public_url(
                        urljoin(str(resp.url), location), resolver, blocked_urls=blocked_urls,
                    )
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code} fetching {resp.url}")
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise ValueError("image exceeds 10MB size limit")
                    chunks.append(chunk)
                return b"".join(chunks), str(resp.url)
        raise RuntimeError(f"too many redirects (max {MAX_REDIRECTS})")


def _detect_and_process(
    raw: bytes,
    *,
    max_frames: int,
    start_sec: float | None,
    end_sec: float | None,
) -> tuple[list[NormalizedImage], bool, dict]:
    if has_gif_header(raw):
        frames, meta = extract_gif_keyframes(raw, max_frames=max_frames, start_sec=start_sec, end_sec=end_sec)
        return frames, True, meta
    norm = normalize_static_image(raw)
    return [norm], False, {"width": norm.width, "height": norm.height, "media_type": norm.media_type}


async def _persist_frames(
    ctx: ExecutionContext, frames: list[NormalizedImage],
) -> list[dict]:
    attachment_store = ctx.attachment_store
    if attachment_store is None:
        raise RuntimeError("图片存储尚未配置（未配置 S3），无法保存查看的图片。")

    async def upload(frame):
        aid, key = await attachment_store.put_image(frame.data, ext=frame.ext)
        return Attachment(
            id=aid,
            user_id=ctx.user_id,
            session_id=ctx.session_id or None,
            source="tool",
            storage_key=key,
            media_type=frame.media_type,
            byte_size=frame.byte_size,
            width=frame.width,
            height=frame.height,
            sha256=frame.sha256,
        )

    if len(frames) == 1:
        rows = [await upload(frames[0])]
    else:
        # AttachmentStore 统一限制并发。全部成功后才按原顺序入库;失败的不可变对象交离线 GC。
        try:
            async with asyncio.TaskGroup() as tg:
                uploads = [tg.create_task(upload(frame)) for frame in frames]
        except ExceptionGroup as errors:
            raise errors.exceptions[0] from errors
        rows = [task.result() for task in uploads]
    if ctx.session_factory is not None:
        async with ctx.session_factory() as s:
            await att_store.create_attachments_batch(s, rows)
    return [att_store.attachment_to_ref(row, label=frame.label) for row, frame in zip(rows, frames)]


async def _analyze_with_vision_model(ctx: ExecutionContext, refs: list[dict], prompt: str) -> tuple[str, str]:
    vision_model = getattr(ctx.settings, "vision_model", "") if ctx.settings is not None else ""
    if not vision_model or ctx.llm is None:
        raise RuntimeError("当前纯文本模型未配置 vision_model，无法调用视觉兜底识图。")
    if not hasattr(ctx.llm, "for_model"):
        raise RuntimeError("当前模型客户端不支持切换至 vision_model 识图。")
    v_llm = ctx.llm.for_model(vision_model)
    if getattr(v_llm, "supports_image", True) is False:
        raise RuntimeError(f"vision_model {vision_model!r} 不支持 image 输入模态。")
    parts: list[str] = []
    messages = [
        {"role": "system", "content": _VISION_SYSTEM_PROMPT},
        {"role": "user", "content": prompt or _DEFAULT_VISION_PROMPT, "attachments": refs},
    ]
    async for ev in v_llm.stream(messages, [], max_tokens=_VISION_MAX_TOKENS):
        if isinstance(ev, TextDelta):
            parts.append(ev.content)
    return vision_model, "".join(parts).strip()


def make_view_image_tool(
    ctx: ExecutionContext,
    *,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    resolver: HostResolver | None = None,
) -> Tool:
    resolve_host = resolver or default_resolve
    blocked_urls = tuple(getattr(ctx.settings, "web_blocked_urls", ()) if ctx.settings is not None else ())
    # 工具实例只属于本 Run。每次仍经围栏读文件/校验 URL/查附件归属,只复用成功提交的轻量引用。
    recent: OrderedDict[tuple, tuple[list[dict], bool, dict]] = OrderedDict()
    locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()

    async def materialize(raw, max_frames, start_sec, end_sec):
        digest = (await asyncio.to_thread(hashlib.sha256, raw)).digest()
        key = (digest, max_frames, start_sec, end_sec) if has_gif_header(raw) else (digest,)
        async with locks.setdefault(key, asyncio.Lock()):
            cached = recent.get(key)
            if cached is not None:
                recent.move_to_end(key)
                return cached
            frames, is_gif, meta = await asyncio.to_thread(
                _detect_and_process, raw, max_frames=max_frames, start_sec=start_sec, end_sec=end_sec,
            )
            refs = await _persist_frames(ctx, frames)
            if ctx.session_factory is not None:
                recent[key] = refs, is_gif, meta
                if len(recent) > 8:
                    recent.popitem(last=False)
            return refs, is_gif, meta

    async def fn(args: dict) -> ToolResultWithAttachments:
        path = (args.get("path") or "").strip() if isinstance(args.get("path"), str) else ""
        url = (args.get("url") or "").strip() if isinstance(args.get("url"), str) else ""
        attachment_id = (args.get("attachment_id") or "").strip() if isinstance(args.get("attachment_id"), str) else ""
        provided = [k for k, v in (("path", path), ("url", url), ("attachment_id", attachment_id)) if v]
        if len(provided) != 1:
            raise ValueError("exactly one of path, url, or attachment_id must be provided")

        prompt = args.get("prompt", "")
        max_frames = int(args.get("max_frames", DEFAULT_GIF_MAX_FRAMES))
        start_sec = args.get("start_sec")
        end_sec = args.get("end_sec")

        raw = None
        is_gif = False
        meta: dict = {}
        source_info: dict = {}

        if path:
            if ctx.workspace is None:
                raise RuntimeError("workspace is not available")
            raw = await ctx.workspace.read_bytes(path)
            if len(raw) > MAX_UPLOAD_BYTES:
                raise ValueError("image exceeds 10MB size limit")
            source_info = {"source": "path", "path": path}
        elif url:
            raw, final_url = await _fetch_public_image_bytes(
                url, resolver=resolve_host, blocked_urls=blocked_urls, client_factory=client_factory,
            )
            source_info = {"source": "url", "url": final_url}
        else:
            if ctx.session_factory is None or ctx.attachment_store is None:
                raise RuntimeError("attachment storage is not available")
            async with ctx.session_factory() as s:
                att = await att_store.get_session_attachment(s, ctx.user_id, ctx.session_id, attachment_id)
            if att is None:
                raise ValueError(f"attachment not found in current session: {attachment_id}")
            source_info = {"source": "attachment_id", "attachment_id": attachment_id}
            if att.media_type == "image/gif":
                raw = await ctx.attachment_store.get_bytes(att.storage_key)
            else:
                refs = [att_store.attachment_to_ref(att)]
                meta = {"width": att.width, "height": att.height, "media_type": att.media_type}

        if raw is not None:
            refs, is_gif, meta = await materialize(raw, max_frames, start_sec, end_sec)
            del raw  # 视觉模型等待期间只保留规范化的不可变附件
            refs = [dict(r) for r in refs]

        frame_summaries = [
            {
                "id": r["id"],
                "width": r["width"],
                "height": r["height"],
                "media_type": r["media_type"],
                "byte_size": r.get("byte_size", 0),
                **({"label": r["label"]} if r.get("label") else {}),
            }
            for r in refs
        ]

        if ctx.model_supports_image:
            payload = {
                **source_info,
                "mode": "image_url",
                "is_gif": is_gif,
                **meta,
                "frames": frame_summaries,
            }
            return ToolResultWithAttachments(payload=payload, attachments=refs)

        vision_model, analysis = await _analyze_with_vision_model(ctx, refs, prompt)
        payload = {
            **source_info,
            "mode": "vision_model",
            "vision_model": vision_model,
            "is_gif": is_gif,
            **meta,
            "frames": frame_summaries,
            "analysis": analysis,
        }
        return ToolResultWithAttachments(payload=payload, attachments=refs)

    if ctx.model_supports_image:
        description = (
            "Load an image or animated GIF that is NOT already visible in the conversation into your vision context, "
            "from exactly one source: workspace `path`, public http(s) `url`, or an explicit UUID `attachment_id` "
            "from `[Image omitted: id=...]` or GIF re-sampling. Do NOT call this tool for images already shown inline "
            "in the user's message — inspect and answer those directly. Animated GIFs are composited and sampled into "
            "1-8 timestamped static keyframes (use start_sec/end_sec to zoom into a time window)."
        )
        properties: dict = {
            "path": {"type": "string", "description": "Image/GIF path inside the workspace"},
            "url": {"type": "string", "description": "Public http(s) image/GIF URL"},
            "attachment_id": {
                "type": "string",
                "description": "Explicit UUID from [Image omitted: id=...] or GIF time-window zoom; never pass inline image filenames",
            },
            "start_sec": {"type": "number", "description": "Optional GIF start timestamp in seconds"},
            "end_sec": {"type": "number", "description": "Optional GIF end timestamp in seconds"},
            "max_frames": {"type": "integer", "description": "Max GIF keyframes to extract (1-8, default 6)"},
        }
    else:
        description = (
            "Inspect an image or animated GIF via the vision model from exactly one source: workspace `path`, "
            "public http(s) `url`, or current-session `attachment_id` (from `[Image attachment: id=...]`). "
            "Animated GIFs are composited and sampled into 1-8 timestamped static keyframes "
            "(use start_sec/end_sec to zoom into a time window)."
        )
        properties = {
            "path": {"type": "string", "description": "Image/GIF path inside the workspace"},
            "url": {"type": "string", "description": "Public http(s) image/GIF URL"},
            "attachment_id": {"type": "string", "description": "Attachment UUID from [Image attachment: id=...]"},
            "prompt": {"type": "string", "description": "Specific question to answer about the image"},
            "start_sec": {"type": "number", "description": "Optional GIF start timestamp in seconds"},
            "end_sec": {"type": "number", "description": "Optional GIF end timestamp in seconds"},
            "max_frames": {"type": "integer", "description": "Max GIF keyframes to extract (1-8, default 6)"},
        }

    return Tool(
        name="view_image",
        description=description,
        parameters={
            "type": "object",
            "properties": properties,
            "required": [],
        },
        fn=fn,
        execution_mode="parallel",
        backgroundable=False,
    )
