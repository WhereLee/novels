import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Message


async def get_by_id(session: AsyncSession, message_id: int) -> Message | None:
    return await session.get(Message, message_id)


async def list_all(session: AsyncSession, conversation_id: uuid.UUID) -> list[Message]:
    rows = await session.scalars(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.id)
    )
    return list(rows)


async def list_after(
    session: AsyncSession, conversation_id: uuid.UUID, after_id: int | None
) -> list[Message]:
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if after_id:
        stmt = stmt.where(Message.id > after_id)
    rows = await session.scalars(stmt.order_by(Message.id))
    return list(rows)


async def page(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    limit: int,
    before_id: int | None,
) -> tuple[list[Message], bool]:
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if before_id is not None:
        stmt = stmt.where(Message.id < before_id)
    rows = list(
        await session.scalars(stmt.order_by(Message.id.desc()).limit(limit + 1))
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return rows, has_more


async def totals(
    session: AsyncSession, conversation_id: uuid.UUID
) -> tuple[int, int, int]:
    result = await session.execute(
        select(
            func.coalesce(func.sum(Message.tokens_in), 0),
            func.coalesce(func.sum(Message.tokens_out), 0),
            func.count(Message.id),
        ).where(Message.conversation_id == conversation_id)
    )
    tin, tout, count = result.one()
    return int(tin or 0), int(tout or 0), int(count or 0)


async def sum_content_chars(
    session: AsyncSession,
    conversation_id: uuid.UUID,
    after_id: int | None = None,
) -> int:
    stmt = select(func.coalesce(func.sum(func.length(Message.content)), 0)).where(
        Message.conversation_id == conversation_id
    )
    if after_id:
        stmt = stmt.where(Message.id > after_id)
    value = await session.scalar(stmt)
    return int(value) if value is not None else 0


async def add(session: AsyncSession, message: Message) -> Message:
    session.add(message)
    await session.flush()
    return message
