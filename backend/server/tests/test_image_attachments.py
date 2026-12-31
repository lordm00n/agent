"""图片规范化、GIF 合成抽帧、AttachmentStore 缓存与 DB 附件归属/绑定测试。"""

import asyncio
import base64
import io
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from server.attachments.image_ops import (
    MAX_IMAGE_EDGE,
    MAX_UPLOAD_BYTES,
    ImageValidationError,
    extract_gif_keyframes,
    normalize_static_image,
    validate_gif_upload,
)
from server.attachments.store import AttachmentStore
from server.db import agents as agent_store
from server.db import attachments as att_store
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db import users as user_store
from server.db.session_lock import SessionBusy
from server.tests.helpers import MemoryObjectStorage


def _make_image_bytes(size=(200, 100), fmt="PNG", color=(10, 120, 220), mode="RGB") -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_animated_gif(
    frame_specs: list[tuple[tuple[int, int, int], int, tuple[int, int, int, int] | None]],
    *,
    optimize: bool = False,
) -> bytes:
    """构造多帧 GIF:每项为 (背景或色块色, duration_ms, 可选绘制矩形 bbox)。"""
    frames = []
    for idx, (color, _dur, box) in enumerate(frame_specs):
        img = Image.new("RGB", (120, 80), (245, 245, 245))
        draw = ImageDraw.Draw(img)
        if box is not None:
            draw.rectangle(box, fill=color)
        else:
            draw.rectangle((0, 0, 119, 79), fill=color)
        # 单像素微扰确保 Pillow 编码器保留全部 12 帧,真正覆盖我们的帧差去重逻辑
        img.putpixel((0, 0), (idx * 7 % 255, 0, 0))
        frames.append(img.convert("P", palette=Image.Palette.ADAPTIVE))
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[spec[1] for spec in frame_specs],
        loop=0,
        optimize=optimize,
    )
    return buf.getvalue()


# 静态图规范化:PNG/JPEG/WebP 超长边等比缩至 <= 1280px,保留透明通道并输出规范化尺寸与 SHA-256
def test_normalize_static_images_and_downscale():
    big_png = _make_image_bytes(size=(2560, 1280), fmt="PNG", color=(255, 0, 0, 180), mode="RGBA")
    norm = normalize_static_image(big_png)
    assert norm.media_type == "image/png"
    assert norm.ext == "png"
    assert norm.width == MAX_IMAGE_EDGE
    assert norm.height == 640
    assert norm.byte_size == len(norm.data)
    assert len(norm.sha256) == 64
    with Image.open(io.BytesIO(norm.data)) as output:
        assert output.mode == "RGBA" and output.getpixel((0, 0)) == (255, 0, 0, 180)

    small_jpg = _make_image_bytes(size=(320, 240), fmt="JPEG", color=(40, 80, 120))
    norm_jpg = normalize_static_image(small_jpg)
    assert norm_jpg.media_type == "image/jpeg"
    assert (norm_jpg.width, norm_jpg.height) == (320, 240)

    small_webp = _make_image_bytes(size=(300, 200), fmt="WEBP", color=(10, 20, 30))
    norm_webp = normalize_static_image(small_webp)
    assert norm_webp.media_type == "image/webp"


