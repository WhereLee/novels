"""Application lifespan: startup probes + worker task, then clean shutdown."""

from __future__ import annotations

import asyncio


async def test_lifespan_starts_and_stops_cleanly(client):
    from app.core.db import engine
    from app.core.redis import redis
    from app.main import app, lifespan

    async with lifespan(app):
        assert await redis.ping() is True
        # the background compression consumer must be alive
        running = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        assert running, "lifespan should spawn the consumer task"
        assert (await client.get("/api/health")).json()["ok"] is True

    # after shutdown the client must transparently reconnect
    assert await redis.ping() is True
    health = await client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True
    assert engine.pool.checkedout() == 0
