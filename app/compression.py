import logging
import time

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import events, llm
from .config import settings
from .models import Compression, Conversation, Message
from .redis_client import redis
from .serializers import conv_dict

logger = logging.getLogger("novels.compression")

DEFAULT_CHARS_PER_TOKEN = 1.4
LOCK_PREFIX = "novels:compress:"
LOCK_TTL = 1800

SUMMARY_SYSTEM_PROMPT = (
    "你是对话压缩器。将给定的对话历史压缩成结构化摘要，供后续对话作为背景使用。"
    "要求：\n"
    "1. 保留专有名词、数字、引用的原文准确性，不要编造或推测。\n"
    "2. 使用 Markdown 条目组织：主题与目标；已确认的事实与结论；用户的偏好与明确指令；"
    "进行中的任务与未解决问题；关键实体（仅在出现时记录）；下一步待办。\n"
    "3. 总长度不超过约 {max_tokens} tokens，信息密度优先，不要客套话。\n"
    "4. 如果提供了旧摘要，把新内容合并进旧摘要，保持结构一致并去重。\n"
    "5. 直接输出最终摘要，不要输出分析或推导过程。"
)


def chars_per_token(conv: Conversation) -> float:
    if conv.context_tokens and conv.last_context_chars:
        return max(0.5, conv.last_context_chars / conv.context_tokens)
    return DEFAULT_CHARS_PER_TOKEN


async def context_chars(session: AsyncSession, conv: Conversation) -> int:
    stmt = select(
        func.coalesce(func.sum(func.length(Message.content)), 0)
    ).where(Message.conversation_id == conv.id)
    if conv.summary_until_id:
        stmt = stmt.where(Message.id > conv.summary_until_id)
    total = int(await session.scalar(stmt) or 0)
    if conv.summary:
        total += len(conv.summary)
    return total


async def estimate_context_tokens(
    session: AsyncSession, conv: Conversation, extra_chars: int = 0
) -> int:
    chars = await context_chars(session, conv) + extra_chars
    return int(chars / chars_per_token(conv))


def trigger_tokens(conv: Conversation) -> int:
    budget = conv.context_limit or settings.context_budget
    return int(budget * settings.context_trigger_ratio)


async def acquire_lock(conv_id) -> bool:
    ok = await redis.set(f"{LOCK_PREFIX}{conv_id}", "1", nx=True, ex=LOCK_TTL)
    return bool(ok)


async def release_lock(conv_id) -> None:
    await redis.delete(f"{LOCK_PREFIX}{conv_id}")


def chunk_items(items: list[Message], max_chars: int) -> list[list[Message]]:
    chunks: list[list[Message]] = []
    current: list[Message] = []
    size = 0
    for m in items:
        length = len(m.content)
        if current and size + length > max_chars:
            chunks.append(current)
            current = []
            size = 0
        current.append(m)
        size += length
    if current:
        chunks.append(current)
    return chunks


def transcript(items: list[Message]) -> str:
    lines = []
    for m in items:
        role = "用户" if m.role == "user" else "助手"
        lines.append(f"[#{m.id}] {role}：{m.content}")
    return "\n\n".join(lines)


async def summarize(
    model: str, old_summary: str | None, items: list[Message]
) -> tuple[str, int | None, int | None]:
    client = llm.client()
    system = SUMMARY_SYSTEM_PROMPT.format(max_tokens=settings.summary_max_tokens)
    parts: list[str] = []
    if old_summary:
        parts.append("【旧摘要】\n" + old_summary)
    parts.append("【新增对话】\n" + transcript(items))
    resp = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": "\n\n".join(parts)},
        ],
        temperature=0.3,
        max_tokens=settings.summary_max_tokens,
    )
    content = (resp.choices[0].message.content or "").strip()
    usage = getattr(resp, "usage", None)
    tin = usage.prompt_tokens if usage else None
    tout = usage.completion_tokens if usage else None
    return content, tin, tout


