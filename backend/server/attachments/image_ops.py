"""图片魔数校验、防解压炸弹、等比缩放与 GIF RGBA 合成去重抽帧(Pillow 纯函数)。"""

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageOps, ImageStat, UnidentifiedImageError

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_ATTACHMENTS_PER_MESSAGE = 8
MAX_IMAGE_EDGE = 1280
MAX_DECODE_PIXELS = 4096 * 4096  # 16.7M pixels 防解压炸弹
DEFAULT_GIF_MAX_FRAMES = 6
_MIN_GIF_FRAME_DIFF = 1.5  # 64x64 灰度均值绝对差阈值(去重静止帧)
_MAX_GIF_SCAN_FRAMES = 600  # 防止极端超长 GIF 拖慢解码

_STATIC_FORMATS: dict[str, tuple[str, str]] = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
}


class ImageValidationError(ValueError):
    """图片格式、大小或像素边界校验失败。"""


@dataclass(frozen=True)
class NormalizedImage:
    data: bytes
    media_type: str
    ext: str
    width: int
    height: int
    sha256: str
    byte_size: int
    label: str | None = None


def _check_raw_bounds(raw: bytes) -> None:
    if not raw:
        raise ImageValidationError("图片内容为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ImageValidationError("单张图片大小不能超过 10MB")


def _open_checked(raw: bytes) -> Image.Image:
    _check_raw_bounds(raw)
    try:
        img = Image.open(io.BytesIO(raw))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ImageValidationError("仅支持 PNG、JPEG、WebP 或 GIF 图片格式") from exc
    w, h = img.size
    if w <= 0 or h <= 0 or w * h > MAX_DECODE_PIXELS:
        img.close()
        raise ImageValidationError("图片分辨率超出限制（最大 4096×4096 像素）")
    return img


def _encode_image(img: Image.Image, fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=85, optimize=True)
    elif fmt == "WEBP":
        img.save(buf, format="WEBP", quality=85)
    else:
        # PNG 仍无损;避免每次看图都做最高压缩级别的搜索。
        img.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def _has_alpha(img: Image.Image) -> bool:
    return img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info


def normalize_static_image(raw: bytes, *, max_edge: int = MAX_IMAGE_EDGE) -> NormalizedImage:
    """校验魔数与像素上限，转 8-bit sRGB/sRGBA，长边缩至 <= max_edge 并重新编码。"""
    img = _open_checked(raw)
    try:
        fmt = (img.format or "").upper()
        if fmt not in _STATIC_FORMATS:
            raise ImageValidationError("仅支持 PNG、JPEG 或 WebP 静态图片")
        ImageOps.exif_transpose(img, in_place=True)  # 内部先 load;常见 RGB 截图无需两次整图拷贝
        mode = "RGBA" if fmt != "JPEG" and _has_alpha(img) else "RGB"
        converted = img if img.mode == mode else img.convert(mode)
        if max(converted.size) > max_edge:
            converted.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = _encode_image(converted, fmt)
        media_type, ext = _STATIC_FORMATS[fmt]
        return NormalizedImage(
            data=out,
            media_type=media_type,
            ext=ext,
            width=converted.width,
            height=converted.height,
            sha256=hashlib.sha256(out).hexdigest(),
            byte_size=len(out),
        )
    finally:
        img.close()


def validate_gif_upload(raw: bytes) -> NormalizedImage:
    """校验用户上传的 GIF 魔数/大小/像素并返回规范元数据(发模型时再抽静帧,绝不直发 image/gif)。"""
    img = _open_checked(raw)
    try:
        if (img.format or "").upper() != "GIF":
            raise ImageValidationError("不是有效的 GIF 图片")
        img.seek(0)
        img.load()
        return NormalizedImage(
            data=raw,
            media_type="image/gif",
            ext="gif",
            width=img.width,
            height=img.height,
            sha256=hashlib.sha256(raw).hexdigest(),
            byte_size=len(raw),
        )
    finally:
        img.close()


def has_gif_header(raw: bytes) -> bool:
    """只做分流,格式、字节数和像素仍由 _open_checked 和解码器校验。"""
    return raw.startswith((b"GIF87a", b"GIF89a"))


def normalize_uploaded_image(raw: bytes, *, max_edge: int = MAX_IMAGE_EDGE) -> NormalizedImage:
    """统一上传入口:静态图缩放规范化,GIF 校验后原样持久化供预览与抽帧。"""
    if has_gif_header(raw):
        return validate_gif_upload(raw)
    return normalize_static_image(raw, max_edge=max_edge)


def _frame_diff(prev_thumb: Image.Image, cur_thumb: Image.Image) -> float:
    diff = ImageChops.difference(prev_thumb, cur_thumb)
    return float(ImageStat.Stat(diff).mean[0])


def extract_gif_keyframes(
    raw: bytes,
    *,
    max_frames: int = DEFAULT_GIF_MAX_FRAMES,
    start_sec: float | None = None,
    end_sec: float | None = None,
    max_edge: int = MAX_IMAGE_EDGE,
) -> tuple[list[NormalizedImage], dict]:
    """逐帧 RGBA 完整合成 → 64×64 灰度帧差去重 → 变化优先 + 均匀兜底抽取静态 PNG 关键帧。"""
    if start_sec is not None and start_sec < 0:
        raise ImageValidationError("start_sec 不能小于 0")
    if end_sec is not None and end_sec < 0:
        raise ImageValidationError("end_sec 不能小于 0")
    if start_sec is not None and end_sec is not None and end_sec < start_sec:
        raise ImageValidationError("end_sec 必须大于等于 start_sec")
    target_n = max(1, min(int(max_frames), 8))

    img = _open_checked(raw)
    try:
        if (img.format or "").upper() != "GIF":
            raise ImageValidationError("输入不是 GIF 图片")
        return _sample_gif(img, target_n, start_sec, end_sec, max_edge)
    finally:
        img.close()


def _sample_gif(img, target_n, start_sec, end_sec, max_edge):
    # Pillow 的 n_frames 会预扫完整文件。顺序合成时直接计时、去重,候选只保留时间/帧号/分数。
    times: list[float] = []
    unique: list[tuple[float, int, float]] = []
    retained: dict[int, Image.Image] = {}
    remaining_pixels = MAX_DECODE_PIXELS
    prev_thumb: Image.Image | None = None
    last = None
    t_ms = 0
    for idx in range(_MAX_GIF_SCAN_FRAMES):
        try:
            img.seek(idx)
        except EOFError:
            break
        pixels = img.width * img.height
        if pixels > MAX_DECODE_PIXELS:
            raise ImageValidationError("GIF 帧分辨率超出像素限制")
        img.load()
        t = t_ms / 1000.0
        times.append(t)
        dur = img.info.get("duration", 100)
        t_ms += dur if isinstance(dur, (int, float)) and dur > 0 else 100
        if (start_sec is not None and t < start_sec - 1e-6) or (end_sec is not None and t > end_sec + 1e-6):
            continue
        rgba = img.convert("RGBA")
        thumb = rgba.convert("L").resize((64, 64), Image.Resampling.BILINEAR)
        score = _frame_diff(prev_thumb, thumb) if prev_thumb is not None else 0.0
        last = (t, idx, score)
        if prev_thumb is None or score >= _MIN_GIF_FRAME_DIFF:
            unique.append(last)
            prev_thumb = thumb
            # 短动画一次解码即可;超过约 64 MiB 时只对最终入选帧重新 seek,不持有 600 张大图。
            if pixels <= remaining_pixels:
                retained[idx] = rgba
                remaining_pixels -= pixels
    total_sec = t_ms / 1000.0
    if not unique:
        anchor = start_sec or 0.0
        nearest = min(range(len(times)), key=lambda i: abs(times[i] - anchor))
        unique.append((times[nearest], nearest, 0.0))
    elif last and unique[-1][1] != last[1] and last[2] >= 0.3:
        unique.append(last)  # 窗口末帧保留微小但可见的变化

    if target_n == 1:
        chosen = unique[:1]
    elif len(unique) <= target_n:
        chosen = unique
    else:
        chosen_idx: set[int] = {0, len(unique) - 1}
        remaining = target_n - len(chosen_idx)
        # 一半名额给变化最剧烈的关键动作帧,其余按索引均匀覆盖全时间轴
        change_quota = max(1, remaining // 2) if remaining > 0 else 0
        middle = [i for i in range(1, len(unique) - 1)]
        for i in sorted(middle, key=lambda idx: unique[idx][2], reverse=True):
            if len(chosen_idx) >= 2 + change_quota:
                break
            chosen_idx.add(i)
        if len(chosen_idx) < target_n:
            step = (len(unique) - 1) / max(1, target_n - 1)
            for k in range(1, target_n - 1):
                if len(chosen_idx) >= target_n:
                    break
                cand = round(k * step)
                if cand not in chosen_idx:
                    chosen_idx.add(cand)
        for i in middle:
            if len(chosen_idx) >= target_n:
                break
            chosen_idx.add(i)
        chosen = [unique[i] for i in sorted(chosen_idx)]

    results: list[NormalizedImage] = []
    total_selected = len(chosen)
    for rank, (t, idx, _score) in enumerate(chosen, start=1):
        out_img = retained.pop(idx, None)
        if out_img is None:
            img.seek(idx)
            out_img = img.convert("RGBA")
        if max(out_img.size) > max_edge:
            out_img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        # 若无有效透明像素,转 RGB 缩小 PNG 体积
        if out_img.getextrema()[3][0] == 255:
            out_img = out_img.convert("RGB")
        png_bytes = _encode_image(out_img, "PNG")
        results.append(
            NormalizedImage(
                data=png_bytes,
                media_type="image/png",
                ext="png",
                width=out_img.width,
                height=out_img.height,
                sha256=hashlib.sha256(png_bytes).hexdigest(),
                byte_size=len(png_bytes),
                label=f"Frame {rank}/{total_selected} (t={t:.1f}s)",
            )
        )

    meta = {
        "total_frames": len(times),
        "duration_sec": round(total_sec, 2),
        "selected_frames": total_selected,
        "window_start_sec": round(start_sec, 2) if start_sec is not None else 0.0,
        "window_end_sec": round(end_sec, 2) if end_sec is not None else round(total_sec, 2),
    }
    return results, meta
