import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...core.db import SessionLocal, get_session
from ...core.errors import ServiceError
from ...core.metrics import (
    CHAT_DURATION,
    CHAT_FIRST_TOKEN,
    CHAT_TOTAL,
)
from ...core.security import rate_limit
from ...models import Message
from ...repositories import conversations as conversations_repo
from ...repositories import messages as messages_repo
from ...schemas import ChatRequest
from ...schemas.serializers import conv_dict, make_title, msg_dict
from ...services import compression, event_bus, jobs, llm
from ..deps import current_user

router = APIRouter()
logger = logging.getLogger("novels.api")


def _json_sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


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


@router.post("/api/chat")
async def chat(
    req: ChatRequest,
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if not settings.api_key:
        raise ServiceError("尚未配置 MIMO_API_KEY，请在 .env 中填入后重启服务")
    content = req.content.strip()
    if not content:
        raise ServiceError("消息不能为空")
    await rate_limit(f"novels:rl:chat:{user.id}", 30, 60)

    conv = None
    if req.conversation_id:
        try:
            conv_id_in = uuid.UUID(req.conversation_id)
        except ValueError:
            raise ServiceError("会话不存在", 404) from None
        conv = await conversations_repo.get_owned(session, conv_id_in, user.id)
        if conv is None:
            raise ServiceError("会话不存在", 404)
    model = req.model or (conv.model if conv else settings.model_default)

    if conv is not None and conv.auto_compress:
        est = await compression.estimate_context_tokens(
            session, conv, extra_chars=len(content)
        )
        trigger = compression.trigger_tokens(conv)
        if est >= trigger:
            logger.info(
                "auto_compress_triggered conv=%s est=%d trigger=%d",
                conv.id,
                est,
                trigger,
            )
            await jobs.enqueue_and_wait(session, conv, str(user.id), "auto")
            await session.refresh(conv)

    created = False
    if conv is None:
        conv = await conversations_repo.create(
            session, user_id=user.id, title=make_title(content), model=model
        )
        await session.commit()
        created = True
    elif req.model and req.model != conv.model:
        conversations_repo.apply_patch(session, conv, model=req.model)
        await session.commit()
        await session.refresh(conv)
        await event_bus.publish(
            str(user.id),
            {"type": "conversation.updated", "conversation": conv_dict(conv)},
        )

    user_msg = Message(conversation_id=conv.id, role="user", content=content)
    await messages_repo.add(session, user_msg)
    await session.commit()
    if created:
        await event_bus.publish(
            str(user.id),
            {"type": "conversation.created", "conversation": conv_dict(conv)},
        )

    conv_payload = conv_dict(conv)
    generation_id = uuid.uuid4().hex
    user_msg_id = user_msg.id
    conv_id = conv.id
    user_id = str(user.id)

    async def build_history() -> list[dict]:
        async with SessionLocal() as s:
            c = await conversations_repo.get_by_id(s, conv_id)
            rows = await messages_repo.list_after(
                s, conv_id, c.summary_until_id if c else None
            )
            hist: list[dict] = []
            if c is not None and c.summary:
                hist.append(
                    {
                        "role": "system",
                        "content": "以下为此前对话的压缩摘要，请作为背景继续对话：\n\n"
                        + c.summary,
                    }
                )
            if c is not None and c.summary_until_id:
                boundary = await messages_repo.get_by_id(s, c.summary_until_id)
                if boundary is not None and c.summary_from_offset < len(
                    boundary.content
                ):
                    if boundary.role in ("user", "assistant"):
                        hist.append(
                            {
                                "role": boundary.role,
                                "content": boundary.content[
                                    c.summary_from_offset :
                                ],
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
    ) -> dict | None:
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
            await messages_repo.add(s, m)
            conv_row = await conversations_repo.get_by_id(s, conv_id)
            if conv_row is not None:
                if tokens_in or tokens_out:
                    conversations_repo.update_context(
                        conv_row,
                        (tokens_in or 0) + (tokens_out or 0),
                        sent_chars[0] + len(text_content),
                    )
                else:
                    conv_row.updated_at = func.now()
            await s.commit()
            if conv_row is not None:
                await s.refresh(conv_row)
            return {
                "id": m.id,
                "message": msg_dict(m),
                "conversation": conv_dict(conv_row) if conv_row is not None else None,
            }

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
        await event_bus.publish(
            user_id,
            {
                "type": "chat.started",
                "conversation_id": str(conv_id),
                "generation_id": generation_id,
            },
        )
        yield _json_sse(
            {
                "type": "meta",
                "conversation": conv_payload,
                "user_message_id": user_msg_id,
                "generation_id": generation_id,
            }
        )
        pending_delta: list[str] = []
        last_delta_flush = time.monotonic()

        async def flush_deltas(force: bool = False) -> None:
            nonlocal last_delta_flush
            if not pending_delta:
                return
            now = time.monotonic()
            if not force and now - last_delta_flush < 0.15:
                return
            text = "".join(pending_delta)
            pending_delta.clear()
            last_delta_flush = now
            await event_bus.publish(
                user_id,
                {
                    "type": "chat.delta",
                    "conversation_id": str(conv_id),
                    "generation_id": generation_id,
                    "text": text,
                },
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
                        fresh = await conversations_repo.get_by_id(session, conv_id)
                        if fresh is not None:
                            await jobs.enqueue_and_wait(session, fresh, user_id, "auto")
                        current_history = await build_history()
                        sent_chars[0] = sum(len(h["content"]) for h in current_history)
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
                                    first_token_ms = int((t_reasoning - started) * 1000)
                            reasoning_parts.append(rc)
                            chunks_count += 1
                            yield _json_sse({"type": "reasoning", "text": rc})
                        piece = getattr(delta, "content", None)
                        if piece:
                            if t_content is None:
                                t_content = time.monotonic()
                                if first_token_ms is None:
                                    first_token_ms = int((t_content - started) * 1000)
                            content_parts.append(piece)
                            chunks_count += 1
                            yield _json_sse({"type": "delta", "text": piece})
                            pending_delta.append(piece)
                            await flush_deltas()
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
            try:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "chat.cancelled",
                        "conversation_id": str(conv_id),
                        "generation_id": generation_id,
                        "reason": "cancelled",
                    },
                )
            finally:
                raise
        except Exception as e:
            status = "error"
            if isinstance(e, ServiceError):
                message = e.message
            else:
                message = llm.describe_error(e)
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
            await event_bus.publish(
                user_id,
                {
                    "type": "chat.cancelled",
                    "conversation_id": str(conv_id),
                    "generation_id": generation_id,
                    "reason": "error",
                },
            )
            yield _json_sse({"type": "error", "message": message})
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
            CHAT_TOTAL.labels(status=status).inc()
            CHAT_DURATION.observe(time.monotonic() - started)
            if first_token_ms is not None:
                CHAT_FIRST_TOKEN.observe(first_token_ms / 1000)

        text_out = "".join(content_parts)
        reasoning_out = "".join(reasoning_parts)
        if not text_out and not reasoning_out:
            await event_bus.publish(
                user_id,
                {
                    "type": "chat.cancelled",
                    "conversation_id": str(conv_id),
                    "generation_id": generation_id,
                    "reason": "empty",
                },
            )
            yield _json_sse({"type": "error", "message": "模型没有返回内容，再试一次"})
            return
        await flush_deltas(force=True)
        snapshot = await persist_assistant(
            text_out,
            reasoning_out,
            _reasoning_ms(t_reasoning, t_content),
            tokens_in,
            tokens_out,
        )
        if snapshot is None:
            yield _json_sse({"type": "error", "message": "消息保存失败"})
            return
        await event_bus.publish(
            user_id,
            {
                "type": "chat.completed",
                "conversation_id": str(conv_id),
                "generation_id": generation_id,
                "message": snapshot["message"],
            },
        )
        if snapshot["conversation"] is not None:
            await event_bus.publish(
                user_id,
                {
                    "type": "conversation.updated",
                    "conversation": snapshot["conversation"],
                },
            )
        mid = snapshot["id"]
        yield _json_sse(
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
