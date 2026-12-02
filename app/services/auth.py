import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.errors import ServiceError
from ..core.security import hash_password, verify_password
from ..models import User
from ..repositories import users as users_repo

logger = logging.getLogger("novels.auth")


async def register(session: AsyncSession, username: str, password: str) -> User:
    if await users_repo.get_by_username(session, username):
        raise ServiceError("用户名已被占用", 409)
    user = User(username=username, password_hash=hash_password(password))
    users_repo.add(session, user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ServiceError("用户名已被占用", 409) from None
    await session.refresh(user)
    return user


async def authenticate(session: AsyncSession, username: str, password: str) -> User:
    user = await users_repo.get_by_username(session, username)
    if user is None or not verify_password(user.password_hash, password):
        raise ServiceError("用户名或密码错误", 401)
    return user
