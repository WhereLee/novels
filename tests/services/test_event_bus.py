"""Tests for the Redis-Streams event bus."""

from __future__ import annotations

import json
import uuid

from app.core.redis import redis
from app.services import event_bus


async def _stream_len(user_id: str) -> int:
    return int(await redis.xlen(event_bus.STREAM_PREFIX + user_id))


class TestPublish:
    async def test_publish_appends_to_user_stream(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "x", "value": 1})

        assert await _stream_len(user_id) == 1
        entries = await redis.xrange(event_bus.STREAM_PREFIX + user_id)
        raw = entries[0][1]
        assert raw["type"] == "x"
        assert json.loads(raw["data"]) == {"type": "x", "value": 1}

    async def test_streams_are_per_user(self):
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        await event_bus.publish(a, {"type": "a"})
        await event_bus.publish(b, {"type": "b"})
        assert await _stream_len(a) == 1
        assert await _stream_len(b) == 1

    async def test_unicode_payload_roundtrip(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "msg", "text": "中文内容"})
        entries = await event_bus.read(user_id, "0", block_ms=10)
        assert entries[0][1]["text"] == "中文内容"


class TestRead:
    async def test_read_from_zero_returns_all_in_order(self):
        user_id = str(uuid.uuid4())
        for i in range(3):
            await event_bus.publish(user_id, {"type": "e", "n": i})

        entries = await event_bus.read(user_id, "0", block_ms=10)
        assert [ev["n"] for _, ev in entries] == [0, 1, 2]
        assert all(entry_id.count("-") == 1 for entry_id, _ in entries)

    async def test_read_with_cursor_only_returns_newer(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "e", "n": 1})
        first = await event_bus.read(user_id, "0", block_ms=10)
        cursor = first[-1][0]

        await event_bus.publish(user_id, {"type": "e", "n": 2})
        newer = await event_bus.read(user_id, cursor, block_ms=10)
        assert [ev["n"] for _, ev in newer] == [2]

    async def test_read_returns_empty_on_timeout(self):
        assert await event_bus.read(str(uuid.uuid4()), "0", block_ms=10) == []

    async def test_cursor_at_end_returns_empty(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "e"})
        await event_bus.read(user_id, "0", block_ms=10)
        assert await event_bus.read(user_id, "$", block_ms=10) == []

    async def test_malformed_entries_are_skipped(self):
        user_id = str(uuid.uuid4())
        key = event_bus.STREAM_PREFIX + user_id
        await redis.xadd(key, {"type": "broken"})  # no "data" field
        await redis.xadd(key, {"type": "broken", "data": "{not json"})
        await event_bus.publish(user_id, {"type": "good", "ok": True})

        entries = await event_bus.read(user_id, "0", block_ms=10)
        assert [ev.get("type") for _, ev in entries] == ["good"]