async def compress_conversation(
    session: AsyncSession,
    conv: Conversation,
    user_id: str,
    kind: str,
    keep_tokens: int | None = None,
    allow_skip: bool = False,
) -> dict:
    keep = keep_tokens or settings.keep_recent_tokens
    conv_id = str(conv.id)
    if not await acquire_lock(conv.id):
        raise HTTPException(409, "该会话正在压缩，请稍候")
    started = time.monotonic()
    try:
        await events.publish(
            user_id,
            {"type": "compression.started", "conversation_id": conv_id, "kind": kind},
        )
        rows = (
            await session.scalars(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.id)
            )
        ).all()
        window = [
            m
            for m in rows
            if not conv.summary_until_id or m.id > conv.summary_until_id
        ]
        cpt = chars_per_token(conv)
        total_chars = sum(len(m.content) for m in window)
        if total_chars < keep * cpt * 1.1 and not conv.summary:
            if allow_skip:
                await events.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info(
                    "compression skipped conv=%s reason=too_short", conv_id
                )
                return {"skipped": True}
            raise HTTPException(400, "当前对话还很短，无需压缩")
        keep_chars = keep * cpt
        cut_idx = len(window)
        acc = 0
        for i in range(len(window) - 1, -1, -1):
            acc += len(window[i].content)
            if acc >= keep_chars:
                cut_idx = i
                break
        fold = window[:cut_idx]
        if not fold:
            if allow_skip:
                await events.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info(
                    "compression skipped conv=%s reason=no_foldable_history",
                    conv_id,
                )
                return {"skipped": True}
            raise HTTPException(400, "没有可压缩的新增历史")
        until_id = fold[-1].id
        chunk_cap = int(settings.compress_chunk_tokens * cpt)
        chunks = chunk_items(fold, chunk_cap)
        summary = conv.summary
        tin: int | None = None
        tout: int | None = None
        for idx, chunk in enumerate(chunks):
            await events.publish(
                user_id,
                {
                    "type": "compression.progress",
                    "conversation_id": conv_id,
                    "chunk": idx + 1,
                    "total": len(chunks),
                },
            )
            summary, ci, co = await summarize(settings.compress_model, summary, chunk)
            if ci is not None:
                tin = ci
            if co is not None:
                tout = co
        if not summary:
            raise HTTPException(502, "摘要生成失败，请稍后重试")

        session.add(
            Compression(
                conversation_id=conv.id,
                kind=kind,
                model=settings.compress_model,
                until_message_id=until_id,
                keep_tokens=keep,
                input_tokens=tin,
                output_tokens=tout,
                summary=summary,
            )
        )
        conv.summary = summary
        conv.summary_until_id = until_id
        conv.context_tokens = 0
        conv.last_context_chars = 0
        conv.updated_at = func.now()
        await session.commit()
        await session.refresh(conv)
        est = int(len(summary) / cpt)
        await events.publish(
            user_id,
            {
                "type": "compression.finished",
                "conversation_id": conv_id,
                "until_message_id": until_id,
                "summary_tokens": est,
                "kind": kind,
            },
        )
        await events.publish(
            user_id,
            {"type": "conversation.updated", "conversation": conv_dict(conv)},
        )
        logger.info(
            "compressed conv=%s kind=%s until=%s chunks=%d fold=%d keep=%d "
            "summary_tokens=%d in=%s out=%s duration_ms=%d",
            conv_id,
            kind,
            until_id,
            len(chunks),
            len(fold),
            keep,
            est,
            tin,
            tout,
            int((time.monotonic() - started) * 1000),
        )
        return {
            "until_message_id": until_id,
            "summary_tokens": est,
            "fold_count": len(fold),
        }
    except HTTPException as e:
        await events.publish(
            user_id,
            {
                "type": "compression.failed",
                "conversation_id": conv_id,
                "message": e.detail,
            },
        )
        raise
    except Exception as e:
        logger.exception("compression failed conv=%s", conv_id)
        message = llm.describe_error(e)
        await events.publish(
            user_id,
            {
                "type": "compression.failed",
                "conversation_id": conv_id,
                "message": message,
            },
        )
        raise HTTPException(502, message)
    finally:
        await release_lock(conv.id)
