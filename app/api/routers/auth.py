import logging
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...core.db import get_session
from ...core.errors import ServiceError
from ...core.security import (
    SESSION_COOKIE,
    create_session,
    destroy_session,
    rate_limit,
)
from ...schemas import LoginRequest, RegisterRequest
from ...services import auth as auth_service
from ..deps import client_ip, current_user

router = APIRouter()
logger = logging.getLogger("novels.api")
USERNAME_RE = re.compile(r"[\w\-]{2,32}")


def _auth_response(user) -> JSONResponse:
    response = JSONResponse(
        {"user": {"id": str(user.id), "username": user.username}}
    )
    return response


def _set_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_ttl,
        httponly=True,
        samesite="lax",
        path="/",
    )


@router.post("/api/auth/register")
async def register(
    req: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    await rate_limit(f"novels:rl:register:{client_ip(request)}", 10, 60)
    username = req.username.strip()
    if not USERNAME_RE.fullmatch(username):
        raise ServiceError("用户名需为 2-32 位字母、数字、下划线或中文")
    user = await auth_service.register(session, username, req.password)
    logger.info("register user=%s ip=%s", user.username, client_ip(request))
    token = await create_session(user.id)
    response = _auth_response(user)
    _set_cookie(response, token)
    return response


@router.post("/api/auth/login")
async def login(
    req: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    ip = client_ip(request)
    await rate_limit(f"novels:rl:login:{ip}", 20, 60)
    username = req.username.strip()
    await rate_limit(f"novels:rl:login:user:{username.lower()}", 10, 60)
    try:
        user = await auth_service.authenticate(session, username, req.password)
    except ServiceError:
        logger.warning("login_failed user=%s ip=%s", username, ip)
        raise
    logger.info("login user=%s ip=%s", user.username, ip)
    token = await create_session(user.id)
    response = _auth_response(user)
    _set_cookie(response, token)
    return response


@router.post("/api/auth/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await destroy_session(token)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/api/auth/me")
async def me(user=Depends(current_user)):
    return {"user": {"id": str(user.id), "username": user.username}}
