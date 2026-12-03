import logging
import time

from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.errors import ServiceError
from ..core.redis import redis
from ..models import Compression, Conversation, Message
from ..repositories import compressions as compressions_repo
from ..repositories import conversations as conversations_repo
from ..repositories import messages as messages_repo
from ..schemas.serializers import conv_dict
from . import event_bus, llm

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


async def estimate_context_tokens(
    session: AsyncSession, conv: Conversation, extra_chars: int = 0
) -> int:
    total = await messages_repo.sum_content_chars(
        session, conv.id, conv.summary_until_id
    )
    if conv.summary_until_id:
        boundary = await messages_repo.get_by_id(session, conv.summary_until_id)
        if boundary is not None:
            total += max(0, len(boundary.content) - conv.summary_from_offset)
    if conv.summary:
        total += len(conv.summary)
    return int((total + extra_chars) / chars_per_token(conv))


def trigger_tokens(conv: Conversation) -> int:
    budget = conv.context_limit or settings.context_budget
    return int(budget * settings.context_trigger_ratio)


async def _acquire_lock(conv_id) -> bool:
    ok = await redis.set(f"{LOCK_PREFIX}{conv_id}", "1", nx=True, ex=LOCK_TTL)
    return bool(ok)


async def _release_lock(conv_id) -> None:
    await redis.delete(f"{LOCK_PREFIX}{conv_id}")


def _chunk_items(
    items: list[tuple[Message, str]], max_chars: int
) -> list[list[tuple[Message, str]]]:
    chunks: list[list[tuple[Message, str]]] = []
    current: list[tuple[Message, str]] = []
    size = 0
    for m, text in items:
        length = len(text)
        if current and size + length > max_chars:
            chunks.append(current)
            current = []
            size = 0
        current.append((m, text))
        size += length
    if current:
        chunks.append(current)
    return chunks


def _transcript(items: list[tuple[Message, str]]) -> str:
    lines = []
    for m, text in items:
        role = "用户" if m.role == "user" else "助手"
        note = "" if len(text) == len(m.content) else "（仅前段，后文保留）"
        lines.append(f"[#{m.id}] {role}：{text}{note}")
    return "\n\n".join(lines)


async def _summarize(
    model: str, old_summary: str | None, items: list[tuple[Message, str]]
) -> tuple[str, int | None, int | None]:
    client = llm.client()
    system = SUMMARY_SYSTEM_PROMPT.format(max_tokens=settings.summary_max_tokens)
    parts: list[str] = []
    if old_summary:
        parts.append("【旧摘要】\n" + old_summary)
    parts.append("【新增对话】\n" + _transcript(items))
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
    if not await _acquire_lock(conv.id):
        raise ServiceError("该会话正在压缩，请稍候", 409)
    started = time.monotonic()
    try:
        await event_bus.publish(
            user_id,
            {"type": "compression.started", "conversation_id": conv_id, "kind": kind},
        )
        rows = await messages_repo.list_all(session, conv.id)
        effective: list[tuple[Message, str]] = []
        if conv.summary_until_id:
            boundary_row = await messages_repo.get_by_id(session, conv.summary_until_id)
            if boundary_row is not None and conv.summary_from_offset < len(
                boundary_row.content
            ):
                effective.append(
                    (
                        boundary_row,
                        boundary_row.content[conv.summary_from_offset :],
                    )
                )
        for m in rows:
            if not conv.summary_until_id or m.id > conv.summary_until_id:
                effective.append((m, m.content))
        cpt = chars_per_token(conv)
        total_chars = sum(len(text) for _, text in effective)
        if total_chars < keep * cpt * 1.1 and not conv.summary:
            if allow_skip:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info("compression skipped conv=%s reason=too_short", conv_id)
                return {"skipped": True}
            raise ServiceError("当前对话还很短，无需压缩")
        keep_chars = keep * cpt
        fold_end = 0
        partial = 0
        foldable = False
        acc = 0.0
        for i in range(len(effective) - 1, -1, -1):
            text = effective[i][1]
            if acc >= keep_chars:
                fold_end = i + 1
                partial = 0
                foldable = True
                break
            if acc + len(text) > keep_chars:
                need = int(keep_chars - acc)
                partial = len(text) - need
                fold_end = i
                foldable = partial > 0 or i > 0
                break
            acc += len(text)
        if not foldable:
            if allow_skip:
                await event_bus.publish(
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
            raise ServiceError("没有可压缩的新增历史")
        fold_items: list[tuple[Message, str]] = effective[:fold_end]
        if partial > 0:
            boundary_msg, visible = effective[fold_end]
            fold_items = fold_items + [(boundary_msg, visible[:partial])]
            base_offset = (
                conv.summary_from_offset
                if conv.summary_until_id == boundary_msg.id
                else 0
            )
            until_id = boundary_msg.id
            new_offset = base_offset + partial
        else:
            last_msg, _ = fold_items[-1]
            until_id = last_msg.id
            new_offset = len(last_msg.content)
        chunk_cap = int(settings.compress_chunk_tokens * cpt)
        chunks = _chunk_items(fold_items, chunk_cap)
        summary = conv.summary
        tin: int | None = None
        tout: int | None = None
        for idx, chunk in enumerate(chunks):
            await event_bus.publish(
                user_id,
                {
                    "type": "compression.progress",
                    "conversation_id": conv_id,
                    "chunk": idx + 1,
                    "total": len(chunks),
                },
            )
            summary, ci, co = await _summarize(settings.compress_model, summary, chunk)
            if ci is not None:
                tin = ci
            if co is not None:
                tout = co
        if not summary:
            raise ServiceError("摘要生成失败，请稍后重试", 502)

        await compressions_repo.add(
            session,
            Compression(
                conversation_id=conv.id,
                kind=kind,
                model=settings.compress_model,
                until_message_id=until_id,
                char_offset=new_offset,
                keep_tokens=keep,
                input_tokens=tin,
                output_tokens=tout,
                summary=summary,
            ),
        )
        conversations_repo.apply_compression(conv, summary, until_id, new_offset)
        await session.commit()
        await session.refresh(conv)
        est = int(len(summary) / cpt)
        await event_bus.publish(
            user_id,
            {
                "type": "compression.finished",
                "conversation_id": conv_id,
                "until_message_id": until_id,
                "summary_from_offset": new_offset,
                "summary_tokens": est,
                "kind": kind,
            },
        )
        await event_bus.publish(
            user_id,
            {"type": "conversation.updated", "conversation": conv_dict(conv)},
        )
        logger.info(
            "compressed conv=%s kind=%s until=%s offset=%d chunks=%d fold=%d keep=%d "
            "summary_tokens=%d in=%s out=%s duration_ms=%d",
            conv_id,
            kind,
            until_id,
            new_offset,
            len(chunks),
            len(fold_items),
            keep,
            est,
            tin,
            tout,
            int((time.monotonic() - started) * 1000),
        )
        return {
            "until_message_id": until_id,
            "summary_from_offset": new_offset,
            "summary_tokens": est,
            "fold_count": len(fold_items),
        }
    except ServiceError as e:
        await event_bus.publish(
            user_id,
            {
                "type": "compression.failed",
                "conversation_id": conv_id,
                "message": e.message,
            },
        )
        raise
    except Exception as e:
        logger.exception("compression failed conv=%s", conv_id)
        message = llm.describe_error(e)
        await event_bus.publish(
            user_id,
            {
                "type": "compression.failed",
                "conversation_id": conv_id,
                "message": message,
            },
        )
        raise ServiceError(message, 502) from e
    finally:
        await _release_lock(conv.id)
