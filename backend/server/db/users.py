"""users 表的存取层(store):唯一碰 SQL 的地方,模块级 async 函数。"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import User


async def create_user(session: AsyncSession, username: str, password_hash: str) -> User | None:
    """唯一用户名冲突返回 None(吞 IntegrityError),路由据此回 409。"""
    user = User(id=User.new_id(), username=username, password_hash=password_hash)
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    return user


async def get_by_username(session: AsyncSession, username: str) -> User | None:
    result = await session.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


async def get_user(session: AsyncSession, user_id: str) -> User | None:
    return await session.get(User, user_id)
