"""Chat SSE endpoint: event sequence, persistence, errors, auto-compression."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from types import SimpleNamespace

from fake_llm import default_chunks
from helpers import add_message, seed_messages
from sqlalchemy import select

from app.core.config import settings
from app.models import Conversation, Message


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        data_lines = [
            line[5:].strip() for line in block.splitlines() if line.startswith("data:")
        ]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


TYPES = lambda events: [e["type"] for e in events]  # noqa: E731


async def _conversation(db, conv_id: str) -> Conversation:
    return await db.get(Conversation, uuid.UUID(conv_id))


async def _messages(db, conv_id: str) -> list[Message]:
    rows = await db.scalars(
        select(Message)
        .where(Message.conversation_id == uuid.UUID(conv_id))
        .order_by(Message.id)
    )
    return list(rows)


class TestChatGuards:
    async def test_requires_login(self, client):
        resp = await client.post("/api/chat", json={"content": "hi"})
        assert resp.status_code == 401

    async def test_schema_rejects_empty_body_content(self, auth_user):
        resp = await auth_user.client.post("/api/chat", json={"content": ""})
        assert resp.status_code == 422

    async def test_whitespace_only_content_rejected(self, auth_user, fake_llm):
        resp = await auth_user.client.post("/api/chat", json={"content": "   "})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "消息不能为空"
        assert fake_llm.calls == []

    async def test_missing_api_key_rejects_chat(self, auth_user, monkeypatch):
        from app.api.routers import chat as chat_module

        monkeypatch.setattr(
            chat_module,
            "settings",
            SimpleNamespace(
                api_key="",
                model_default=settings.model_default,
                context_budget=settings.context_budget,
                context_trigger_ratio=settings.context_trigger_ratio,
            ),
        )
        resp = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert resp.status_code == 400
        assert "MIMO_API_KEY" in resp.json()["detail"]

    async def test_invalid_conversation_id_404(self, auth_user, fake_llm):
        resp = await auth_user.client.post(
            "/api/chat", json={"conversation_id": "not-a-uuid", "content": "hi"}
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "会话不存在"

    async def test_rate_limit_blocks_before_llm_and_recovers(self, auth_user, fake_llm):
        """G3: the per-user chat limiter must reject before the upstream call."""
        from app.core.redis import redis as app_redis

        stream = fake_llm.use()
        key = f"novels:rl:chat:{auth_user.id}"
        await app_redis.set(key, 30, ex=60)

        blocked = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert blocked.status_code == 429
        assert "操作过于频繁" in blocked.json()["detail"]
        # the fake stream was never entered/consumed: no LLM work happened
        assert fake_llm.calls == []
        assert stream.entered is False
        assert stream.consumed == 0
        assert await app_redis.ttl(key) > 0

        await app_redis.delete(key)
        allowed = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert allowed.status_code == 200
        assert TYPES(parse_sse(allowed.text)) == [
            "meta",
            "reasoning",
            "delta",
            "delta",
            "done",
        ]
        assert len(fake_llm.calls) == 1
        assert stream.consumed > 0


class TestChatHappyPath:
    async def test_stream_events_and_persistence(self, auth_user, fake_llm, db):
        content = "你好，介绍一下这个功能"
        resp = await auth_user.client.post("/api/chat", json={"content": content})

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"

        events = parse_sse(resp.text)
        assert TYPES(events) == ["meta", "reasoning", "delta", "delta", "done"]

        meta = events[0]
        assert meta["conversation"]["title"] == content
        assert meta["conversation"]["model"] == settings.model_default
        assert isinstance(meta["user_message_id"], int)

        assert events[1]["text"] == "先想一想"
        assert [events[2]["text"], events[3]["text"]] == ["你好", "，世界"]

        done = events[4]
        assert isinstance(done["message_id"], int)
        assert (done["tokens_in"], done["tokens_out"]) == (11, 22)

        conv = await _conversation(db, meta["conversation"]["id"])
        assert conv is not None
        assert conv.title == content

        rows = await _messages(db, meta["conversation"]["id"])
        assert [m.role for m in rows] == ["user", "assistant"]
        assert rows[0].content == content
        assert rows[1].content == "你好，世界"
        assert rows[1].reasoning == "先想一想"
        assert rows[1].reasoning_ms is not None
        assert rows[1].reasoning_ms >= 0
        assert (rows[1].tokens_in, rows[1].tokens_out) == (11, 22)
        assert rows[1].id == done["message_id"]

        assert conv.context_tokens == 33
        assert conv.last_context_chars == len(content) + len("你好，世界")

        call = fake_llm.calls[0]
        assert call["model"] == settings.model_default
        assert call["messages"] == [{"role": "user", "content": content}]

    async def test_second_turn_uses_history_and_same_conversation(
        self, auth_user, fake_llm, db
    ):
        first = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "第一句"})).text
        )
        conv_id = first[0]["conversation"]["id"]

        fake_llm.use(chunks=default_chunks(content1="第二", content2="句"))
        second = parse_sse(
            (
                await auth_user.client.post(
                    "/api/chat",
                    json={"conversation_id": conv_id, "content": "继续"},
                )
            ).text
        )

        assert TYPES(second) == ["meta", "reasoning", "delta", "delta", "done"]
        assert second[0]["conversation"]["id"] == conv_id

        history = fake_llm.calls[1]["messages"]
        assert history == [
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "你好，世界"},
            {"role": "user", "content": "继续"},
        ]

        rows = await _messages(db, conv_id)
        assert [m.role for m in rows] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    async def test_model_override_updates_conversation(
        self, auth_user, fake_llm, db, conversation_factory
    ):
        conv = await conversation_factory(auth_user, model="m0")

        resp = await auth_user.client.post(
            "/api/chat",
            json={
                "conversation_id": str(conv.id),
                "content": "hi",
                "model": "m2",
            },
        )
        assert resp.status_code == 200
        await db.refresh(conv)
        assert conv.model == "m2"
        assert fake_llm.calls[0]["model"] == "m2"

        from app.core.redis import redis as app_redis
        from app.services.event_bus import STREAM_PREFIX

        entries = await app_redis.xrange(STREAM_PREFIX + auth_user.id)
        types = [json.loads(fields["data"])["type"] for _, fields in entries]
        assert "conversation.updated" in types

    async def test_history_includes_summary_as_system_message(
        self, auth_user, fake_llm, db, conversation_factory
    ):
        conv = await conversation_factory(auth_user)
        seeded = await seed_messages(db, conv.id, 2, content="旧内容")
        conv.summary = "压缩摘要"
        conv.summary_until_id = seeded[0].id
        # P3 partial fold: "旧内容" was folded, only the "0000" suffix stays live
        conv.summary_from_offset = 3
        await db.commit()

        await auth_user.client.post(
            "/api/chat",
            json={"conversation_id": str(conv.id), "content": "新问题"},
        )

        history = fake_llm.calls[0]["messages"]
        assert history[0]["role"] == "system"
        assert "压缩摘要" in history[0]["content"]
        # the summary replaces the folded prefix; only the boundary suffix is
        # replayed, never the whole boundary message
        assert history[1] == {"role": "user", "content": seeded[0].content[3:]}
        assert history[2] == {"role": "assistant", "content": seeded[1].content}
        assert history[-1] == {"role": "user", "content": "新问题"}


class TestChatErrorBranches:
    async def test_stream_exception_emits_error_and_keeps_partial(
        self, auth_user, fake_llm, db
    ):
        fake_llm.use(error=RuntimeError("upstream boom"), error_after=1)

        resp = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert resp.status_code == 200
        events = parse_sse(resp.text)

        assert TYPES(events) == ["meta", "reasoning", "error"]
        assert "未知错误" in events[-1]["message"]
        assert "upstream boom" in events[-1]["message"]

        conv_id = events[0]["conversation"]["id"]
        rows = await _messages(db, conv_id)
        assert [m.role for m in rows] == ["user", "assistant"]
        assert rows[1].content == ""
        assert rows[1].reasoning == "先想一想"
        assert rows[1].tokens_in is None

    async def test_error_before_any_chunk_persists_nothing(
        self, auth_user, fake_llm, db
    ):
        fake_llm.use(
            chunks=[], with_usage=False, error=RuntimeError("boom"), error_after=0
        )

        events = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert TYPES(events) == ["meta", "error"]

        rows = await _messages(db, events[0]["conversation"]["id"])
        assert [m.role for m in rows] == ["user"]

    async def test_empty_model_output_yields_error_event(self, auth_user, fake_llm, db):
        fake_llm.use(chunks=[], with_usage=True)

        events = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert TYPES(events) == ["meta", "error"]
        assert "没有返回内容" in events[-1]["message"]

        rows = await _messages(db, events[0]["conversation"]["id"])
        assert [m.role for m in rows] == ["user"]


class TestChatAutoCompression:
    async def test_auto_compress_runs_before_streaming(
        self, auth_user, fake_llm, db, monkeypatch, conversation_factory
    ):
        from app.services import compression, jobs

        conv = await conversation_factory(auth_user)
        await seed_messages(db, conv.id, 2, content="长内容" * 50)

        enqueued: list[dict] = []

        async def huge_estimate(session, conversation, extra_chars=0):
            return 10**9

        async def noop_wait(session, conversation, user_id, kind, keep_tokens=None):
            enqueued.append({"kind": kind, "conversation_id": str(conversation.id)})
            return {"state": "done"}

        monkeypatch.setattr(compression, "estimate_context_tokens", huge_estimate)
        monkeypatch.setattr(jobs, "enqueue_and_wait", noop_wait)

        resp = await auth_user.client.post(
            "/api/chat",
            json={"conversation_id": str(conv.id), "content": "触发压缩"},
        )
        assert resp.status_code == 200
        events = parse_sse(resp.text)
        assert TYPES(events) == ["meta", "reasoning", "delta", "delta", "done"]

        assert enqueued == [{"kind": "auto", "conversation_id": str(conv.id)}]

    async def test_no_auto_compress_when_below_trigger(
        self, auth_user, fake_llm, db, monkeypatch, conversation_factory
    ):
        from app.services import compression, jobs

        conv = await conversation_factory(auth_user)

        async def small_estimate(session, conversation, extra_chars=0):
            return 1

        async def boom(*args, **kwargs):
            raise AssertionError("enqueue_and_wait must not be called")

        monkeypatch.setattr(compression, "estimate_context_tokens", small_estimate)
        monkeypatch.setattr(jobs, "enqueue_and_wait", boom)

        resp = await auth_user.client.post(
            "/api/chat",
            json={"conversation_id": str(conv.id), "content": "hi"},
        )
        assert resp.status_code == 200

    async def test_auto_compress_disabled_flag(
        self, auth_user, fake_llm, db, monkeypatch, conversation_factory
    ):
        from app.services import compression, jobs

        conv = await conversation_factory(auth_user, auto_compress=False)

        async def boom(*args, **kwargs):
            raise AssertionError("must not compress")

        monkeypatch.setattr(jobs, "enqueue_and_wait", boom)
        monkeypatch.setattr(
            compression,
            "estimate_context_tokens",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no estimate")),
        )

        resp = await auth_user.client.post(
            "/api/chat",
            json={"conversation_id": str(conv.id), "content": "hi"},
        )
        assert resp.status_code == 200

    async def test_context_overflow_retries_after_forced_compression(
        self, auth_user, fake_llm, db, monkeypatch, conversation_factory
    ):
        from fake_llm import FakeStream, make_chunk, make_usage

        from app.services import jobs, llm

        conv = await conversation_factory(auth_user)
        await add_message(db, conv.id, "user", "历史")

        good_stream = FakeStream(
            [
                make_chunk(content="成功"),
                make_chunk(usage=make_usage(1, 2)),
            ]
        )
        calls = {"n": 0}

        async def flaky_stream_chat(model, messages):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("context length exceeded")
            return good_stream

        forced: list[str] = []

        async def fake_enqueue(session, conversation, user_id, kind, keep_tokens=None):
            forced.append(kind)
            return {"state": "done"}

        monkeypatch.setattr(llm, "stream_chat", flaky_stream_chat)
        monkeypatch.setattr(llm, "is_context_overflow", lambda e: True)
        monkeypatch.setattr(jobs, "enqueue_and_wait", fake_enqueue)

        events = parse_sse(
            (
                await auth_user.client.post(
                    "/api/chat",
                    json={"conversation_id": str(conv.id), "content": "hi"},
                )
            ).text
        )

        assert calls["n"] == 2
        assert forced == ["auto"]
        assert TYPES(events) == ["meta", "delta", "done"]
        assert events[1]["text"] == "成功"


class TestChatResumesAfterAutoCompression:
    """G2-B: a compression worker commits through its own session while the
    chat request holds its own Conversation instance. After the job reports
    done the route must refresh that instance (not reuse stale attributes and
    not leave it expired, which would raise MissingGreenlet on access)."""

    async def test_chat_streams_and_persists_after_worker_commits_compression(
        self, auth_user, fake_llm, db, monkeypatch, conversation_factory
    ):
        from app.core.db import SessionLocal
        from app.services import compression, jobs

        conv = await conversation_factory(auth_user)
        seeded = await seed_messages(db, conv.id, 4, content="旧内容")
        summary_text = "压缩摘要：前四轮讨论的结论"
        until_id = seeded[-1].id

        async def huge_estimate(session, conversation, extra_chars=0):
            return 10**9

        async def worker_commit_stub(
            session, conversation, user_id, kind, keep_tokens=None
        ):
            # Simulate the worker: it commits summary/summary_until_id through
            # an independent SessionLocal before the job state becomes done.
            async with SessionLocal() as worker_session:
                row = await worker_session.get(Conversation, conversation.id)
                assert row is not None
                row.summary = summary_text
                row.summary_until_id = until_id
                # the boundary message was folded as a whole
                row.summary_from_offset = len(seeded[-1].content)
                row.context_tokens = 0
                row.last_context_chars = 0
                await worker_session.commit()
            return {"state": "done"}

        monkeypatch.setattr(compression, "estimate_context_tokens", huge_estimate)
        monkeypatch.setattr(jobs, "enqueue_and_wait", worker_commit_stub)

        resp = await auth_user.client.post(
            "/api/chat",
            json={"conversation_id": str(conv.id), "content": "压缩后继续"},
        )
        assert resp.status_code == 200
        events = parse_sse(resp.text)
        assert TYPES(events)[0] == "meta"
        assert TYPES(events)[-1] == "done"

        # meta must carry the worker-committed value: the old, stale conv
        # object would still report summary_until_id=None here.
        meta = events[0]["conversation"]
        assert meta["id"] == str(conv.id)
        assert meta["summary_until_id"] == until_id
        assert meta["summary_from_offset"] == len(seeded[-1].content)

        # The history sent upstream starts with the fresh summary and only
        # keeps messages newer than summary_until_id.
        history = fake_llm.calls[0]["messages"]
        assert history[0]["role"] == "system"
        assert summary_text in history[0]["content"]
        assert history[1:] == [{"role": "user", "content": "压缩后继续"}]

        done = events[-1]
        assert (done["tokens_in"], done["tokens_out"]) == (11, 22)

        rows = await _messages(db, str(conv.id))
        assert [m.role for m in rows[:4]] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [(m.role, m.content) for m in rows[4:]] == [
            ("user", "压缩后继续"),
            ("assistant", "你好，世界"),
        ]
        assert rows[-1].id == done["message_id"]
        assert (rows[-1].tokens_in, rows[-1].tokens_out) == (11, 22)

        await db.refresh(conv)
        assert conv.summary_until_id == until_id
        assert conv.context_tokens == 33
        sent_system = (
            "以下为此前对话的压缩摘要，请作为背景继续对话：\n\n" + summary_text
        )
        assert conv.last_context_chars == (
            len(sent_system) + len("压缩后继续") + len("你好，世界")
        )


class TestChatPersistenceFailure:
    async def test_quiet_persist_failure_is_swallowed(
        self, auth_user, fake_llm, db, monkeypatch
    ):
        from app.api.routers import chat as chat_module

        real_add = chat_module.messages_repo.add

        async def flaky_repo(session, message):
            if message.role == "assistant":
                raise RuntimeError("db down")
            return await real_add(session, message)

        monkeypatch.setattr(chat_module.messages_repo, "add", flaky_repo)
        fake_llm.use(error=RuntimeError("upstream boom"), error_after=1)

        resp = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert resp.status_code == 200
        events = parse_sse(resp.text)
        # the stream still terminates with an error event even though the
        # partial assistant message could not be stored
        assert TYPES(events) == ["meta", "reasoning", "error"]

        rows = await _messages(db, events[0]["conversation"]["id"])
        assert [m.role for m in rows] == ["user"]


class TestChatUpstreamFailures:
    async def test_service_error_message_is_passed_through(
        self, auth_user, db, monkeypatch
    ):
        from app.core.errors import ServiceError
        from app.services import llm

        async def boom(model, messages):
            raise ServiceError("配额不足", 429)

        monkeypatch.setattr(llm, "stream_chat", boom)
        monkeypatch.setattr(llm, "is_context_overflow", lambda e: False)

        events = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert TYPES(events) == ["meta", "error"]
        assert events[-1]["message"] == "配额不足"

    async def test_transport_error_is_described(self, auth_user, monkeypatch):
        from app.services import llm

        async def boom(model, messages):
            raise RuntimeError("network down")

        monkeypatch.setattr(llm, "stream_chat", boom)
        monkeypatch.setattr(llm, "is_context_overflow", lambda e: False)

        events = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert TYPES(events) == ["meta", "error"]
        assert "network down" in events[-1]["message"]


class TestChatCancellation:
    async def test_disconnect_persists_partial_reply(self, auth_user, db, monkeypatch):
        from fake_llm import make_chunk

        from app.api.routers import chat as chat_module
        from app.repositories import users as users_repo
        from app.schemas import ChatRequest
        from app.services import llm

        class BlockingStream:
            def __init__(self):
                self.sent = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.sent += 1
                if self.sent == 1:
                    return make_chunk(reasoning="部分思考")
                if self.sent == 2:
                    return make_chunk(content="部分")
                await asyncio.Event().wait()  # block until cancelled

        stream = BlockingStream()

        async def fake_stream_chat(model, messages):
            return stream

        monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)

        user_obj = await users_repo.get_by_id(db, uuid.UUID(auth_user.id))
        response = await chat_module.chat(
            ChatRequest(content="hi"), user=user_obj, session=db
        )
        iterator = response.body_iterator

        meta = await anext(iterator)
        conv_id = json.loads(meta.split("data:", 1)[1])["conversation"]["id"]
        assert "reasoning" in await anext(iterator)
        assert "delta" in await anext(iterator)

        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0.1)
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending

        rows = await _messages(db, conv_id)
        assert [m.role for m in rows] == ["user", "assistant"]
        assert rows[1].content == "部分"
        assert rows[1].reasoning == "部分思考"
