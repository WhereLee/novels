import secrets
import uuid
from typing import cast

from argon2 import PasswordHasher

from .config import settings
from .errors import ServiceError
from .redis import redis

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


async def session_user_id(token: str) -> uuid.UUID | None:
    raw = cast(str | None, await redis.get(SESSION_PREFIX + token))
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


async def rate_limit(key: str, limit: int, window: int) -> None:
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, window)
    if count > limit:
        raise ServiceError("操作过于频繁，请稍后再试", 429)
