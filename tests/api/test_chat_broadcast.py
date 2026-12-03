"""v2 real-time chain: chat broadcast events, batching, cancel/error/empty paths.

These tests pin the cross-tab contract implemented in ``app/api/routers/chat.py``:

    chat.started -> chat.delta* (batched, volatile) -> chat.completed
                 -> conversation.updated

``chat.completed.message`` is the authoritative snapshot and must equal the row
persisted in the database.  The local SSE response is *not* polluted by the
broadcast events.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

import pytest
from fake_llm import FakeStream, make_chunk, make_usage
from sqlalchemy import select

from app.models import Message
from app.schemas.serializers import msg_dict
from app.services import event_bus


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        data_lines = [
            line[5:].strip() for line in block.splitlines() if line.startswith("data:")
        ]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


def types_of(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


def only_chat_events(events: list[dict]) -> list[dict]:
    """Generation-scoped broadcasts only (``conversation.created`` may lead)."""
    return [e for e in events if e["type"].startswith("chat.")]


def parse_sse_block(block: str) -> dict:
    return json.loads(block.split("data:", 1)[1].strip())


@pytest.fixture
def bus_events(monkeypatch) -> list[dict]:
    """Record every event_bus.publish call while still publishing for real."""
    recorded: list[dict] = []
    real_publish = event_bus.publish

    async def record(user_id: str, event: dict) -> None:
        recorded.append({"user_id": user_id, **event})
        await real_publish(user_id, event)

    monkeypatch.setattr(event_bus, "publish", record)
    return recorded


async def _assistant_rows(db, conv_id) -> list[Message]:
    rows = await db.scalars(
        select(Message)
        .where(Message.conversation_id == uuid.UUID(str(conv_id)))
        .order_by(Message.id)
    )
    return list(rows)


class TestChatBroadcastHappyPath:
    async def test_started_batched_deltas_completed_then_conversation_updated(
        self, auth_user, fake_llm, bus_events, conversation_factory, db
    ):
        conv = await conversation_factory(auth_user)
        pieces = [f"片{i:02d}" for i in range(20)]
        fake_llm.use(chunks=[make_chunk(content=p) for p in pieces])
        full = "".join(pieces)

        resp = await auth_user.client.post(
            "/api/chat", json={"conversation_id": str(conv.id), "content": "开始"}
        )
        assert resp.status_code == 200
        sse = parse_sse(resp.text)

        # --- local SSE response is untouched by the broadcast ------------------
        assert types_of(sse) == ["meta"] + ["delta"] * 20 + ["done"]
        assert not any(t.startswith("chat.") for t in types_of(sse))
        assert sse[-1]["type"] == "done"

        # --- meta carries the generation id ------------------------------------
        gid = sse[0]["generation_id"]
        assert isinstance(gid, str) and len(gid) == 32
        int(gid, 16)  # hex uuid4

        # --- broadcast order ---------------------------------------------------
        assert types_of(bus_events)[0] == "chat.started"
        assert types_of(bus_events)[-2:] == ["chat.completed", "conversation.updated"]
        middle = types_of(bus_events)[1:-2]
        assert middle and set(middle) == {"chat.delta"}

        started = bus_events[0]
        assert started["conversation_id"] == str(conv.id)
        assert started["generation_id"] == gid
        assert started["user_id"] == auth_user.id

        # --- deltas are batched (fewer publishes than chunks) and lossless -----
        deltas = [e for e in bus_events if e["type"] == "chat.delta"]
        assert 1 <= len(deltas) < len(pieces), "150ms batching must coalesce chunks"
        assert "".join(d["text"] for d in deltas) == full
        for d in deltas:
            assert d["generation_id"] == gid
            assert d["conversation_id"] == str(conv.id)
            assert d["user_id"] == auth_user.id

        # --- completed carries the authoritative persisted snapshot ------------
        completed = next(e for e in bus_events if e["type"] == "chat.completed")
        assert completed["generation_id"] == gid
        assert completed["conversation_id"] == str(conv.id)

        rows = await _assistant_rows(db, conv.id)
        assert [(m.role, m.content) for m in rows] == [
            ("user", "开始"),
            ("assistant", full),
        ]
        persisted = rows[-1]
        assert completed["message"] == msg_dict(persisted)
        assert completed["message"]["id"] == sse[-1]["message_id"]
        assert completed["message"]["content"] == full
        # the stubbed stream carried content only: nothing is fabricated
        assert completed["message"]["reasoning"] is None
        assert (
            completed["message"]["tokens_in"],
            completed["message"]["tokens_out"],
        ) == (11, 22)

        # --- conversation.updated is last and reflects the fresh snapshot ------
        updated = bus_events[-1]
        assert updated["conversation"]["id"] == str(conv.id)
        assert updated["conversation"]["context_tokens"] == 33
        assert updated["user_id"] == auth_user.id

    async def test_delta_batch_preserves_tail_chunk(
        self, auth_user, monkeypatch, bus_events, conversation_factory
    ):
        """A chunk arriving <150ms after the last flush must still be broadcast
        by the forced flush that runs before ``chat.completed``."""
        from app.services import llm

        class PacedStream:
            def __init__(self, frames: list[tuple[float, str]]):
                self.frames = frames
                self.index = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.index >= len(self.frames):
                    raise StopAsyncIteration
                delay, text = self.frames[self.index]
                self.index += 1
                if delay:
                    await asyncio.sleep(delay)
                return make_chunk(content=text)

        async def fake_stream_chat(model, messages):
            # 甲 and 乙 coalesce once the 200ms pause is exceeded; 丙 arrives
            # right after that flush and can only leave through the tail flush.
            return PacedStream([(0.0, "甲"), (0.2, "乙"), (0.0, "丙")])

        monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)
        conv = await conversation_factory(auth_user)

        resp = await auth_user.client.post(
            "/api/chat", json={"conversation_id": str(conv.id), "content": "hi"}
        )
        assert resp.status_code == 200

        deltas = [e for e in bus_events if e["type"] == "chat.delta"]
        assert [d["text"] for d in deltas] == ["甲乙", "丙"]
        assert "".join(d["text"] for d in deltas) == "甲乙丙"
        completed = next(e for e in bus_events if e["type"] == "chat.completed")
        assert completed["message"]["content"] == "甲乙丙"
        assert bus_events.index(completed) > max(
            i for i, e in enumerate(bus_events) if e["type"] == "chat.delta"
        )


class TestChatBroadcastCancelled:
    async def test_disconnect_broadcasts_cancelled_and_keeps_partial(
        self, auth_user, db, monkeypatch, bus_events
    ):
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

        async def fake_stream_chat(model, messages):
            return BlockingStream()

        monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)

        user_obj = await users_repo.get_by_id(db, uuid.UUID(auth_user.id))
        response = await chat_module.chat(
            ChatRequest(content="hi"), user=user_obj, session=db
        )
        iterator = response.body_iterator

        meta = parse_sse_block(await anext(iterator))
        assert types_of([meta]) == ["meta"]
        assert "reasoning" in await anext(iterator)
        assert "delta" in await anext(iterator)

        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0.1)
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending
        await iterator.aclose()

        conv_id = meta["conversation"]["id"]

        # partial content is persisted before the broadcast, so other tabs can
        # simply refresh on chat.cancelled
        rows = await _assistant_rows(db, conv_id)
        assert [(m.role, m.content) for m in rows] == [
            ("user", "hi"),
            ("assistant", "部分"),
        ]
        assert rows[-1].reasoning == "部分思考"

        # the conversation is created inline, so conversation.created leads;
        # the generation-scoped chain itself is exactly started -> cancelled
        assert types_of(bus_events) == [
            "conversation.created",
            "chat.started",
            "chat.cancelled",
        ]
        scoped = only_chat_events(bus_events)
        cancelled = scoped[-1]
        assert cancelled["reason"] == "cancelled"
        assert cancelled["conversation_id"] == conv_id
        assert cancelled["generation_id"] == meta["generation_id"]
        assert "message" not in cancelled, (
            "cancelled must not claim to be authoritative; "
            "clients refresh to obtain the partial snapshot"
        )
        # no volatile delta was flushed before the abort taken 100ms in
        for d in (e for e in scoped if e["type"] == "chat.delta"):
            assert "部分".startswith(d["text"])
        assert not any(e["type"] == "chat.completed" for e in bus_events)

    async def test_upstream_error_broadcasts_cancelled_reason_error(
        self, auth_user, fake_llm, bus_events, db
    ):
        fake_llm.use(error=RuntimeError("upstream boom"), error_after=1)

        resp = await auth_user.client.post("/api/chat", json={"content": "hi"})
        assert resp.status_code == 200
        sse = parse_sse(resp.text)
        assert types_of(sse) == ["meta", "reasoning", "error"]
        assert "upstream boom" in sse[-1]["message"]

        conv_id = sse[0]["conversation"]["id"]
        scoped = only_chat_events(bus_events)
        assert types_of(scoped) == ["chat.started", "chat.cancelled"]
        cancelled = scoped[-1]
        assert cancelled["reason"] == "error"
        assert cancelled["conversation_id"] == conv_id
        assert cancelled["generation_id"] == sse[0]["generation_id"]

        # partial reasoning-only reply is still persisted
        rows = await _assistant_rows(db, conv_id)
        assert [(m.role, m.content) for m in rows] == [
            ("user", "hi"),
            ("assistant", ""),
        ]
        assert rows[-1].reasoning == "先想一想"

    async def test_error_before_first_chunk_still_broadcasts_cancelled(
        self, auth_user, fake_llm, bus_events, db
    ):
        fake_llm.use(
            chunks=[], with_usage=False, error=RuntimeError("boom"), error_after=0
        )

        sse = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert types_of(sse) == ["meta", "error"]
        scoped = only_chat_events(bus_events)
        assert types_of(scoped) == ["chat.started", "chat.cancelled"]
        assert scoped[-1]["reason"] == "error"
        assert scoped[-1]["generation_id"] == sse[0]["generation_id"]
        rows = await _assistant_rows(db, sse[0]["conversation"]["id"])
        assert [m.role for m in rows] == ["user"]

    async def test_empty_completion_broadcasts_cancelled_reason_empty(
        self, auth_user, fake_llm, bus_events, db
    ):
        fake_llm.use(chunks=[], with_usage=True)

        sse = parse_sse(
            (await auth_user.client.post("/api/chat", json={"content": "hi"})).text
        )
        assert types_of(sse) == ["meta", "error"]
        assert "没有返回内容" in sse[-1]["message"]

        scoped = only_chat_events(bus_events)
        assert types_of(scoped) == ["chat.started", "chat.cancelled"]
        cancelled = scoped[-1]
        assert cancelled["reason"] == "empty"
        assert cancelled["generation_id"] == sse[0]["generation_id"]
        assert cancelled["conversation_id"] == sse[0]["conversation"]["id"]

        rows = await _assistant_rows(db, sse[0]["conversation"]["id"])
        assert [m.role for m in rows] == ["user"]


class TestConcurrentGenerations:
    async def test_two_generations_on_one_conversation_stay_isolated(
        self, auth_user, bus_events, conversation_factory, db, monkeypatch
    ):
        """Two tabs generating into the same conversation must not cross-talk:
        each generation id owns its own delta stream and authoritative snapshot."""
        from app.services import llm

        conv = await conversation_factory(auth_user)
        texts = iter(["并行甲甲甲", "并行乙乙乙"])

        async def fake_stream_chat(model, messages):
            text = next(texts)
            frames = [make_chunk(content=ch) for ch in text]
            frames.append(make_chunk(usage=make_usage(3, 4)))
            return FakeStream(frames)

        monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)

        first, second = await asyncio.gather(
            auth_user.client.post(
                "/api/chat", json={"conversation_id": str(conv.id), "content": "A"}
            ),
            auth_user.client.post(
                "/api/chat", json={"conversation_id": str(conv.id), "content": "B"}
            ),
        )
        assert (first.status_code, second.status_code) == (200, 200)

        metas = [parse_sse(r.text)[0] for r in (first, second)]
        gids = {m["generation_id"] for m in metas}
        assert len(gids) == 2

        # conversation.updated carries no generation_id, only count chat.* events
        chat_events = [e for e in bus_events if e["type"].startswith("chat.")]
        per_gen: dict[str, list[dict]] = {}
        for ev in chat_events:
            per_gen.setdefault(ev["generation_id"], []).append(ev)

        joined: set[str] = set()
        completed_contents: set[str] = set()
        for gid, events in per_gen.items():
            assert types_of(events)[0] == "chat.started"
            assert types_of(events)[-1] == "chat.completed"
            deltas = [e for e in events if e["type"] == "chat.delta"]
            text = "".join(d["text"] for d in deltas)
            completed = events[-1]
            assert completed["message"]["content"] == text
            joined.add(text)
            completed_contents.add(completed["message"]["content"])
            # no event of one generation references the other's payload
            assert all(e["generation_id"] == gid for e in events)

        assert joined == {"并行甲甲甲", "并行乙乙乙"}
        assert completed_contents == joined

        rows = await _assistant_rows(db, conv.id)
        assistant_contents = [m.content for m in rows if m.role == "assistant"]
        assert sorted(assistant_contents) == sorted(joined)
        completed_ids = {
            e["message"]["id"] for e in bus_events if e["type"] == "chat.completed"
        }
        assert completed_ids == {m.id for m in rows if m.role == "assistant"}


class TestBroadcastFailureModes:
    async def test_success_persist_failure_emits_no_completed_or_cancelled(
        self, auth_user, fake_llm, bus_events, db, monkeypatch
    ):
        """Documents the current gap: if the authoritative persist raises on the
        success path the generator propagates the error instead of broadcasting
        chat.cancelled, so remote tabs can stay in "generating" forever."""
        from app.api.routers import chat as chat_module

        real_add = chat_module.messages_repo.add

        async def flaky_add(session, message):
            if message.role == "assistant":
                raise RuntimeError("db down")
            return await real_add(session, message)

        monkeypatch.setattr(chat_module.messages_repo, "add", flaky_add)
        fake_llm.use()

        with pytest.raises(RuntimeError, match="db down"):
            await auth_user.client.post("/api/chat", json={"content": "hi"})

        assert not any(e["type"] == "chat.completed" for e in bus_events)
        assert not any(e["type"] == "chat.cancelled" for e in bus_events)


class TestLocalSseContractUnchanged:
    async def test_frame_format_meta_and_done_shapes(
        self, auth_user, fake_llm, bus_events, conversation_factory
    ):
        conv = await conversation_factory(auth_user)
        resp = await auth_user.client.post(
            "/api/chat", json={"conversation_id": str(conv.id), "content": "hi"}
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"

        blocks = [b for b in resp.text.split("\n\n") if b.strip()]
        assert all(b.startswith("data: ") for b in blocks), "no named events/ids"
        assert "event:" not in resp.text

        sse = parse_sse(resp.text)
        assert types_of(sse) == ["meta", "reasoning", "delta", "delta", "done"]

        assert set(sse[0]) == {
            "type",
            "conversation",
            "user_message_id",
            "generation_id",
        }
        assert set(sse[0]["conversation"]) == {
            "id",
            "title",
            "model",
            "created_at",
            "updated_at",
            "summary_until_id",
            "summary_from_offset",
            "context_tokens",
            "auto_compress",
            "context_limit",
        }
        assert set(sse[-1]) == {"type", "message_id", "tokens_in", "tokens_out"}
        # broadcast-only events must never leak into the response stream
        assert not any(t.startswith("chat.") for t in types_of(sse))
