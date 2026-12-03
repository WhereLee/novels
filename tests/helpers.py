"""Reusable data helpers (seeding) for DB-backed tests."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_MODEL = "mimo-test"
PASSWORD = "Passw0rd!123"


async def create_user(session: AsyncSession, username: str | None = None):
    """Insert a user row directly (no password hashing, for pure seeding)."""
    from app.models import User

    user = User(
        username=username or f"seed{uuid.uuid4().hex[:10]}",
        password_hash="!seeded-no-login",
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def create_conversation(
    session: AsyncSession,
    user_id: uuid.UUID | str,
    *,
    title: str = "测试会话",
    model: str = DEFAULT_MODEL,
    **fields: Any,
):
    from app.models import Conversation

    conv = Conversation(
        user_id=uuid.UUID(str(user_id)), title=title, model=model, **fields
    )
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return conv


async def add_message(
    session: AsyncSession,
    conversation_id: uuid.UUID | str,
    role: str,
    content: str,
    **fields: Any,
):
    from app.models import Message

    msg = Message(
        conversation_id=uuid.UUID(str(conversation_id)),
        role=role,
        content=content,
        **fields,
    )
    session.add(msg)
    await session.commit()
    await session.refresh(msg)
    return msg


async def seed_messages(
    session: AsyncSession,
    conversation_id: uuid.UUID | str,
    count: int,
    *,
    content: str = "内容",
    start_role: str = "user",
) -> list[Any]:
    """Insert ``count`` alternating messages, returning them in id order."""
    roles = (start_role, "assistant" if start_role == "user" else "user")
    created = []
    for i in range(count):
        created.append(
            await add_message(
                session,
                conversation_id,
                roles[i % 2],
                f"{content}{i:04d}",
            )
        )
    return created


async def fetch_one(session: AsyncSession, sql: str, **params: Any) -> Any:
    result = await session.execute(text(sql), params)
    return result.first()


async def count_rows(session: AsyncSession, table: str) -> int:
    return int(await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0)


def conv_namespace(**overrides: Any) -> SimpleNamespace:
    """Stand-in Conversation for pure-function tests (no DB needed)."""
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "title": "t",
        "model": DEFAULT_MODEL,
        "summary": None,
        "summary_until_id": None,
        "summary_from_offset": 0,
        "context_tokens": 0,
        "last_context_chars": 0,
        "auto_compress": True,
        "context_limit": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def message_namespace(msg_id: int, content: str, role: str = "user"):
    return SimpleNamespace(id=msg_id, content=content, role=role)
