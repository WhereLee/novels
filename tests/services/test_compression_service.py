"""Service-level tests for compression.compress_conversation.

The LLM is never called: ``compression._summarize`` and
``event_bus.publish`` are monkeypatched.

P3 semantics: folding covers whole messages and may split the boundary
message at ``summary_from_offset`` so that only its un-summarized *suffix*
stays live.  The seed size below is chosen so the expected boundary is
derived from the keep window instead of being copied from a run:

    keep = 1000 tokens * 1.4 chars/token = 1400 chars stay live
    2 whole messages (1008 chars) fit; the next one (504) only partly does
    -> 392 chars of it stay live, its first 112 chars are folded
    -> until_message_id = msgs[7].id, summary_from_offset = 112, fold = 8
"""

from __future__ import annotations

import dataclasses
import logging
from types import SimpleNamespace

import pytest
from helpers import create_conversation, create_user, seed_messages
from sqlalchemy import select

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.redis import redis as redis_client
from app.models import Compression
from app.services import compression, event_bus

COUNT = 10
SIZE = 500
MSG_LEN = SIZE + 4  # seed_messages appends a four-digit index
KEEP = 1000
CPT = compression.DEFAULT_CHARS_PER_TOKEN
KEEP_CHARS = KEEP * CPT
FULL_TAIL = int(KEEP_CHARS // MSG_LEN)
KEPT_OF_BOUNDARY = int(KEEP_CHARS - FULL_TAIL * MSG_LEN)
FOLDED_PREFIX = MSG_LEN - KEPT_OF_BOUNDARY
BOUNDARY = COUNT - 1 - FULL_TAIL  # index of the message straddling the window
FOLD_COUNT = BOUNDARY + 1  # fully folded messages + the folded prefix


@pytest.fixture
def published(monkeypatch):
    events: list[tuple[str, dict]] = []

    async def fake_publish(user_id: str, event: dict) -> None:
        events.append((user_id, event))

    monkeypatch.setattr(event_bus, "publish", fake_publish)
    return events


@pytest.fixture
def summarize(monkeypatch):
    state = {"result": ("摘要内容", 111, 222), "error": None}
    calls: list[dict] = []

    async def fake_summarize(model, old_summary, items):
        calls.append(
            {
                "model": model,
                "old": old_summary,
                # P3 passes (Message, visible_text) pairs, not bare messages
                "items": list(items),
            }
        )
        if state["error"] is not None:
            raise state["error"]
        return state["result"]

    monkeypatch.setattr(compression, "_summarize", fake_summarize)
    return type("SummarizeSpy", (), {"calls": calls, "state": state})


def _ids(call) -> list[int]:
    return [m.id for m, _ in call["items"]]


def _texts(call) -> list[str]:
    return [text for _, text in call["items"]]


async def _setup(db, *, count=COUNT, size=SIZE):
    user = await create_user(db)
    conv = await create_conversation(db, user.id)
    msgs = await seed_messages(db, conv.id, count, content="x" * size)
    return user, conv, msgs


async def _rows(db, conv_id):
    result = await db.scalars(
        select(Compression)
        .where(Compression.conversation_id == conv_id)
        .order_by(Compression.id)
    )
    return list(result)


async def _lock_held(conv_id) -> bool:
    return bool(await redis_client.get(f"{compression.LOCK_PREFIX}{conv_id}"))


def _types(events):
    return [ev["type"] for _, ev in events]


class TestCompressSuccess:
    async def test_summary_persisted_and_audited(self, db, published, summarize):
        user, conv, msgs = await _setup(db)

        result = await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=KEEP
        )

        # the keep window covers msgs[8..9] whole plus the tail of msgs[7];
        # everything before (and the 112-char prefix of msgs[7]) is folded
        assert result["until_message_id"] == msgs[BOUNDARY].id
        assert result["summary_from_offset"] == FOLDED_PREFIX
        assert result["fold_count"] == FOLD_COUNT
        assert result["summary_tokens"] == int(len("摘要内容") / CPT)

        await db.refresh(conv)
        assert conv.summary == "摘要内容"
        assert conv.summary_until_id == msgs[BOUNDARY].id
        assert conv.summary_from_offset == FOLDED_PREFIX
        assert conv.context_tokens == 0
        assert conv.last_context_chars == 0

        rows = await _rows(db, conv.id)
        assert len(rows) == 1
        audit = rows[0]
        assert audit.kind == "manual"
        assert audit.model == settings.compress_model
        assert audit.until_message_id == msgs[BOUNDARY].id
        assert audit.char_offset == FOLDED_PREFIX
        assert audit.keep_tokens == KEEP
        assert audit.input_tokens == 111
        assert audit.output_tokens == 222
        assert audit.summary == "摘要内容"

    async def test_events_published_in_order(self, db, published, summarize):
        user, conv, msgs = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=KEEP
        )

        assert _types(published) == [
            "compression.started",
            "compression.progress",
            "compression.finished",
            "conversation.updated",
        ]
        assert all(user_id == str(user.id) for user_id, _ in published)

        started = published[0][1]
        assert started["conversation_id"] == str(conv.id)
        assert started["kind"] == "manual"

        progress = published[1][1]
        assert (progress["chunk"], progress["total"]) == (1, 1)

        finished = published[2][1]
        assert finished["until_message_id"] == msgs[BOUNDARY].id
        assert finished["summary_from_offset"] == FOLDED_PREFIX
        assert finished["kind"] == "manual"
        assert finished["summary_tokens"] == int(len("摘要内容") / CPT)

        conv_event = published[3][1]["conversation"]
        assert conv_event["id"] == str(conv.id)
        assert conv_event["summary_until_id"] == msgs[BOUNDARY].id
        assert conv_event["summary_from_offset"] == FOLDED_PREFIX

    async def test_summarize_receives_fold_window_and_model(
        self, db, published, summarize
    ):
        user, conv, msgs = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=KEEP
        )

        assert len(summarize.calls) == 1
        call = summarize.calls[0]
        assert call["model"] == settings.compress_model
        assert call["old"] is None
        # whole messages 0..6 plus msgs[7] only up to the split point
        assert _ids(call) == [m.id for m in msgs[:FOLD_COUNT]]
        assert _texts(call)[:BOUNDARY] == [m.content for m in msgs[:BOUNDARY]]
        assert _texts(call)[BOUNDARY] == msgs[BOUNDARY].content[:FOLDED_PREFIX]

        # a partly visible message is explicitly annotated for the model
        boundary = msgs[BOUNDARY]
        transcript = compression._transcript(call["items"])
        assert (
            f"[#{boundary.id}] 助手："
            f"{boundary.content[:FOLDED_PREFIX]}（仅前段，后文保留）"
        ) in transcript

    async def test_lock_released_after_success(self, db, published, summarize):
        user, conv, _ = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=KEEP
        )
        assert await _lock_held(conv.id) is False

    async def test_existing_summary_is_extended(self, db, published, summarize):
        user, conv, msgs = await _setup(db, count=12)
        conv.summary = "旧摘要"
        conv.summary_until_id = msgs[1].id
        # v1 semantics: msgs[1] was folded as a whole message
        conv.summary_from_offset = len(msgs[1].content)
        await db.commit()

        result = await compression.compress_conversation(
            db, conv, str(user.id), "auto", keep_tokens=KEEP
        )

        # only messages after summary_until_id take part; the fully folded
        # boundary is not folded again
        assert summarize.calls[0]["old"] == "旧摘要"
        assert _ids(summarize.calls[0])[0] == msgs[2].id
        # same window shifted by two messages -> msgs[9] becomes the boundary
        assert result["until_message_id"] == msgs[9].id
        assert result["summary_from_offset"] == FOLDED_PREFIX


