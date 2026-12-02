"""Service-level tests for compression.compress_conversation.

The LLM is never called: ``compression._summarize`` and
``event_bus.publish`` are monkeypatched.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest
from helpers import create_conversation, create_user, seed_messages
from sqlalchemy import select

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.redis import redis as redis_client
from app.models import Compression
from app.services import compression, event_bus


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
        calls.append({"model": model, "old": old_summary, "ids": [m.id for m in items]})
        if state["error"] is not None:
            raise state["error"]
        return state["result"]

    monkeypatch.setattr(compression, "_summarize", fake_summarize)
    return type("SummarizeSpy", (), {"calls": calls, "state": state})


async def _setup(db, *, count=10, size=500):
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
            db, conv, str(user.id), "manual", keep_tokens=1000
        )

        # keep_chars = 1000 * 1.4 ; walking back: 3 messages (1512 chars) enough
        assert result["until_message_id"] == msgs[6].id
        assert result["fold_count"] == 7
        assert result["summary_tokens"] == int(len("摘要内容") / 1.4)

        await db.refresh(conv)
        assert conv.summary == "摘要内容"
        assert conv.summary_until_id == msgs[6].id
        assert conv.context_tokens == 0
        assert conv.last_context_chars == 0

        rows = await _rows(db, conv.id)
        assert len(rows) == 1
        audit = rows[0]
        assert audit.kind == "manual"
        assert audit.model == settings.compress_model
        assert audit.until_message_id == msgs[6].id
        assert audit.keep_tokens == 1000
        assert audit.input_tokens == 111
        assert audit.output_tokens == 222
        assert audit.summary == "摘要内容"

    async def test_events_published_in_order(self, db, published, summarize):
        user, conv, msgs = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=1000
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
        assert finished["until_message_id"] == msgs[6].id
        assert finished["kind"] == "manual"
        assert finished["summary_tokens"] == int(len("摘要内容") / 1.4)

        conv_event = published[3][1]["conversation"]
        assert conv_event["id"] == str(conv.id)
        assert conv_event["summary_until_id"] == msgs[6].id

    async def test_summarize_receives_fold_window_and_model(
        self, db, published, summarize
    ):
        user, conv, msgs = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=1000
        )

        assert len(summarize.calls) == 1
        call = summarize.calls[0]
        assert call["model"] == settings.compress_model
        assert call["old"] is None
        assert call["ids"] == [m.id for m in msgs[:7]]

    async def test_lock_released_after_success(self, db, published, summarize):
        user, conv, _ = await _setup(db)
        await compression.compress_conversation(
            db, conv, str(user.id), "manual", keep_tokens=1000
        )
        assert await _lock_held(conv.id) is False

    async def test_existing_summary_is_extended(self, db, published, summarize):
        user, conv, msgs = await _setup(db, count=12)
        conv.summary = "旧摘要"
        conv.summary_until_id = msgs[1].id
        await db.commit()

        await compression.compress_conversation(
            db, conv, str(user.id), "auto", keep_tokens=1000
        )

        # only messages after summary_until_id take part
        assert summarize.calls[0]["old"] == "旧摘要"
        assert summarize.calls[0]["ids"][0] == msgs[2].id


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
            db, conv, str(user.id), "manual", keep_tokens=1000
        )

        # chunk cap = 100 * 1.4 = 140 chars -> one 504-char message per chunk
        progress = [ev for _, ev in published if ev["type"] == "compression.progress"]
        assert len(progress) == result["fold_count"] == 7
        assert [ev["chunk"] for ev in progress] == list(range(1, 8))
        assert {ev["total"] for ev in progress} == {7}

        assert len(summarize.calls) == 7
        assert summarize.calls[0]["old"] is None
        assert all(call["old"] == "摘要内容" for call in summarize.calls[1:])
        assert [len(call["ids"]) for call in summarize.calls] == [1] * 7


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

    async def test_too_short_skipped_when_allowed(self, db, published, summarize):
        user, conv, _ = await _setup(db, count=1, size=10)

        result = await compression.compress_conversation(
            db, conv, str(user.id), "auto", keep_tokens=1000, allow_skip=True
        )

        assert result == {"skipped": True}
        assert _types(published) == [
            "compression.started",
            "compression.finished",
        ]
        assert published[-1][1]["skipped"] is True
        assert await _rows(db, conv.id) == []

    async def test_no_foldable_history_raises_400(self, db, published, summarize):
        user, conv, _ = await _setup(db, count=1, size=500)

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=10
            )

        assert excinfo.value.status == 400
        assert "没有可压缩" in excinfo.value.message

    async def test_no_foldable_skipped_when_allowed(self, db, published, summarize):
        user, conv, _ = await _setup(db, count=1, size=500)

        result = await compression.compress_conversation(
            db, conv, str(user.id), "auto", keep_tokens=10, allow_skip=True
        )

        assert result == {"skipped": True}
        assert published[-1][1]["skipped"] is True

    async def test_fully_summarized_conversation_has_nothing_to_fold(
        self, db, published, summarize
    ):
        user, conv, msgs = await _setup(db, count=2, size=100)
        conv.summary = "旧摘要"
        conv.summary_until_id = msgs[-1].id
        await db.commit()

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=10
            )
        assert excinfo.value.status == 400

    async def test_concurrent_compression_conflicts_409(self, db, published, summarize):
        user, conv, _ = await _setup(db)
        await redis_client.set(
            f"{compression.LOCK_PREFIX}{conv.id}", "1", nx=True, ex=60
        )

        with pytest.raises(ServiceError) as excinfo:
            await compression.compress_conversation(
                db, conv, str(user.id), "manual", keep_tokens=1000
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
                db, conv, str(user.id), "manual", keep_tokens=1000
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
                db, conv, str(user.id), "manual", keep_tokens=1000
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
                db, conv, str(user.id), "manual", keep_tokens=1000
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

    async def test_builds_prompt_and_strips_content(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(compression.llm, "client", lambda: self._fake_client(calls))
        items = [
            SimpleNamespace(id=1, role="user", content="问题"),
            SimpleNamespace(id=2, role="assistant", content="回答"),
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

    async def test_without_old_summary(self, monkeypatch):
        calls: list[dict] = []
        monkeypatch.setattr(compression.llm, "client", lambda: self._fake_client(calls))

        await compression._summarize(
            "model-x", None, [SimpleNamespace(id=5, role="user", content="hi")]
        )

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