# 静态图校验边界:空内容、超 10MB、非图片伪造魔数、解压炸弹像素超限均拒绝
def test_normalize_static_image_rejects_invalid_and_oversized():
    with pytest.raises(ImageValidationError):
        normalize_static_image(b"")

    with pytest.raises(ImageValidationError, match="10MB"):
        normalize_static_image(b"\x89PNG" + b"0" * MAX_UPLOAD_BYTES)

    with pytest.raises(ImageValidationError):
        normalize_static_image(b"%PDF-1.7 fake pdf content")

    with pytest.raises(ImageValidationError):
        normalize_static_image(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")

    # 5000x5000 像素超过 4096x4096 防炸弹上限
    bomb = _make_image_bytes(size=(5000, 5000), fmt="PNG")
    with pytest.raises(ImageValidationError, match="像素"):
        normalize_static_image(bomb)


# GIF 合成与关键帧抽取:去重静态重复帧、按变化与时间覆盖抽取 4-8 帧带时间戳,支持 start_sec/end_sec 局部精抽
def test_extract_gif_keyframes_dedups_and_supports_time_window():
    # 12 帧,每帧 500ms(总 6.0s):前半静止重复,中间发生 3 次明显画面变化,末尾变化
    specs = [
        ((240, 240, 240), 500, None),            # t=0.0s
        ((240, 240, 240), 500, None),            # t=0.5s (重复)
        ((240, 240, 240), 500, None),            # t=1.0s (重复)
        ((20, 20, 20), 500, (10, 10, 60, 60)),   # t=1.5s (变化1)
        ((20, 20, 20), 500, (10, 10, 60, 60)),   # t=2.0s (重复)
        ((200, 20, 20), 500, (40, 10, 110, 70)), # t=2.5s (变化2)
        ((20, 160, 20), 500, (0, 20, 110, 75)),  # t=3.0s (变化3)
        ((20, 20, 200), 500, (5, 5, 115, 75)),   # t=3.5s (变化4)
        ((180, 120, 10), 500, (20, 0, 100, 79)), # t=4.0s (变化5)
        ((120, 10, 180), 500, (0, 0, 90, 70)),   # t=4.5s (变化6)
        ((10, 180, 180), 500, (30, 15, 119, 79)),# t=5.0s (变化7)
        ((10, 10, 10), 500, None),               # t=5.5s (变化8)
    ]
    raw_gif = _make_animated_gif(specs)

    uploaded = validate_gif_upload(raw_gif)
    assert uploaded.media_type == "image/gif"
    assert (uploaded.width, uploaded.height) == (120, 80)

    frames, meta = extract_gif_keyframes(raw_gif, max_frames=6)
    assert len(frames) == 6
    assert meta["total_frames"] == 12
    assert meta["duration_sec"] == 6.0
    assert all(f.media_type == "image/png" for f in frames)
    assert frames[0].label == "Frame 1/6 (t=0.0s)"
    assert frames[-1].label is not None and "t=5.5s" in frames[-1].label

    # 局部时间窗精抽 [2.0s, 4.0s]
    sub_frames, sub_meta = extract_gif_keyframes(raw_gif, max_frames=4, start_sec=2.0, end_sec=4.0)
    assert 1 <= len(sub_frames) <= 4
    assert sub_meta["window_start_sec"] == 2.0
    assert sub_meta["window_end_sec"] == 4.0
    assert all("(t=2." in (f.label or "") or "(t=3." in (f.label or "") or "(t=4.0s)" in (f.label or "") for f in sub_frames)


# 动图合成缓存仅容一帧时仍须保留全片时轴、原色和局部窗口,单帧上限不能因为保留首尾变成两张。
def test_gif_bounded_composites_and_single_frame_limit(monkeypatch):
    colors = [(20, 20, 20), (220, 220, 220), (60, 60, 60), (160, 160, 160)]
    raw = _make_animated_gif([(c, 500, None) for c in colors])
    monkeypatch.setattr("server.attachments.image_ops.MAX_DECODE_PIXELS", 120 * 80)
    frames, meta = extract_gif_keyframes(raw, max_frames=4)
    assert meta["duration_sec"] == 2.0
    assert [Image.open(io.BytesIO(f.data)).getpixel((5, 5)) for f in frames] == colors
    [frame], _ = extract_gif_keyframes(raw, max_frames=1, start_sec=0.5)
    assert frame.label == "Frame 1/1 (t=0.5s)"
    [last], _ = extract_gif_keyframes(raw, start_sec=5)
    assert last.label == "Frame 1/1 (t=1.5s)"


# AttachmentStore:不可变落 S3 + 有界 LRU 缓存命中减少重复拉取,GIF 投影绝不输出 data:image/gif
async def test_attachment_store_lru_and_gif_wire_projection():
    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage, max_entries=2)

    png1 = normalize_static_image(_make_image_bytes((80, 60), "PNG", (255, 0, 0)))
    png2 = normalize_static_image(_make_image_bytes((80, 60), "PNG", (0, 255, 0)))
    png3 = normalize_static_image(_make_image_bytes((80, 60), "PNG", (0, 0, 255)))

    id1, k1 = await att_store_obj.put_image(png1.data, ext=png1.ext)
    _, k2 = await att_store_obj.put_image(png2.data, ext=png2.ext)
    _, k3 = await att_store_obj.put_image(png3.data, ext=png3.ext)
    assert id1 and k1.endswith(".png")

    # 连续读取同一张命中缓存,只触发 1 次 S3 get
    url1 = await att_store_obj.get_data_url(k1, "image/png")
    url1_again = await att_store_obj.get_data_url(k1, "image/png")
    assert url1 == url1_again and url1.startswith("data:image/png;base64,")
    assert storage.get_count == 1

    # 超过 max_entries=2 后淘汰最旧项 k1
    await att_store_obj.get_data_url(k2, "image/png")
    await att_store_obj.get_data_url(k3, "image/png")
    assert storage.get_count == 3
    await att_store_obj.get_data_url(k1, "image/png")
    assert storage.get_count == 4

    # GIF 投影自动拆为 PNG 关键帧,绝不发出 image/gif
    raw_gif = _make_animated_gif([((10, 10, 10), 200, None), ((220, 20, 20), 200, (10, 10, 90, 60))])
    _, kg = await att_store_obj.put_image(raw_gif, ext="gif")
    frames = await att_store_obj.get_wire_frames({"id": "g1", "storage_key": kg, "media_type": "image/gif"})
    assert len(frames) == 2
    assert all(url.startswith("data:image/png;base64,") for url, _ in frames)
    assert all(label and label.startswith("Frame ") for _, label in frames)