class TestCompressPartialBoundary:
    async def test_refold_extends_the_same_boundary_offset(
        self, db, published, summarize
    ):
        user, conv, msgs = await _setup(db, count=2, size=100)
        content = msgs[1].content
        conv.summary = "旧摘要"
        conv.summary_until_id = msgs[1].id
        conv.summary_from_offset = 60
        await db.commit()

        # effective text = content[60:] (44 chars); keep 14 -> fold 30 more
        result = await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=10
        )

        folded_suffix = content[60:90]
        assert result["until_message_id"] == msgs[1].id
        assert result["summary_from_offset"] == 90
        assert result["fold_count"] == 1
        assert _ids(summarize.calls[0]) == [msgs[1].id]
        assert _texts(summarize.calls[0]) == [folded_suffix]
        transcript = compression._transcript(summarize.calls[0]["items"])
        assert f"{folded_suffix}（仅前段，后文保留）" in transcript

        await db.refresh(conv)
        assert conv.summary_until_id == msgs[1].id
        assert conv.summary_from_offset == 90

        rows = await _rows(db, conv.id)
        assert [r.char_offset for r in rows] == [90]


class TestCompressMultiChunk:
    async def test_chunks_progress_and_carry_summary(
        self, db, published, summarize, monkeypatch
    ):
        monkeypatch.setattr(
            compression,
            "settings",
            dataclasses.replace(settings, compress_chunk_tokens=100),
        )
        user, conv, msgs = await _setup(db)

        result = await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=KEEP
        )

        # chunk cap = 100 * 1.4 = 140 chars -> every folded item is its own
        # chunk (the last one being the 112-char prefix of msgs[7])
        progress = [ev for _, ev in published if ev["type"] == "compression.progress"]
        assert len(progress) == result["fold_count"] == FOLD_COUNT
        assert [ev["chunk"] for ev in progress] == list(range(1, FOLD_COUNT + 1))
        assert {ev["total"] for ev in progress} == {FOLD_COUNT}

        assert len(summarize.calls) == FOLD_COUNT
        assert summarize.calls[0]["old"] is None
        assert all(call["old"] == "摘要内容" for call in summarize.calls[1:])
        assert [len(call["items"]) for call in summarize.calls] == [1] * FOLD_COUNT
        assert _texts(summarize.calls[-1]) == [msgs[BOUNDARY].content[:FOLDED_PREFIX]]


