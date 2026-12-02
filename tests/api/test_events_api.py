"""SSE event stream: auth gate, real-time delivery and cancellation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.api.routers import events as events_router
from app.services import event_bus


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


async def test_events_require_login(client):
    resp = await client.get("/api/events")
    assert resp.status_code == 401


async def test_connected_banner_then_realtime_event(auth_user):
    response = await events_router.event_stream(_request(), user=_user(auth_user))
    assert response.media_type == "text/event-stream"

    iterator = response.body_iterator
    try:
        banner = await asyncio.wait_for(anext(iterator), 5)
        assert banner == ": connected\n\n"

        async def publish_soon():
            await asyncio.sleep(0.2)
            await event_bus.publish(auth_user.id, {"type": "hello", "n": 1})

        task = asyncio.create_task(publish_soon())
        try:
            async with asyncio.timeout(5):
                chunk = await anext(iterator)
        finally:
            await task

        assert chunk.startswith("id: ")
        payload = json.loads(chunk.split("data:", 1)[1].strip())
        assert payload == {"type": "hello", "n": 1}
    finally:
        await iterator.aclose()


async def test_stream_can_be_cancelled(auth_user):
    response = await events_router.event_stream(_request(), user=_user(auth_user))
    iterator = response.body_iterator
    await asyncio.wait_for(anext(iterator), 5)

    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0.1)
    pending.cancel()
    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
        await pending

    await iterator.aclose()


async def test_last_event_id_header_replays_existing_events(auth_user):
    await event_bus.publish(auth_user.id, {"type": "old", "n": 7})
    request = _request(headers=[(b"last-event-id", b"0")])

    response = await events_router.event_stream(request, user=_user(auth_user))
    iterator = response.body_iterator
    try:
        await asyncio.wait_for(anext(iterator), 5)  # banner
        async with asyncio.timeout(5):
            chunk = await anext(iterator)
        payload = json.loads(chunk.split("data:", 1)[1].strip())
        assert payload == {"type": "old", "n": 7}
    finally:
        await iterator.aclose()


async def test_events_are_isolated_per_user(auth_user, make_user):
    other = await make_user()
    await event_bus.publish(other.id, {"type": "secret"})

    request = _request(headers=[(b"last-event-id", b"0")])
    response = await events_router.event_stream(request, user=_user(auth_user))
    iterator = response.body_iterator
    try:
        await asyncio.wait_for(anext(iterator), 5)  # banner
        # own stream is empty -> next read blocks; ensure no foreign event leaks
        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0.3)
        assert not pending.done(), "foreign event must not be delivered"
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending
    finally:
        await iterator.aclose()


@pytest.mark.parametrize("path", ["/api/events"])
async def test_no_events_leak_after_disconnect(auth_user, path):
    response = await events_router.event_stream(_request(), user=_user(auth_user))
    iterator = response.body_iterator
    await asyncio.wait_for(anext(iterator), 5)
    await iterator.aclose()

    await event_bus.publish(auth_user.id, {"type": "late"})
    entries = await event_bus.read(auth_user.id, "0", block_ms=10)
    assert [ev["type"] for _, ev in entries] == ["late"]


async def test_ping_written_when_no_events(auth_user, monkeypatch):
    async def empty(user_id, cursor, block_ms=15000):
        return []

    monkeypatch.setattr(event_bus, "read", empty)
    response = await events_router.event_stream(_request(), user=_user(auth_user))
    iterator = response.body_iterator
    try:
        banner = await asyncio.wait_for(anext(iterator), 5)
        assert banner == ": connected\n\n"
        ping = await asyncio.wait_for(anext(iterator), 5)
        assert ping == ": ping\n\n"
    finally:
        await iterator.aclose()


async def test_redis_errors_trigger_retry_frame(auth_user, monkeypatch):
    import redis as redis_lib

    calls = {"n": 0}

    async def flaky(user_id, cursor, block_ms=15000):
        calls["n"] += 1
        if calls["n"] == 1:
            raise redis_lib.exceptions.ConnectionError("gone")
        return []

    monkeypatch.setattr(event_bus, "read", flaky)
    response = await events_router.event_stream(_request(), user=_user(auth_user))
    iterator = response.body_iterator
    try:
        assert await asyncio.wait_for(anext(iterator), 5) == ": connected\n\n"
        retry = await asyncio.wait_for(anext(iterator), 5)
        assert retry == ": retry\n\n"
        ping = await asyncio.wait_for(anext(iterator), 5)
        assert ping == ": ping\n\n"
    finally:
        await iterator.aclose()
