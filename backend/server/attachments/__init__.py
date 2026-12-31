"""图片附件处理与对象存储封装(仅宿主侧后端使用,不进入沙箱)。"""

from .image_ops import (
    DEFAULT_GIF_MAX_FRAMES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_DECODE_PIXELS,
    MAX_IMAGE_EDGE,
    MAX_UPLOAD_BYTES,
    ImageValidationError,
    NormalizedImage,
    extract_gif_keyframes,
    normalize_static_image,
    normalize_uploaded_image,
    validate_gif_upload,
)
from .store import AttachmentStore

__all__ = [
    "AttachmentStore",
    "DEFAULT_GIF_MAX_FRAMES",
    "ImageValidationError",
    "MAX_ATTACHMENTS_PER_MESSAGE",
    "MAX_DECODE_PIXELS",
    "MAX_IMAGE_EDGE",
    "MAX_UPLOAD_BYTES",
    "NormalizedImage",
    "extract_gif_keyframes",
    "normalize_static_image",
    "normalize_uploaded_image",
    "validate_gif_upload",
]
