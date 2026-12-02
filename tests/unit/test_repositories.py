"""Repository-level tests: pagination boundaries and ownership isolation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from helpers import add_message, create_conversation, create_user, seed_messages
from sqlalchemy import text

from app.models import Compression, Conversation, Message
from app.repositories import compressions as compressions_repo
from app.repositories import conversations as conversations_repo
from app.repositories import messages as messages_repo
from app.repositories import users as users_repo

BASE = datetime(2026, 1, 1, tzinfo=UTC)


async def _conv(db):
    user = await create_user(db)
    conv = await create_conversation(db, user.id)
    return user, conv


class TestMessagePagination:
    async def test_empty_conversation(self, db):
        _, conv = await _conv(db)
        rows, has_more = await messages_repo.page(db, conv.id, 10, None)
        assert rows == []
        assert has_more is False

    async def test_exactly_limit_messages(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 3)
        rows, has_more = await messages_repo.page(db, conv.id, 3, None)
        assert [m.id for m in rows] == [m.id for m in seeded]
        assert has_more is False

    async def test_returns_newest_slice_in_ascending_order(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 5)
        rows, has_more = await messages_repo.page(db, conv.id, 3, None)
        assert [m.id for m in rows] == [m.id for m in seeded[2:]]
        assert has_more is True
        assert [m.id for m in rows] == sorted(m.id for m in rows)

    async def test_cross_page_with_before_id(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 5)

        first_rows, first_more = await messages_repo.page(db, conv.id, 2, seeded[2].id)
        assert [m.id for m in first_rows] == [seeded[0].id, seeded[1].id]
        assert first_more is False

    async def test_before_id_splits_without_overlap_or_gap(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 6)

        page2, more2 = await messages_repo.page(db, conv.id, 2, None)
        page1, more1 = await messages_repo.page(db, conv.id, 2, page2[0].id)
        page0, more0 = await messages_repo.page(db, conv.id, 2, page1[0].id)

        assert [m.id for m in page2] == [seeded[4].id, seeded[5].id]
        assert [m.id for m in page1] == [seeded[2].id, seeded[3].id]
        assert [m.id for m in page0] == [seeded[0].id, seeded[1].id]
        assert (more2, more1, more0) == (True, True, False)

    async def test_illegal_before_ids_yield_empty(self, db):
        _, conv = await _conv(db)
        await seed_messages(db, conv.id, 2)
        for before in (0, -5):
            rows, has_more = await messages_repo.page(db, conv.id, 10, before)
            assert rows == []
            assert has_more is False

    async def test_before_id_from_other_conversation_leaks_nothing(self, db):
        user = await create_user(db)
        conv_a = await create_conversation(db, user.id)
        conv_b = await create_conversation(db, user.id)
        seeded_a = await seed_messages(db, conv_a.id, 2)
        await seed_messages(db, conv_b.id, 2)

        rows, has_more = await messages_repo.page(db, conv_b.id, 10, seeded_a[-1].id)
        assert rows == []
        assert has_more is False

    async def test_list_after(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 4)

        all_rows = await messages_repo.list_after(db, conv.id, None)
        assert [m.id for m in all_rows] == [m.id for m in seeded]

        after = await messages_repo.list_after(db, conv.id, seeded[1].id)
        assert [m.id for m in after] == [seeded[2].id, seeded[3].id]

        none_left = await messages_repo.list_after(db, conv.id, seeded[-1].id)
        assert none_left == []

        zero = await messages_repo.list_after(db, conv.id, 0)
        assert len(zero) == 4


class TestMessageAggregates:
    async def test_totals_empty(self, db):
        _, conv = await _conv(db)
        assert await messages_repo.totals(db, conv.id) == (0, 0, 0)

    async def test_totals_sums_and_ignores_nulls(self, db):
        _, conv = await _conv(db)
        await add_message(db, conv.id, "user", "a", tokens_in=None, tokens_out=None)
        await add_message(db, conv.id, "assistant", "b", tokens_in=10, tokens_out=20)
        await add_message(db, conv.id, "user", "c", tokens_in=5, tokens_out=None)
        assert await messages_repo.totals(db, conv.id) == (15, 20, 3)

    async def test_sum_content_chars(self, db):
        _, conv = await _conv(db)
        seeded = await seed_messages(db, conv.id, 3, content="ab")
        sizes = [len(m.content) for m in seeded]

        assert await messages_repo.sum_content_chars(db, conv.id) == sum(sizes)
        assert await messages_repo.sum_content_chars(db, conv.id, seeded[0].id) == sum(
            sizes[1:]
        )
        assert await messages_repo.sum_content_chars(db, conv.id, 0) == sum(sizes)

    async def test_sum_content_chars_empty(self, db):
        _, conv = await _conv(db)
        assert await messages_repo.sum_content_chars(db, conv.id) == 0


class TestConversationOwnership:
    async def test_get_owned_scopes_by_user(self, db):
        owner = await create_user(db)
        stranger = await create_user(db)
        conv = await create_conversation(db, owner.id)

        assert await conversations_repo.get_owned(db, conv.id, owner.id) is not None
        assert await conversations_repo.get_owned(db, conv.id, stranger.id) is None

    async def test_get_owned_unknown_id(self, db):
        user = await create_user(db)
        assert await conversations_repo.get_owned(db, uuid.uuid4(), user.id) is None

    async def test_list_for_user_isolated_and_ordered(self, db):
        user = await create_user(db)
        other = await create_user(db)
        old = await create_conversation(db, user.id, title="old", updated_at=BASE)
        new = await create_conversation(
            db, user.id, title="new", updated_at=BASE + timedelta(hours=1)
        )
        await create_conversation(db, other.id, title="theirs")

        rows = await conversations_repo.list_for_user(db, user.id)
        assert [c.title for c in rows] == ["new", "old"]
        assert [c.id for c in rows] == [new.id, old.id]

        other_rows = await conversations_repo.list_for_user(db, other.id)
        assert [c.title for c in other_rows] == ["theirs"]

    async def test_create_and_get_by_id(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id, title="hello", model="m1")
        fetched = await conversations_repo.get_by_id(db, conv.id)
        assert fetched is not None
        assert fetched.title == "hello"
        assert fetched.auto_compress is True
        assert fetched.context_tokens == 0

    async def test_apply_patch_updates_only_given_fields(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id, title="t0", model="m0")

        conversations_repo.apply_patch(db, conv, title="t1", auto_compress=False)
        await db.commit()
        await db.refresh(conv)

        assert conv.title == "t1"
        assert conv.model == "m0"
        assert conv.auto_compress is False
        assert conv.context_limit is None

        conversations_repo.apply_patch(db, conv, context_limit=5000)
        await db.commit()
        await db.refresh(conv)
        assert conv.context_limit == 5000
        assert conv.title == "t1"

    async def test_apply_compression_resets_context(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        conv.context_tokens = 900
        conv.last_context_chars = 1200
        await db.commit()

        seeded = await seed_messages(db, conv.id, 2)
        conversations_repo.apply_compression(conv, "摘要", seeded[-1].id)
        await db.commit()
        await db.refresh(conv)

        assert conv.summary == "摘要"
        assert conv.summary_until_id == seeded[-1].id
        assert conv.context_tokens == 0
        assert conv.last_context_chars == 0

    async def test_update_context(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        conversations_repo.update_context(conv, 123, 456)
        await db.commit()
        await db.refresh(conv)
        assert conv.context_tokens == 123
        assert conv.last_context_chars == 456

    async def test_remove_deletes_conversation_and_messages(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        await seed_messages(db, conv.id, 2)

        await conversations_repo.remove(db, conv)
        await db.commit()

        assert await db.get(Conversation, conv.id) is None
        remaining = await db.scalar(
            text("SELECT count(*) FROM messages WHERE conversation_id = :cid"),
            {"cid": conv.id},
        )
        assert remaining == 0


class TestCompressionsRepo:
    async def test_last_kind_none_when_empty(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        assert await compressions_repo.last_kind(db, conv.id) is None

    async def test_last_kind_returns_newest(self, db):
        user = await create_user(db)
        conv = await create_conversation(db, user.id)
        seeded = await seed_messages(db, conv.id, 1)

        for kind in ("manual", "auto", "manual"):
            session_obj = Compression(
                conversation_id=conv.id,
                kind=kind,
                model="m",
                until_message_id=seeded[0].id,
                summary="s",
            )
            await compressions_repo.add(db, session_obj)
        await db.commit()

        assert await compressions_repo.last_kind(db, conv.id) == "manual"
        stored = await db.scalar(
            text("SELECT count(*) FROM compressions WHERE conversation_id = :cid"),
            {"cid": conv.id},
        )
        assert stored == 3


class TestUsersRepo:
    async def test_get_by_username_is_case_insensitive(self, db):
        user = await create_user(db, username="MixedCase")
        assert (await users_repo.get_by_username(db, "mixedcase")).id == user.id
        assert (await users_repo.get_by_username(db, "MIXEDCASE")).id == user.id

    async def test_get_by_username_missing(self, db):
        assert await users_repo.get_by_username(db, "nobody") is None

    async def test_get_by_id(self, db):
        user = await create_user(db)
        assert (await users_repo.get_by_id(db, user.id)).username == user.username
        assert await users_repo.get_by_id(db, uuid.uuid4()) is None

    async def test_message_model_roundtrip(self, db):
        _, conv = await _conv(db)
        msg = Message(
            conversation_id=conv.id,
            role="user",
            content="你好",
            reasoning="why",
            reasoning_ms=5,
            tokens_in=1,
            tokens_out=2,
        )
        await messages_repo.add(db, msg)
        await db.commit()
        fetched = await db.get(Message, msg.id)
        assert fetched is not None
        assert fetched.created_at is not None
        assert fetched.reasoning_ms == 5