class TestCompressGuards:
    async def test_too_short_raises_400(self, db, published, summarize):
        user, conv, _ = await _setup(db, count=1, size=10)

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=1000
            )

        assert excinfo.value.status == 400
        assert "无需压缩" in excinfo.value.message
        assert _types(published) == [
            "compression.started",
            "compression.failed",
        ]
        assert await _rows(db, conv.id) == []
        assert await _lock_held(conv.id) is False

    async def test_too_short_skipped_when_allowed(
        self, db, published, summarize, caplog
    ):
        user, conv, _ = await _setup(db, count=1, size=10)

        with caplog.at_level(logging.INFO, logger="novels.compression"):
            result = await compression.compress_conversation(
                db, conv, str(user.id), "auto", keep_tokens=1000, allow_skip=True
            )

        assert result == {"skipped": True}
        assert "reason=too_short" in caplog.text
        assert _types(published) == [
            "compression.started",
            "compression.finished",
        ]
        assert published[-1][1]["skipped"] is True
        assert await _rows(db, conv.id) == []

    async def test_single_long_message_folds_its_prefix(self, db, published, summarize):
        """P3: one long message can be split instead of being rejected."""
        user, conv, msgs = await _setup(db, count=1, size=500)

        result = await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=10
        )

        # keep 14 chars -> the first 490 chars of the only message are folded
        assert result["until_message_id"] == msgs[0].id
        assert result["summary_from_offset"] == 490
        assert result["fold_count"] == 1
        assert _texts(summarize.calls[0]) == [msgs[0].content[:490]]

        await db.refresh(conv)
        assert conv.summary_from_offset == 490
        # the 14 live chars are exactly the un-folded suffix
        assert len(msgs[0].content) - conv.summary_from_offset == 14

    async def test_no_foldable_history_raises_400(self, db, published, summarize):
        # an existing summary bypasses the too-short guard, but nothing fits
        # outside the keep window -> the fold is empty
        user, conv, _ = await _setup(db, count=1, size=500)
        conv.summary = "旧摘要"
        await db.commit()

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=KEEP
            )

        assert excinfo.value.status == 400
        assert "没有可压缩" in excinfo.value.message
        assert _types(published) == [
            "compression.started",
            "compression.failed",
        ]
        assert await _rows(db, conv.id) == []

    async def test_no_foldable_skipped_when_allowed(
        self, db, published, summarize, caplog
    ):
        user, conv, _ = await _setup(db, count=1, size=500)
        conv.summary = "旧摘要"
        await db.commit()

        with caplog.at_level(logging.INFO, logger="novels.compression"):
            result = await compression.compress_conversation(
                db, conv, str(user.id), "auto", keep_tokens=KEEP, allow_skip=True
            )

        assert result == {"skipped": True}
        assert "reason=no_foldable_history" in caplog.text
        assert _types(published) == [
            "compression.started",
            "compression.finished",
        ]
        assert published[-1][1]["skipped"] is True
        assert await _rows(db, conv.id) == []

    async def test_fully_summarized_conversation_has_nothing_to_fold(
        self, db, published, summarize
    ):
        user, conv, msgs = await _setup(db, count=2, size=100)
        conv.summary = "旧摘要"
        conv.summary_until_id = msgs[-1].id
        conv.summary_from_offset = len(msgs[-1].content)
        await db.commit()

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=10
            )
        assert excinfo.value.status == 400
        assert "没有可压缩" in excinfo.value.message

    async def test_concurrent_compression_conflicts_409(self, db, published, summarize):
        user, conv, _ = await _setup(db)
        await redis_client.set(
            f"{compression.LOCK_PREFIX}{conv.id}", "1", nx=True, ex=60
        )

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=KEEP
            )

        assert excinfo.value.status == 409
        assert "正在压缩" in excinfo.value.message
        assert published == []
        assert summarize.calls == []

    async def test_empty_summary_raises_502(self, db, published, summarize):
        summarize.state["result"] = ("", None, None)
        user, conv, _ = await _setup(db)

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=KEEP
            )

        assert excinfo.value.status == 502
        assert "摘要生成失败" in excinfo.value.message
        assert published[-1][1]["type"] == "compression.failed"
        assert await _rows(db, conv.id) == []
        assert await _lock_held(conv.id) is False
        await db.refresh(conv)
        assert conv.summary is None

    async def test_summarize_exception_becomes_502(self, db, published, summarize):
        summarize.state["error"] = RuntimeError("boom")
        user, conv, _ = await _setup(db)

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=KEEP
            )

        assert excinfo.value.status == 502
        assert "RuntimeError" in excinfo.value.message
        assert "boom" in excinfo.value.message
        assert published[-1][1]["type"] == "compression.failed"
        assert "boom" in published[-1][1]["message"]

    async def test_service_error_from_summarize_is_preserved(
        self, db, published, summarize
    ):
        summarize.state["error"] = ServiceError("上游限流", 429)
        user, conv, _ = await _setup(db)

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=KEEP
            )

        assert excinfo.value.status == 429
        assert excinfo.value.message == "上游限流"
        assert published[-1][1]["message"] == "上游限流"
        assert await _lock_held(conv.id) is False