# 同一张不可变静图在并发/多轮投影中只取一次、编码一次,各自的标签不串;过大数据不驻留 wire 缓存。
async def test_wire_projection_reuses_encoding_with_a_byte_budget(monkeypatch):
    storage = MemoryObjectStorage()
    store = AttachmentStore(storage, max_cache_bytes=1024)
    key = storage.full_key("attachments/frame.png")
    await storage.put(key, _make_image_bytes((16, 16)))
    get = storage.get

    async def slow_get(key):
        await asyncio.sleep(0)
        return await get(key)

    monkeypatch.setattr(storage, "get", slow_get)
    encode = Mock(wraps=base64.b64encode)
    monkeypatch.setattr(base64, "b64encode", encode)
    ref = {"storage_key": key, "media_type": "image/png"}
    a, b = await asyncio.gather(*(store.get_wire_frames({**ref, "label": x}) for x in ["one", "two"]))
    assert a[0][0] == b[0][0] and (a[0][1], b[0][1]) == ("one", "two")
    assert (await store.get_wire_frames(ref))[0] == (a[0][0], None)
    assert storage.get_count == encode.call_count == 1
    large = storage.full_key("attachments/large.png")
    await storage.put(large, _make_image_bytes((600, 600)))
    for _ in range(2):
        await store.get_wire_frames({**ref, "storage_key": large})
    assert encode.call_count == 3


# DB 附件归属与 CAS 绑定:草稿附件只能绑定一次,跨用户拒绝,纯图 user 消息可落库,删会话清 DB 不删 S3
async def test_db_attachment_cas_bind_pure_image_and_session_delete(session_factory):
    storage = MemoryObjectStorage()
    async with session_factory() as s:
        u1 = await user_store.create_user(s, "alice", "hash")
        u2 = await user_store.create_user(s, "bob", "hash")
        ag = await agent_store.create_agent(s, "bot")

    key = storage.full_key("attachments/a1.png")
    await storage.put(key, b"fake-png-bytes")

    async with session_factory() as s:
        att = await att_store.create_attachment(
            s,
            id="a1",
            user_id=u1.id,
            session_id=None,
            source="upload",
            storage_key=key,
            media_type="image/png",
            byte_size=14,
            width=100,
            height=80,
            sha256="0" * 64,
        )
        assert att.session_id is None
        assert await att_store.get_owned_attachment(s, u2.id, "a1") is None

    # 纯图 user 消息(content="")携带绑定附件创建会话与首轮 run
    async with session_factory() as s:
        sess, run = await session_store.create_session_and_run(
            s,
            user_id=u1.id,
            agent_id=ag.id,
            title="图片消息",
            prompt="",
            initial_messages=[{"role": "user", "content": ""}],
            bind_attachment_ids=["a1"],
        )
        rows = await msg_store.list_session_messages(s, sess.id)
        assert len(rows) == 1
        d = msg_store.message_to_dict(rows[0])
        assert d["role"] == "user"
        assert d["content"] == ""
        assert d["attachments"][0]["id"] == "a1"
        assert d["attachments"][0]["storage_key"] == key

    # 同一附件不可二次绑定到另一会话(原子 CAS 拒绝)
    async with session_factory() as s:
        with pytest.raises(att_store.AttachmentBindError):
            await session_store.create_session_and_run(
                s,
                user_id=u1.id,
                agent_id=ag.id,
                title="重复绑定",
                prompt="hi",
                initial_messages=[{"role": "user", "content": "hi"}],
                bind_attachment_ids=["a1"],
            )

    # 跨会话隔离校验
    async with session_factory() as s:
        assert await att_store.get_session_attachment(s, u1.id, sess.id, "a1") is not None
        assert await att_store.get_session_attachment(s, u1.id, "other-sess", "a1") is None
        assert await att_store.get_session_attachment(s, u2.id, sess.id, "a1") is None

    # 删会话清理 attachments 元数据行,但 S3 对象只追加不在线物理删除
    async with session_factory() as s:
        assert await session_store.delete_session(s, u1.id, sess.id) is True
        assert await att_store.get_owned_attachment(s, u1.id, "a1") is None
    assert await storage.exists(key) is True
