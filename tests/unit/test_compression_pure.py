"""Unit tests for compression pure helpers (no LLM, no Redis)."""

from __future__ import annotations

from helpers import (
    conv_namespace,
    create_conversation,
    create_user,
    message_namespace,
    seed_messages,
)

from app.core.config import settings
from app.services import compression


def pair(msg, visible: str | None = None) -> tuple:
    """``(Message, visible_text)`` — the item shape the compression helpers take."""
    return (msg, msg.content if visible is None else visible)


class TestCharsPerToken:
    def test_default_when_no_samples(self):
        conv = conv_namespace(context_tokens=0, last_context_chars=0)
        assert compression.chars_per_token(conv) == compression.DEFAULT_CHARS_PER_TOKEN

    def test_default_when_only_one_sample(self):
        assert (
            compression.chars_per_token(
                conv_namespace(context_tokens=1000, last_context_chars=0)
            )
            == compression.DEFAULT_CHARS_PER_TOKEN
        )
        assert (
            compression.chars_per_token(
                conv_namespace(context_tokens=0, last_context_chars=1000)
            )
            == compression.DEFAULT_CHARS_PER_TOKEN
        )

    def test_ratio_from_samples(self):
        conv = conv_namespace(context_tokens=1000, last_context_chars=2400)
        assert compression.chars_per_token(conv) == 2.4

    def test_ratio_has_floor(self):
        conv = conv_namespace(context_tokens=10000, last_context_chars=100)
        assert compression.chars_per_token(conv) == 0.5


class TestTriggerTokens:
    def test_uses_global_budget_by_default(self):
        conv = conv_namespace(context_limit=None)
        expected = int(settings.context_budget * settings.context_trigger_ratio)
        assert compression.trigger_tokens(conv) == expected

    def test_uses_conversation_limit_when_set(self):
        conv = conv_namespace(context_limit=10000)
        assert compression.trigger_tokens(conv) == int(
            10000 * settings.context_trigger_ratio
        )


class TestChunkItems:
    def test_empty(self):
        assert compression._chunk_items([], 100) == []

    def test_single_chunk_when_everything_fits(self):
        items = [
            pair(message_namespace(1, "a" * 10)),
            pair(message_namespace(2, "b" * 10)),
        ]
        chunks = compression._chunk_items(items, 100)
        assert len(chunks) == 1
        assert [m.id for m, _ in chunks[0]] == [1, 2]
        assert [text for _, text in chunks[0]] == ["a" * 10, "b" * 10]

    def test_exact_boundary_stays_in_one_chunk(self):
        items = [
            pair(message_namespace(1, "a" * 50)),
            pair(message_namespace(2, "b" * 50)),
        ]
        assert len(compression._chunk_items(items, 100)) == 1

    def test_splits_when_exceeding_cap(self):
        items = [pair(message_namespace(i, "x" * 40)) for i in range(1, 5)]
        chunks = compression._chunk_items(items, 100)
        assert [[m.id for m, _ in c] for c in chunks] == [[1, 2], [3, 4]]

    def test_oversized_single_item_is_kept(self):
        items = [pair(message_namespace(1, "x" * 500)), pair(message_namespace(2, "y"))]
        chunks = compression._chunk_items(items, 100)
        assert [[m.id for m, _ in c] for c in chunks] == [[1], [2]]

    def test_all_items_preserved_in_order(self):
        items = [pair(message_namespace(i, "z" * (i * 7))) for i in range(1, 8)]
        flat = [m.id for chunk in compression._chunk_items(items, 30) for m, _ in chunk]
        assert flat == [1, 2, 3, 4, 5, 6, 7]

    def test_partial_visible_text_counts_not_full_content(self):
        # a partially folded message only contributes its visible suffix
        msg = message_namespace(1, "y" * 500)
        assert len(compression._chunk_items([pair(msg, "y" * 60)], 100)) == 1
        assert len(compression._chunk_items([pair(msg, "y" * 60)] * 2, 100)) == 2


class TestTranscript:
    def test_roles_and_ids_rendered(self):
        text = compression._transcript(
            [
                pair(message_namespace(3, "你好", role="user")),
                pair(message_namespace(4, "你好呀", role="assistant")),
            ]
        )
        assert text == "[#3] 用户：你好\n\n[#4] 助手：你好呀"

    def test_unknown_role_rendered_as_assistant(self):
        text = compression._transcript(
            [pair(message_namespace(9, "sys", role="system"))]
        )
        assert text == "[#9] 助手：sys"

    def test_partial_view_is_annotated(self):
        msg = message_namespace(5, "前半部分保留内容", role="user")
        text = compression._transcript([pair(msg, "前半部分")])
        assert text == "[#5] 用户：前半部分（仅前段，后文保留）"

    def test_full_view_has_no_annotation(self):
        msg = message_namespace(6, "完整内容", role="assistant")
        assert "后文保留" not in compression._transcript([pair(msg)])

    def test_empty(self):
        assert compression._transcript([]) == ""


class TestEstimateContextTokens:
    async def test_counts_message_chars_with_default_ratio(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        msgs = await seed_messages(db, conv.id, 3, content="x" * 137)

        est = await compression.estimate_context_tokens(db, conv)
        total = sum(len(m.content) for m in msgs)
        assert est == int(total / compression.DEFAULT_CHARS_PER_TOKEN)

    async def test_extra_chars_included(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        msgs = await seed_messages(db, conv.id, 1, content="x" * 140)

        base = await compression.estimate_context_tokens(db, conv)
        with_extra = await compression.estimate_context_tokens(
            db, conv, extra_chars=140
        )
        # floor semantics of the single int() call at the end
        total = sum(len(m.content) for m in msgs)
        assert base == int(total / compression.DEFAULT_CHARS_PER_TOKEN)
        assert with_extra == int((total + 140) / compression.DEFAULT_CHARS_PER_TOKEN)

    async def test_summary_text_counted(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        conv.summary = "s" * 280
        await db.commit()

        est = await compression.estimate_context_tokens(db, conv)
        assert est == int(280 / compression.DEFAULT_CHARS_PER_TOKEN)

    async def test_only_messages_after_summary_until_counted(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        msgs = await seed_messages(db, conv.id, 4, content="y" * 140)
        conv.summary_until_id = msgs[1].id
        # a fully folded boundary contributes nothing (v1 / backfilled semantics)
        conv.summary_from_offset = len(msgs[1].content)
        await db.commit()

        est = await compression.estimate_context_tokens(db, conv)
        total = sum(len(m.content) for m in msgs[2:])
        assert est == int(total / compression.DEFAULT_CHARS_PER_TOKEN)

    async def test_partial_boundary_suffix_counted(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        msgs = await seed_messages(db, conv.id, 3, content="w" * 100)
        conv.summary = "s" * 70
        conv.summary_until_id = msgs[0].id
        conv.summary_from_offset = 40
        await db.commit()

        est = await compression.estimate_context_tokens(db, conv)
        suffix = len(msgs[0].content) - 40
        total = suffix + sum(len(m.content) for m in msgs[1:]) + 70
        assert est == int(total / compression.DEFAULT_CHARS_PER_TOKEN)

    async def test_measured_ratio_is_used(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        conv.context_tokens = 1000
        conv.last_context_chars = 2000
        await db.commit()
        msgs = await seed_messages(db, conv.id, 1, content="z" * 1000)

        est = await compression.estimate_context_tokens(db, conv)
        assert est == int(len(msgs[0].content) / 2.0)
