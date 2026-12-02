import asyncio
import json
import re
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from . import events, llm
from .auth import (
    SESSION_COOKIE,
    create_session,
    current_user,
    destroy_session,
    hash_password,
    rate_limit,
    verify_password,
)
from .config import ROOT, settings
from .db import SessionLocal, engine, get_session
from .models import Conversation, Message, User
from .redis_client import redis
from .schemas import (
    ChatRequest,
    ConversationPatch,
    LoginRequest,
    RegisterRequest,
)

WEB_DIST = ROOT / "web" / "dist"
USERNAME_RE = re.compile(r"[\w\-]{2,32}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    await redis.ping()
    yield
    await redis.aclose()
    await engine.dispose()


app = FastAPI(title="novels", lifespan=lifespan)


@app.middleware("http")
async def same_origin_guard(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin:
            if urlsplit(origin).netloc != urlsplit(settings.app_origin).netloc:
                return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def make_title(content: str) -> str:
    t = " ".join(content.strip().split())
    return t[:20] + ("…" if len(t) > 20 else "")


def conv_dict(c: Conversation) -> dict:
    return {
        "id": str(c.id),
        "title": c.title,
        "model": c.model,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def msg_dict(m: Message) -> dict:
    return {
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "reasoning": m.reasoning,
        "reasoning_ms": m.reasoning_ms,
        "tokens_in": m.tokens_in,
        "tokens_out": m.tokens_out,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def set_session_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_ttl,
        httponly=True,
        samesite="lax",
        path="/",
    )


async def owned_conversation(
    session: AsyncSession, user: User, cid: str
) -> Conversation:
    try:
        conv_id = uuid.UUID(cid)
    except ValueError:
        raise HTTPException(404, "会话不存在")
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != user.id:
        raise HTTPException(404, "会话不存在")
    return conv


# ---------- auth ----------


@app.post("/api/auth/register")
async def register(
    req: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    await rate_limit(f"novels:rl:register:{client_ip(request)}", 10, 60)
    username = req.username.strip()
    if not USERNAME_RE.fullmatch(username):
        raise HTTPException(400, "用户名需为 2-32 位字母、数字、下划线或中文")
    exists = await session.scalar(
        select(User.id).where(func.lower(User.username) == username.lower())
    )
    if exists:
        raise HTTPException(409, "用户名已被占用")
    user = User(username=username, password_hash=hash_password(req.password))
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "用户名已被占用")
    await session.refresh(user)
    token = await create_session(user.id)
    response = JSONResponse(
        {"user": {"id": str(user.id), "username": user.username}}
    )
    set_session_cookie(response, token)
    return response


@app.post("/api/auth/login")
async def login(
    req: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    ip = client_ip(request)
    await rate_limit(f"novels:rl:login:{ip}", 20, 60)
    username = req.username.strip()
    await rate_limit(f"novels:rl:login:user:{username.lower()}", 10, 60)
    user = await session.scalar(
        select(User).where(func.lower(User.username) == username.lower())
    )
    if user is None or not verify_password(user.password_hash, req.password):
        raise HTTPException(401, "用户名或密码错误")
    token = await create_session(user.id)
    response = JSONResponse(
        {"user": {"id": str(user.id), "username": user.username}}
    )
    set_session_cookie(response, token)
    return response


@app.post("/api/auth/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await destroy_session(token)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/api/auth/me")
async def me(user: User = Depends(current_user)):
    return {"user": {"id": str(user.id), "username": user.username}}


# ---------- models ----------


@app.get("/api/models")
async def models(user: User = Depends(current_user)):
    configured = [settings.model_default, settings.model_alt]
    upstream = await llm.list_upstream_models()
    if upstream:
        present = [m for m in configured if m in upstream]
        if present:
            default = (
                settings.model_default
                if settings.model_default in present
                else present[0]
            )
            return {"models": present, "default": default, "source": "upstream"}
    return {"models": configured, "default": configured[0], "source": "fallback"}


# ---------- conversations ----------


@app.get("/api/conversations")
async def conversations(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    rows = (
        await session.scalars(
            select(Conversation)
            .where(Conversation.user_id == user.id)
            .order_by(Conversation.updated_at.desc())
        )
    ).all()
    return {"conversations": [conv_dict(c) for c in rows]}


@app.patch("/api/conversations/{cid}")
async def patch_conversation(
    cid: str,
    body: ConversationPatch,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await owned_conversation(session, user, cid)
    if body.title is not None:
        conv.title = body.title
    if body.model is not None:
        conv.model = body.model
    conv.updated_at = func.now()
    await session.commit()
    await session.refresh(conv)
    payload = conv_dict(conv)
    await events.publish(str(user.id), {"type": "conversation.updated", "conversation": payload})
    return {"conversation": payload}


@app.delete("/api/conversations/{cid}")
async def remove_conversation(
    cid: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await owned_conversation(session, user, cid)
    await session.execute(delete(Conversation).where(Conversation.id == conv.id))
    await session.commit()
    await events.publish(
        str(user.id), {"type": "conversation.deleted", "id": str(conv.id)}
    )
    return {"ok": True}


@app.get("/api/conversations/{cid}/messages")
async def messages(
    cid: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await owned_conversation(session, user, cid)
    rows = (
        await session.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.id)
        )
    ).all()
    totals = await session.execute(
        select(
            func.coalesce(func.sum(Message.tokens_in), 0),
            func.coalesce(func.sum(Message.tokens_out), 0),
            func.count(Message.id),
        ).where(Message.conversation_id == conv.id)
    )
    tin, tout, count = totals.one()
    return {
        "conversation": conv_dict(conv),
        "messages": [msg_dict(m) for m in rows],
        "totals": {"tokens_in": tin, "tokens_out": tout, "message_count": count},
    }


# ---------- events ----------


@app.get("/api/events")
async def event_stream(request: Request, user: User = Depends(current_user)):
    async def gen():
        cursor = request.headers.get("last-event-id") or "$"
        try:
            yield ": connected\n\n"
            while True:
                entries = await events.read(str(user.id), cursor)
                if entries:
                    for entry_id, ev in entries:
                        cursor = entry_id
                        yield f"id: {entry_id}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                else:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- chat ----------


@app.post("/api/chat")
async def chat(
    req: ChatRequest,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if not settings.api_key:
        raise HTTPException(400, "尚未配置 MIMO_API_KEY，请在 .env 中填入后重启服务")
    content = req.content.strip()
    if not content:
        raise HTTPException(400, "消息不能为空")
    await rate_limit(f"novels:rl:chat:{user.id}", 30, 60)

    conv: Conversation | None = None
    if req.conversation_id:
        conv = await owned_conversation(session, user, req.conversation_id)
    model = req.model or (conv.model if conv else settings.model_default)

    created = False
    if conv is None:
        conv = Conversation(
            user_id=user.id, title=make_title(content), model=model
        )
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        created = True
    elif req.model and req.model != conv.model:
        conv.model = req.model
        conv.updated_at = func.now()
        await session.commit()
        await session.refresh(conv)
        await events.publish(
            str(user.id),
            {"type": "conversation.updated", "conversation": conv_dict(conv)},
        )

    user_msg = Message(conversation_id=conv.id, role="user", content=content)
    session.add(user_msg)
    await session.commit()
    await session.refresh(user_msg)
    if created:
        await events.publish(
            str(user.id),
            {"type": "conversation.created", "conversation": conv_dict(conv)},
        )

    history_rows = (
        await session.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.id)
        )
    ).all()
    history = [
        {"role": m.role, "content": m.content}
        for m in history_rows
        if m.role in ("user", "assistant")
    ]

    conv_payload = conv_dict(conv)
    user_msg_id = user_msg.id
    conv_id = conv.id
    user_id = str(user.id)

    async def persist_assistant(
        text_content: str,
        reasoning: str,
        reasoning_ms: int | None,
        tokens_in: int | None,
        tokens_out: int | None,
    ) -> int | None:
        async with SessionLocal() as s:
            m = Message(
                conversation_id=conv_id,
                role="assistant",
                content=text_content,
                reasoning=reasoning or None,
                reasoning_ms=reasoning_ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            s.add(m)
            conv_row = await s.get(Conversation, conv_id)
            if conv_row is not None:
                conv_row.updated_at = func.now()
            await s.commit()
            await s.refresh(m)
            return m.id

    async def event_stream():
        yield sse(
            {
                "type": "meta",
                "conversation": conv_payload,
                "user_message_id": user_msg_id,
            }
        )
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tokens_in: int | None = None
        tokens_out: int | None = None
        t_reasoning: float | None = None
        t_content: float | None = None
        try:
            stream = await llm.stream_chat(model, history)
            async with stream:
                async for chunk in stream:
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        rc = getattr(delta, "reasoning_content", None)
                        if rc:
                            if t_reasoning is None:
                                t_reasoning = time.monotonic()
                            reasoning_parts.append(rc)
                            yield sse({"type": "reasoning", "text": rc})
                        piece = getattr(delta, "content", None)
                        if piece:
                            if t_content is None:
                                t_content = time.monotonic()
                            content_parts.append(piece)
                            yield sse({"type": "delta", "text": piece})
                    usage = getattr(chunk, "usage", None)
                    if usage:
                        tokens_in = usage.prompt_tokens
                        tokens_out = usage.completion_tokens
        except asyncio.CancelledError:
            await _persist_quietly(
                persist_assistant,
                content_parts,
                reasoning_parts,
                t_reasoning,
                t_content,
                tokens_in,
                tokens_out,
            )
            raise
        except Exception as e:
            await _persist_quietly(
                persist_assistant,
                content_parts,
                reasoning_parts,
                t_reasoning,
                t_content,
                tokens_in,
                tokens_out,
            )
            yield sse({"type": "error", "message": llm.describe_error(e)})
            return

        text_out = "".join(content_parts)
        reasoning_out = "".join(reasoning_parts)
        if not text_out and not reasoning_out:
            yield sse({"type": "error", "message": "模型没有返回内容，再试一次"})
            return
        mid = await persist_assistant(
            text_out,
            reasoning_out,
            _reasoning_ms(t_reasoning, t_content),
            tokens_in,
            tokens_out,
        )
        yield sse(
            {
                "type": "done",
                "message_id": mid,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
            }
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _reasoning_ms(t_reasoning: float | None, t_content: float | None) -> int | None:
    if t_reasoning is None:
        return None
    end = t_content if t_content is not None else time.monotonic()
    return max(0, int((end - t_reasoning) * 1000))


async def _persist_quietly(
    persist,
    content_parts: list[str],
    reasoning_parts: list[str],
    t_reasoning: float | None,
    t_content: float | None,
    tokens_in: int | None,
    tokens_out: int | None,
) -> None:
    text_out = "".join(content_parts)
    reasoning_out = "".join(reasoning_parts)
    if not text_out and not reasoning_out:
        return
    try:
        await persist(
            text_out,
            reasoning_out,
            _reasoning_ms(t_reasoning, t_content),
            tokens_in,
            tokens_out,
        )
    except Exception:
        pass


# ---------- static ----------


if WEB_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
async def spa(path: str):
    if path.startswith("api"):
        raise HTTPException(404)
    if path:
        file = WEB_DIST / path
        if file.is_file():
            return FileResponse(file)
    index = WEB_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    raise HTTPException(404, "前端尚未构建：cd web && npm run build")
