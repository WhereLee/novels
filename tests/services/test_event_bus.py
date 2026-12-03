"""Tests for the Redis-Streams event bus."""

from __future__ import annotations

import json
import uuid

import pytest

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


class TestEarliestId:
    async def test_unknown_stream_returns_none(self):
        assert await event_bus.earliest_id(str(uuid.uuid4())) is None

    async def test_returns_id_of_first_retained_entry(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "first"})
        await event_bus.publish(user_id, {"type": "second"})

        entries = await redis.xrange(event_bus.STREAM_PREFIX + user_id)
        assert await event_bus.earliest_id(user_id) == entries[0][0]

    async def test_tracks_window_start_after_trim(self):
        user_id = str(uuid.uuid4())
        for n in range(4):
            await event_bus.publish(user_id, {"type": "e", "n": n})
        key = event_bus.STREAM_PREFIX + user_id
        before = await redis.xrange(key)

        # exact trim: what remains is a matter of the read window, not of the
        # ids that publish/xadd happened to mint inside one millisecond
        await redis.xtrim(key, maxlen=2, approximate=False)
        after = await redis.xrange(key)
        assert [entry_id for entry_id, _ in after] == [
            entry_id for entry_id, _ in before[2:]
        ]

        earliest = await event_bus.earliest_id(user_id)
        assert earliest == after[0][0]
        # a cursor at either trimmed entry is provably before the window start
        assert event_bus.compare_ids(before[0][0], earliest) < 0
        assert event_bus.compare_ids(before[1][0], earliest) < 0

    async def test_returns_none_when_stream_emptied(self):
        user_id = str(uuid.uuid4())
        await event_bus.publish(user_id, {"type": "e"})
        await redis.delete(event_bus.STREAM_PREFIX + user_id)
        assert await event_bus.earliest_id(user_id) is None


class TestCompareIds:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            # identical full ids
            ("1700000000000-0", "1700000000000-0", 0),
            ("1700000000000-5", "1700000000000-5", 0),
            # sequence ordering inside the same millisecond
            ("1700000000000-1", "1700000000000-0", 1),
            ("1700000000000-0", "1700000000000-1", -1),
            # millisecond ordering dominates sequence
            ("1700000000001-0", "1700000000000-9", 1),
            ("1700000000000-9", "1700000000001-0", -1),
            # abbreviated ms-only ids default their sequence to 0
            ("1700000000000", "1700000000000-0", 0),
            ("1700000000000", "1699999999999-999", 1),
            ("0", "0-0", 0),
            ("1", "0-999", 1),
            ("0-1", "1", -1),
            # multi-digit sequence numbers are compared numerically, not as str
            ("1700000000000-10", "1700000000000-9", 1),
            ("1700000000000-9", "1700000000000-10", -1),
            # very large (uint64-ish) components stay exact
            (
                "18446744073709551615-0",
                "18446744073709551614-18446744073709551615",
                1,
            ),
        ],
    )
    def test_ordering(self, a: str, b: str, expected: int):
        assert event_bus.compare_ids(a, b) == expected
        assert event_bus.compare_ids(b, a) == -expected

    async def test_is_consistent_with_redis_delivery_order(self):
        """A cursor older than the window start must compare below it, so the
        resync decision can rely on ``compare_ids`` alone."""
        user_id = str(uuid.uuid4())
        for n in range(3):
            await event_bus.publish(user_id, {"type": "e", "n": n})
        entries = await redis.xrange(event_bus.STREAM_PREFIX + user_id)
        ids = [entry_id for entry_id, _ in entries]

        assert event_bus.compare_ids(ids[0], ids[1]) < 0
        assert event_bus.compare_ids(ids[1], ids[2]) < 0
        assert event_bus.compare_ids(ids[0], ids[2]) < 0
        assert event_bus.compare_ids(ids[2], ids[0]) > 0
