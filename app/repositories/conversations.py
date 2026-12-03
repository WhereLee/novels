import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Conversation


async def list_for_user(
    session: AsyncSession, user_id: uuid.UUID
) -> list[Conversation]:
    rows = await session.scalars(
        select(Conversation)
        .where(Conversation.user_id == user_id)
        .order_by(Conversation.updated_at.desc())
    )
    return list(rows)


async def get_by_id(session: AsyncSession, conv_id: uuid.UUID) -> Conversation | None:
    return await session.get(Conversation, conv_id)


async def get_owned(
    session: AsyncSession, conv_id: uuid.UUID, user_id: uuid.UUID
) -> Conversation | None:
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != user_id:
        return None
    return conv


async def create(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    title: str,
    model: str,
) -> Conversation:
    conv = Conversation(user_id=user_id, title=title, model=model)
    session.add(conv)
    await session.flush()
    return conv


def apply_patch(
    session: AsyncSession,
    conv: Conversation,
    *,
    title: str | None = None,
    model: str | None = None,
    auto_compress: bool | None = None,
    context_limit: int | None = None,
) -> None:
    if title is not None:
        conv.title = title
    if model is not None:
        conv.model = model
    if auto_compress is not None:
        conv.auto_compress = auto_compress
    if context_limit is not None:
        conv.context_limit = context_limit
    conv.updated_at = func.now()


async def remove(session: AsyncSession, conv: Conversation) -> None:
    await session.execute(delete(Conversation).where(Conversation.id == conv.id))


def apply_compression(
    conv: Conversation,
    summary: str,
    until_message_id: int,
    from_offset: int = 0,
) -> None:
    conv.summary = summary
    conv.summary_until_id = until_message_id
    conv.summary_from_offset = from_offset
    conv.context_tokens = 0
    conv.last_context_chars = 0
    conv.updated_at = func.now()


def update_context(
    conv: Conversation, context_tokens: int, last_context_chars: int
) -> None:
    conv.context_tokens = context_tokens
    conv.last_context_chars = last_context_chars
    conv.updated_at = func.now()
