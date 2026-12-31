"""图片魔数校验、防解压炸弹、等比缩放与 GIF RGBA 合成去重抽帧(Pillow 纯函数)。"""

from dataclasses import dataclass
import hashlib
import io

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
        img.save(buf, format="PNG", optimize=True)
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
        img.load()
        img = ImageOps.exif_transpose(img)
        if fmt == "JPEG":
            converted = img.convert("RGB")
            out_fmt = "JPEG"
        elif _has_alpha(img):
            converted = img.convert("RGBA")
            out_fmt = fmt
        else:
            converted = img.convert("RGB")
            out_fmt = fmt
        if max(converted.size) > max_edge:
            converted.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = _encode_image(converted, out_fmt)
        media_type, ext = _STATIC_FORMATS[out_fmt]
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


def normalize_uploaded_image(raw: bytes, *, max_edge: int = MAX_IMAGE_EDGE) -> NormalizedImage:
    """统一上传入口:静态图缩放规范化,GIF 校验后原样持久化供预览与抽帧。"""
    img = _open_checked(raw)
    fmt = (img.format or "").upper()
    img.close()
    if fmt == "GIF":
        return validate_gif_upload(raw)
    if fmt in _STATIC_FORMATS:
        return normalize_static_image(raw, max_edge=max_edge)
    raise ImageValidationError("仅支持 PNG、JPEG、WebP 或 GIF 图片格式")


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
        n_frames = min(getattr(img, "n_frames", 1), _MAX_GIF_SCAN_FRAMES)
        # 逐帧顺序 seek 并合成 RGBA,避免增量/局部 disposal 帧产生残影
        all_frames: list[tuple[float, Image.Image]] = []
        t_ms = 0
        for idx in range(n_frames):
            img.seek(idx)
            rgba = img.convert("RGBA")
            all_frames.append((t_ms / 1000.0, rgba))
            dur = img.info.get("duration", 100)
            t_ms += dur if isinstance(dur, (int, float)) and dur > 0 else 100
        total_sec = t_ms / 1000.0
    finally:
        img.close()

    # 按时间窗筛选候选帧;若窗口内无帧则取最接近 start_sec 的单帧兜底
    in_window = [
        (t, fr)
        for t, fr in all_frames
        if (start_sec is None or t >= start_sec - 1e-6) and (end_sec is None or t <= end_sec + 1e-6)
    ]
    if not in_window:
        anchor = start_sec if start_sec is not None else 0.0
        in_window = [min(all_frames, key=lambda item: abs(item[0] - anchor))]

    # 64x64 灰度帧差去重,保留变化分数供关键帧挑选
    unique: list[tuple[float, Image.Image, float]] = []
    prev_thumb: Image.Image | None = None
    for t, fr in in_window:
        thumb = fr.convert("L").resize((64, 64), Image.Resampling.BILINEAR)
        if prev_thumb is None:
            unique.append((t, fr, 0.0))
            prev_thumb = thumb
        else:
            score = _frame_diff(prev_thumb, thumb)
            if score >= _MIN_GIF_FRAME_DIFF:
                unique.append((t, fr, score))
                prev_thumb = thumb
    # 窗口末帧若被去重但与首帧时间不同,保留末帧方便呈现终态
    if len(in_window) > 1 and unique[-1][0] != in_window[-1][0]:
        last_t, last_fr = in_window[-1]
        last_thumb = last_fr.convert("L").resize((64, 64), Image.Resampling.BILINEAR)
        last_score = _frame_diff(prev_thumb, last_thumb) if prev_thumb is not None else 0.0
        if last_score >= 0.3:
            unique.append((last_t, last_fr, last_score))

    if len(unique) <= target_n:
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
    for rank, (t, fr, _score) in enumerate(chosen, start=1):
        out_img = fr.copy()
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
        "total_frames": n_frames,
        "duration_sec": round(total_sec, 2),
        "selected_frames": total_selected,
        "window_start_sec": round(start_sec, 2) if start_sec is not None else 0.0,
        "window_end_sec": round(end_sec, 2) if end_sec is not None else round(total_sec, 2),
    }
    return results, meta