class TestCompressDefaults:
    async def test_keep_tokens_defaults_to_settings(
        self, db, published, summarize, monkeypatch
    ):
        monkeypatch.setattr(
            compression,
            "settings",
            dataclasses.replace(settings, keep_recent_tokens=1000),
        )
        user, conv, _ = await _setup(db)

        await compression.compress_conversation(db, conv, str(user.id), "manual")

        rows = await _rows(db, conv.id)
        assert rows and rows[0].keep_tokens == 1000


class TestSummarize:
    """Exercises the real `_summarize` prompt-building with a stubbed client."""

    @staticmethod
    def _fake_client(calls, content="  摘要  ", usage=(7, 3)):
        usage_obj = (
            SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1])
            if usage
            else None
        )
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=usage_obj,
        )

        async def create(**kwargs):
            calls.append(kwargs)
            return response

        completions = SimpleNamespace(create=create)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions))

    @staticmethod
    def _item(msg_id: int, role: str, content: str, visible=None):
        msg = SimpleNamespace(id=msg_id, role=role, content=content)
        return (msg, content if visible is None else visible)

    async def test_builds_prompt_and_strips_content(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(compression.llm, "client", lambda: self._fake_client(calls))
        items = [
            self._item(1, "user", "问题"),
            self._item(2, "assistant", "回答"),
        ]

        content, tin, tout = await compression._summarize("model-x", "旧摘要", items)

        assert content == "摘要"
        assert (tin, tout) == (7, 3)

        call = calls[0]
        assert call["model"] == "model-x"
        assert call["temperature"] == 0.3
        assert call["max_tokens"] == settings.summary_max_tokens

        system_prompt, user_prompt = call["messages"]
        assert system_prompt["role"] == "system"
        assert str(settings.summary_max_tokens) in system_prompt["content"]
        assert user_prompt["role"] == "user"
        assert "【旧摘要】" in user_prompt["content"]
        assert "旧摘要" in user_prompt["content"]
        assert "【新增对话】" in user_prompt["content"]
        assert "[#1] 用户：问题" in user_prompt["content"]
        assert "[#2] 助手：回答" in user_prompt["content"]
        assert "后文保留" not in user_prompt["content"]

    async def test_partial_item_is_annotated_in_prompt(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(compression.llm, "client", lambda: self._fake_client(calls))

        await compression._summarize(
            "model-x", None, [self._item(3, "user", "完整内容", "完整")]
        )

        user_prompt = calls[0]["messages"][1]["content"]
        assert "[#3] 用户：完整（仅前段，后文保留）" in user_prompt

    async def test_without_old_summary(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(compression.llm, "client", lambda: self._fake_client(calls))

        await compression._summarize("model-x", None, [self._item(5, "user", "hi")])

        user_prompt = calls[0]["messages"][1]["content"]
        assert "【旧摘要】" not in user_prompt
        assert "【新增对话】" in user_prompt

    async def test_missing_usage_returns_none_tokens(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(
            compression.llm,
            "client",
            lambda: self._fake_client(calls, usage=None),
        )

        _, tin, tout = await compression._summarize("m", None, [])
        assert tin is None
        assert tout is None

    async def test_none_content_becomes_empty_string(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(
            compression.llm,
            "client",
            lambda: self._fake_client(calls, content=None),
        )

        content, _, _ = await compression._summarize("m", None, [])
        assert content == ""
