import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from . import compression, events, jobs, llm, metrics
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
from .logging_setup import request_id_var, setup_logging
from .models import Compression, Conversation, Message, User
from .redis_client import redis
from .schemas import (
    ChatRequest,
    CompressRequest,
    ConversationPatch,
    LoginRequest,
    RegisterRequest,
)
from .serializers import conv_dict, make_title, msg_dict

setup_logging()
logger = logging.getLogger("novels.api")

WEB_DIST = ROOT / "web" / "dist"
USERNAME_RE = re.compile(r"[\w\-]{2,32}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    await redis.ping()
    stop_event = asyncio.Event()
    consumer = asyncio.create_task(jobs.consumer_loop(stop_event))
    logger.info("startup complete")
    yield
    stop_event.set()
    consumer.cancel()
    with suppress(asyncio.CancelledError):
        await consumer
    await redis.aclose()
    await engine.dispose()
    logger.info("shutdown complete")


app = FastAPI(title="novels", lifespan=lifespan)


@app.middleware("http")
async def observability(request: Request, call_next):
    rid = uuid.uuid4().hex[:12]
    token = request_id_var.set(rid)
    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("api_error %s %s", request.method, request.url.path)
        request_id_var.reset(token)
        raise
    duration = int((time.monotonic() - start) * 1000)
    path = request.url.path
    if not path.startswith("/assets") and path != "/metrics":
        route = request.scope.get("route")
        path_label = getattr(route, "path", None) or path
        status_label = str(response.status_code)
        metrics.API_REQUESTS.labels(request.method, path_label, status_label).inc()
        metrics.API_DURATION.labels(request.method, path_label).observe(
            duration / 1000
        )
        level = logging.WARNING if response.status_code >= 400 else logging.INFO
        logger.log(
            level,
            "api %s %s -> %d (%dms)",
            request.method,
            path,
            response.status_code,
            duration,
        )
        if duration >= settings.slow_request_ms:
            logger.warning(
                "slow_request %s %s -> %d (%dms, threshold=%dms)",
                request.method,
                path,
                response.status_code,
                duration,
                settings.slow_request_ms,
            )
    response.headers["X-Request-ID"] = rid
    if path.startswith("/assets") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    request_id_var.reset(token)
    return response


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


async def run_compression_job(
    session: AsyncSession,
    conv: Conversation,
    user_id: str,
    kind: str,
    keep_tokens: int | None = None,
) -> dict:
    job_id, queued = await jobs.enqueue(str(conv.id), user_id, kind, keep_tokens)
    if not queued:
        logger.info("joined_compression_job conv=%s job=%s", conv.id, job_id)
    data = await jobs.wait_for_job(job_id)
    state = data.get("state")
    if state == "failed":
        raise HTTPException(502, f"上下文压缩失败：{data.get('message', '未知错误')}")
    if state == "timeout":
        raise HTTPException(504, "上下文压缩超时，请稍后重试")
    session.expire_all()
    return data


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
    logger.info("register user=%s ip=%s", user.username, client_ip(request))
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
        logger.warning("login_failed user=%s ip=%s", username, ip)
        raise HTTPException(401, "用户名或密码错误")
    logger.info("login user=%s ip=%s", user.username, ip)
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


# ---------- health / models ----------


@app.get("/metrics", include_in_schema=False)
async def metrics_endpoint():
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


@app.get("/api/health")
async def health():
    db_ok = True
    redis_ok = True
    try:
        async with SessionLocal() as s:
            await s.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    try:
        await redis.ping()
    except Exception:
        redis_ok = False
    return {
        "ok": db_ok and redis_ok,
        "db": db_ok,
        "redis": redis_ok,
        "has_key": bool(settings.api_key),
    }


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
            return {
                "models": present,
                "default": default,
                "source": "upstream",
                "context_budget": settings.context_budget,
                "context_trigger": int(
                    settings.context_budget * settings.context_trigger_ratio
                ),
            }
    return {
        "models": configured,
        "default": configured[0],
        "source": "fallback",
        "context_budget": settings.context_budget,
        "context_trigger": int(
            settings.context_budget * settings.context_trigger_ratio
        ),
    }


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
    if body.auto_compress is not None:
        conv.auto_compress = body.auto_compress
    if body.context_limit is not None:
        conv.context_limit = body.context_limit
    conv.updated_at = func.now()
    await session.commit()
    await session.refresh(conv)
    payload = conv_dict(conv)
    await events.publish(
        str(user.id), {"type": "conversation.updated", "conversation": payload}
    )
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
    limit: int = Query(100, ge=1, le=500),
    before_id: int | None = Query(None),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await owned_conversation(session, user, cid)
    stmt = select(Message).where(Message.conversation_id == conv.id)
    if before_id is not None:
        stmt = stmt.where(Message.id < before_id)
    rows = list(
        await session.scalars(stmt.order_by(Message.id.desc()).limit(limit + 1))
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    totals = await session.execute(
        select(
            func.coalesce(func.sum(Message.tokens_in), 0),
            func.coalesce(func.sum(Message.tokens_out), 0),
            func.count(Message.id),
        ).where(Message.conversation_id == conv.id)
    )
    tin, tout, count = totals.one()
    context_estimate = await compression.estimate_context_tokens(session, conv)
    last_kind = await session.scalar(
        select(Compression.kind)
        .where(Compression.conversation_id == conv.id)
        .order_by(Compression.id.desc())
        .limit(1)
    )
    return {
        "conversation": conv_dict(conv),
        "summary": conv.summary,
        "summary_until_id": conv.summary_until_id,
        "messages": [msg_dict(m) for m in rows],
        "totals": {"tokens_in": tin, "tokens_out": tout, "message_count": count},
        "has_more": has_more,
        "context_estimate": context_estimate,
        "last_compression_kind": last_kind,
    }


@app.post("/api/conversations/{cid}/compress")
async def compress_endpoint(
    cid: str,
    body: CompressRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await owned_conversation(session, user, cid)
    job_id, queued = await jobs.enqueue(
        str(conv.id), str(user.id), "manual", body.keep_tokens
    )
    return JSONResponse(
        {"ok": True, "job_id": job_id, "queued": queued}, status_code=202
    )


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, user: User = Depends(current_user)):
    data = await jobs.job_state(job_id)
    if not data:
        raise HTTPException(404, "任务不存在")
    payload = json.loads(data.get("payload") or "{}")
    if payload.get("user_id") != str(user.id):
        raise HTTPException(404, "任务不存在")
    result_raw = data.get("result")
    return {
        "job_id": job_id,
        "state": data.get("state"),
        "message": data.get("message"),
        "result": json.loads(result_raw) if result_raw else None,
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

    if conv is not None and conv.auto_compress:
        est = await compression.estimate_context_tokens(
            session, conv, extra_chars=len(content)
        )
        if est >= compression.trigger_tokens(conv):
            logger.info(
                "auto_compress_triggered conv=%s est=%d trigger=%d",
                conv.id,
                est,
                compression.trigger_tokens(conv),
            )
            await run_compression_job(session, conv, str(user.id), "auto")

    created = False
    if conv is None:
        conv = Conversation(user_id=user.id, title=make_title(content), model=model)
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

    conv_payload = conv_dict(conv)
    user_msg_id = user_msg.id
    conv_id = conv.id
    user_id = str(user.id)

    async def build_history() -> list[dict]:
        async with SessionLocal() as s:
            c = await s.get(Conversation, conv_id)
            stmt = select(Message).where(Message.conversation_id == conv_id)
            if c is not None and c.summary_until_id:
                stmt = stmt.where(Message.id > c.summary_until_id)
            rows = (await s.scalars(stmt.order_by(Message.id))).all()
            hist: list[dict] = []
            if c is not None and c.summary:
                hist.append(
                    {
                        "role": "system",
                        "content": "以下为此前对话的压缩摘要，请作为背景继续对话：\n\n"
                        + c.summary,
                    }
                )
            hist += [
                {"role": m.role, "content": m.content}
                for m in rows
                if m.role in ("user", "assistant")
            ]
            return hist

    history = await build_history()
    sent_chars = [sum(len(h["content"]) for h in history)]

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
                if tokens_in or tokens_out:
                    conv_row.context_tokens = (tokens_in or 0) + (tokens_out or 0)
                    conv_row.last_context_chars = sent_chars[0] + len(text_content)
            await s.commit()
            await s.refresh(m)
            return m.id

    async def event_stream():
        started = time.monotonic()
        first_token_ms: int | None = None
        chunks_count = 0
        status = "done"
        logger.info(
            "chat.start conv=%s model=%s user=%s est_tokens=%d",
            conv_id,
            model,
            user_id,
            int(sent_chars[0] / 1.4),
        )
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
        current_history = history
        try:
            attempts = 0
            while True:
                try:
                    stream = await llm.stream_chat(model, current_history)
                    break
                except Exception as e:
                    if llm.is_context_overflow(e) and attempts == 0:
                        attempts += 1
                        logger.warning(
                            "context_overflow conv=%s, forcing compression", conv_id
                        )
                        fresh = await session.get(Conversation, conv_id)
                        if fresh is not None:
                            await run_compression_job(
                                session, fresh, user_id, "auto"
                            )
                        current_history = await build_history()
                        sent_chars[0] = sum(
                            len(h["content"]) for h in current_history
                        )
                        continue
                    raise
            async with stream:
                async for chunk in stream:
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        rc = getattr(delta, "reasoning_content", None)
                        if rc:
                            if t_reasoning is None:
                                t_reasoning = time.monotonic()
                                if first_token_ms is None:
                                    first_token_ms = int(
                                        (t_reasoning - started) * 1000
                                    )
                            reasoning_parts.append(rc)
                            chunks_count += 1
                            yield sse({"type": "reasoning", "text": rc})
                        piece = getattr(delta, "content", None)
                        if piece:
                            if t_content is None:
                                t_content = time.monotonic()
                                if first_token_ms is None:
                                    first_token_ms = int(
                                        (t_content - started) * 1000
                                    )
                            content_parts.append(piece)
                            chunks_count += 1
                            yield sse({"type": "delta", "text": piece})
                    usage = getattr(chunk, "usage", None)
                    if usage:
                        tokens_in = usage.prompt_tokens
                        tokens_out = usage.completion_tokens
        except asyncio.CancelledError:
            status = "cancelled"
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
            status = "error"
            message = (
                e.detail if isinstance(e, HTTPException) else llm.describe_error(e)
            )
            logger.warning("chat.error conv=%s: %s", conv_id, message)
            await _persist_quietly(
                persist_assistant,
                content_parts,
                reasoning_parts,
                t_reasoning,
                t_content,
                tokens_in,
                tokens_out,
            )
            yield sse({"type": "error", "message": message})
            return
        finally:
            logger.info(
                "chat.done conv=%s status=%s duration_ms=%d first_token_ms=%s "
                "chunks=%d in=%s out=%s",
                conv_id,
                status,
                int((time.monotonic() - started) * 1000),
                first_token_ms,
                chunks_count,
                tokens_in,
                tokens_out,
            )
            metrics.CHAT_TOTAL.labels(status=status).inc()
            metrics.CHAT_DURATION.observe(time.monotonic() - started)
            if first_token_ms is not None:
                metrics.CHAT_FIRST_TOKEN.observe(first_token_ms / 1000)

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
        logger.exception("failed to persist partial assistant message")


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
