import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Compression


async def add(session: AsyncSession, compression: Compression) -> None:
    session.add(compression)


async def last_kind(
    session: AsyncSession, conversation_id: uuid.UUID
) -> str | None:
    return await session.scalar(
        select(Compression.kind)
        .where(Compression.conversation_id == conversation_id)
        .order_by(Compression.id.desc())
        .limit(1)
    )
