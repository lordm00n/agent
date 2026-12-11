"""ObjectStorage 接口与实现:业务只依赖接口,测试可注入本地/fake。"""

from .base import ObjectStorage, StorageError, normalize_key
from .local import LocalObjectStorage
from .s3 import S3ObjectStorage

__all__ = ["ObjectStorage", "StorageError", "LocalObjectStorage", "S3ObjectStorage", "normalize_key"]
