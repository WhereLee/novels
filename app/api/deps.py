from fastapi import Cookie, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.errors import ServiceError
from ..core.security import SESSION_COOKIE, session_user_id
from ..models import User
from ..repositories import users as users_repo


async def current_user(
    session: AsyncSession = Depends(get_session),
    token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> User:
    if not token:
        raise ServiceError("未登录", 401)
    user_id = await session_user_id(token)
    if user_id is None:
        raise ServiceError("登录已过期，请重新登录", 401)
    user = await users_repo.get_by_id(session, user_id)
    if user is None:
        raise ServiceError("账号不存在，请重新登录", 401)
    return user


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"
