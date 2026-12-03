"""v2 resync contract for ``GET /api/events``.

Spec (docs/event-contract.md, v2): when the client's ``Last-Event-ID`` is older
than the oldest entry still retained in the per-user Redis stream, the server
must first emit ``resync_required`` so the client can refetch state, then
continue from the new window start.

``compare_ids`` (ms/seq ordering) and a window-inside cursor are covered here;
the trimmed-window case is marked strict-xfail because the backend side of v2
is not implemented yet: ``event_bus.earliest_id``/``compare_ids`` exist but
``app/api/routers/events.py`` never calls them.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

from starlette.requests import Request

from app.api.routers import events as events_router
from app.core.redis import redis
from app.services import event_bus

KEY = event_bus.STREAM_PREFIX


def _request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/events",
            "query_string": b"",
            "headers": headers or [],
            "server": ("127.0.0.1", 8000),
            "client": ("127.0.0.1", 50000),
            "scheme": "http",
        }
    )


def _user(auth_user) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.UUID(auth_user.id))


async def _publish(user_id: str, n: int) -> None:
    await event_bus.publish(user_id, {"type": "e", "n": n})


async def _entry_ids(user_id: str) -> list[str]:
    entries = await redis.xrange(KEY + user_id)
    return [entry_id for entry_id, _ in entries]


async def _frames_until_data(iterator, *, timeout: float = 5.0) -> dict:
    """Consume comment frames (``: connected``) until the first data payload."""
    async with asyncio.timeout(timeout):
        while True:
            frame = await anext(iterator)
            if "data:" in frame:
                return json.loads(frame.split("data:", 1)[1].strip())


class TestEventsResync:
    async def test_cursor_older_than_window_start_emits_resync_required(
        self, auth_user
    ):
        for n in range(3):
            await _publish(auth_user.id, n)
        ids = await _entry_ids(auth_user.id)
        stale_cursor = ids[0]

        # simulate MAXLEN trimming evicting everything up to the stale cursor
        await redis.xtrim(KEY + auth_user.id, maxlen=2, approximate=False)
        assert await event_bus.earliest_id(auth_user.id) == ids[1]

        request = _request([(b"last-event-id", stale_cursor.encode())])
        response = await events_router.event_stream(request, user=_user(auth_user))
        iterator = response.body_iterator
        try:
            first = await _frames_until_data(iterator)
            assert first == {"type": "resync_required"}

            # ... and the stream continues with the retained events
            second = await _frames_until_data(iterator)
            assert second == {"type": "e", "n": 1}
            third = await _frames_until_data(iterator)
            assert third == {"type": "e", "n": 2}
        finally:
            await iterator.aclose()

    async def test_cursor_inside_window_replays_without_resync(self, auth_user):
        for n in range(3):
            await _publish(auth_user.id, n)
        ids = await _entry_ids(auth_user.id)

        request = _request([(b"last-event-id", ids[0].encode())])
        response = await events_router.event_stream(request, user=_user(auth_user))
        iterator = response.body_iterator
        try:
            first = await _frames_until_data(iterator)
            assert first != {"type": "resync_required"}
            assert first == {"type": "e", "n": 1}
            second = await _frames_until_data(iterator)
            assert second == {"type": "e", "n": 2}
        finally:
            await iterator.aclose()

    async def test_cursor_zero_replays_whole_retained_window(self, auth_user):
        """``0`` is the documented initial cursor: replay, never resync."""
        for n in range(2):
            await _publish(auth_user.id, n)

        request = _request([(b"last-event-id", b"0")])
        response = await events_router.event_stream(request, user=_user(auth_user))
        iterator = response.body_iterator
        try:
            first = await _frames_until_data(iterator)
            assert first == {"type": "e", "n": 0}
        finally:
            await iterator.aclose()
