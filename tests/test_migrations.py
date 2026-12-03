"""Alembic roundtrip against the throw-away database (0003 -> 0002 -> 0001 -> head)."""

from __future__ import annotations

import pytest
from conftest import run_alembic
from sqlalchemy import text

from app.core.db import engine


async def _scalars(sql: str, **params) -> list:
    async with engine.connect() as conn:
        result = await conn.execute(text(sql), params)
        return [row[0] for row in result]


async def _tables() -> set[str]:
    return set(
        await _scalars(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
    )


async def _columns(table: str) -> set[str]:
    return set(
        await _scalars(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t",
            t=table,
        )
    )


async def _indexes() -> set[str]:
    return set(
        await _scalars("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
    )


async def _index_def(name: str) -> str:
    rows = await _scalars(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
        "AND indexname = :n",
        n=name,
    )
    assert rows, f"index {name} missing"
    return rows[0]


async def _version() -> str:
    rows = await _scalars("SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return rows[0]


async def _extensions() -> set[str]:
    return set(await _scalars("SELECT extname FROM pg_extension"))


@pytest.mark.migration
class TestMigrationRoundtrip:
    async def test_downgrade_then_upgrade_restores_schema(self):
        await engine.dispose()
        try:
            # 0003 -> 0002: only the partial-fold columns disappear
            down3 = run_alembic("downgrade", "0002")
            assert down3.returncode == 0, down3.stderr

            assert await _version() == "0002"
            assert {
                "users",
                "conversations",
                "messages",
                "compressions",
            } <= await _tables()
            conv_columns = await _columns("conversations")
            assert "summary_until_id" in conv_columns
            assert "summary_from_offset" not in conv_columns
            assert "char_offset" not in await _columns("compressions")

            # 0002 -> 0001: the whole compression feature disappears
            down2 = run_alembic("downgrade", "0001")
            assert down2.returncode == 0, down2.stderr

            assert await _version() == "0001"
            tables = await _tables()
            assert {"users", "conversations", "messages"} <= tables
            assert "compressions" not in tables

            conv_columns = await _columns("conversations")
            assert {"id", "user_id", "title", "model"} <= conv_columns
            assert (
                not {
                    "summary",
                    "summary_until_id",
                    "summary_from_offset",
                    "context_tokens",
                }
                & conv_columns
            )

            indexes = await _indexes()
            assert "ix_messages_conversation" in indexes
            assert "uq_users_username_lower" in indexes
            assert "vector" in await _extensions()
        finally:
            up = run_alembic("upgrade", "head")
            assert up.returncode == 0, up.stderr

        assert await _version() == "0003"

        tables = await _tables()
        assert {"users", "conversations", "messages", "compressions"} <= tables

        conv_columns = await _columns("conversations")
        assert {
            "summary",
            "summary_until_id",
            "summary_from_offset",
            "context_tokens",
            "last_context_chars",
            "auto_compress",
            "context_limit",
        } <= conv_columns

        assert {
            "conversation_id",
            "kind",
            "model",
            "until_message_id",
            "char_offset",
            "keep_tokens",
            "input_tokens",
            "output_tokens",
            "summary",
        } <= await _columns("compressions")

        indexes = await _indexes()
        assert {
            "uq_users_username_lower",
            "ix_conversations_user_updated",
            "ix_messages_conversation",
            "ix_compressions_conversation",
        } <= indexes

        assert "vector" in await _extensions()
        assert (
            "lower(username)" in (await _index_def("uq_users_username_lower")).lower()
        )
        assert "unique" in (await _index_def("uq_users_username_lower")).lower()

    async def test_identity_columns_regenerated(self):
        await engine.dispose()
        identities = await _scalars(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND is_identity='YES'"
        )
        assert {"id"} <= set(identities)
        assert await _version() == "0003"
