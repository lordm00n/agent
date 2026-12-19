"""Agent / Skills 路由的存储与并发错误边界。"""

import logging
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import StaleDataError

from server.skills.library import PublishConflict, RevisionConflict
from server.storage.base import StorageError

logger = logging.getLogger(__name__)


@contextmanager
def library_errors():
    try:
        yield
    except (RevisionConflict, PublishConflict) as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except ValueError as e:
        status = 404 if str(e) in ("agent not found", "skill not found") else 400
        raise HTTPException(status_code=status, detail=str(e)) from None
    except (StorageError, OSError) as e:
        logger.exception("Agent/Skill object storage failed")
        raise HTTPException(status_code=503, detail="暂时无法读写文件，请稍后重试。") from e
    except SQLAlchemyError as e:
        logger.exception("Agent/Skill database operation failed")
        # MySQL 重复键 / 锁等待超时 / 死锁,以及本地 SQLite 的相应错误。
        orig = getattr(e, "orig", None)
        code = orig.args[0] if orig and orig.args else None
        if (isinstance(e, StaleDataError) or code in (1062, 1205, 1213)
                or getattr(orig, "sqlite_errorcode", None) in (5, 6, 1555, 2067)):
            raise HTTPException(status_code=409, detail="名称或版本冲突，请先复制本地修改，再刷新核对后重试。") from e
        raise HTTPException(status_code=503, detail="暂时无法确认操作结果，请刷新核对后重试。") from e
