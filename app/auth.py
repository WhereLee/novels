import secrets
import uuid

from argon2 import PasswordHasher
from fastapi import Cookie, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .db import get_session
from .models import User
from .redis_client import redis

SESSION_COOKIE = "novels_session"
SESSION_PREFIX = "novels:session:"

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except Exception:
        return False


async def create_session(user_id: uuid.UUID) -> str:
    token = secrets.token_urlsafe(32)
    await redis.set(SESSION_PREFIX + token, str(user_id), ex=settings.session_ttl)
    return token


async def destroy_session(token: str) -> None:
    await redis.delete(SESSION_PREFIX + token)


async def current_user(
    session: AsyncSession = Depends(get_session),
    token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> User:
    if not token:
        raise HTTPException(401, "未登录")
    user_id = await redis.get(SESSION_PREFIX + token)
    if not user_id:
        raise HTTPException(401, "登录已过期，请重新登录")
    user = await session.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(401, "账号不存在，请重新登录")
    return user


async def rate_limit(key: str, limit: int, window: int) -> None:
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, window)
    if count > limit:
        raise HTTPException(429, "操作过于频繁，请稍后再试")
