import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, cast

import redis as redis_lib
import redis.asyncio as aioredis

from ..core.config import settings
from ..core.db import SessionLocal
from ..core.errors import ServiceError
from ..core.metrics import COMPRESSION_DURATION, COMPRESSION_TOTAL
from ..core.redis import redis
from ..repositories import conversations as conversations_repo
from . import compression

logger = logging.getLogger("novels.jobs")

STREAM = "novels:jobs:compression"
GROUP = "compression-workers"
JOB_TTL = 3600
WAIT_TIMEOUT = 900
RECLAIM_IDLE_MS = 300_000
RECLAIM_INTERVAL_S = 60

consumer_redis = aioredis.from_url(
    settings.redis_url,
    decode_responses=True,
    protocol=2,
    socket_timeout=None,
    socket_keepalive=True,
    health_check_interval=30,
)


def consumer_name() -> str:
    return f"{os.getenv('HOSTNAME', 'host')}-{os.getpid()}"


async def ensure_group() -> None:
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except Exception as e:
        if "BUSYGROUP" not in str(e):
            raise


async def enqueue(
    conversation_id: str,
    user_id: str,
    kind: str,
    keep_tokens: int | None = None,
) -> tuple[str, bool]:
    job_id = uuid.uuid4().hex[:16]
    got = await redis.set(
        f"novels:convjob:{conversation_id}", job_id, nx=True, ex=JOB_TTL
    )
    if not got:
        existing = cast(
            str | None, await redis.get(f"novels:convjob:{conversation_id}")
        )
        return (existing or job_id), False
    payload = {
        "job_id": job_id,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "kind": kind,
        "keep_tokens": keep_tokens,
    }
    await redis.hset(
        f"novels:job:{job_id}",
        mapping={
            "state": "queued",
            "payload": json.dumps(payload, ensure_ascii=False),
            "created_at": int(time.time()),
        },
    )
    await redis.expire(f"novels:job:{job_id}", JOB_TTL)
    await redis.xadd(
        STREAM,
        {"data": json.dumps(payload, ensure_ascii=False)},
        maxlen=1000,
        approximate=True,
    )
    logger.info("job enqueued id=%s conv=%s kind=%s", job_id, conversation_id, kind)
    return job_id, True


async def job_state(job_id: str) -> dict:
    return await redis.hgetall(f"novels:job:{job_id}")


async def wait_for_job(job_id: str, timeout: int = WAIT_TIMEOUT) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        data = await job_state(job_id)
        state = data.get("state")
        if state in ("done", "failed", "skipped"):
            return data
        if time.monotonic() > deadline:
            return {**data, "state": "timeout"}
        await asyncio.sleep(0.5)


async def enqueue_and_wait(
    session, conv, user_id: str, kind: str, keep_tokens=None
) -> dict:
    job_id, queued = await enqueue(str(conv.id), user_id, kind, keep_tokens)
    if not queued:
        logger.info("joined_compression_job conv=%s job=%s", conv.id, job_id)
    data = await wait_for_job(job_id)
    state = data.get("state")
    if state == "failed":
        raise ServiceError(f"上下文压缩失败：{data.get('message', '未知错误')}", 502)
    if state == "timeout":
        raise ServiceError("上下文压缩超时，请稍后重试", 504)
    return data


async def _set_state(job_id: str, state: str, **fields) -> None:
    mapping: dict[str, Any] = {"state": state, "updated_at": int(time.time())}
    mapping.update({k: str(v) for k, v in fields.items()})
    await redis.hset(f"novels:job:{job_id}", mapping=cast(Any, mapping))
    await redis.expire(f"novels:job:{job_id}", JOB_TTL)


async def _process(entry_id: str, raw: str) -> None:
    payload = json.loads(raw)
    job_id = payload["job_id"]
    conv_id = payload["conversation_id"]
    kind = payload["kind"]
    started = time.monotonic()
    await _set_state(job_id, "running")
    try:
        async with SessionLocal() as s:
            conv = await conversations_repo.get_by_id(s, uuid.UUID(conv_id))
            if conv is None:
                await _set_state(job_id, "failed", message="会话不存在")
                COMPRESSION_TOTAL.labels(kind=kind, status="failed").inc()
                return
            result = await compression.compress_conversation(
                s,
                conv,
                payload["user_id"],
                kind,
                payload.get("keep_tokens"),
                allow_skip=(kind == "auto"),
            )
        status = "skipped" if result.get("skipped") else "done"
        await _set_state(job_id, status, result=json.dumps(result, ensure_ascii=False))
        COMPRESSION_TOTAL.labels(kind=kind, status=status).inc()
        COMPRESSION_DURATION.labels(kind=kind).observe(time.monotonic() - started)
    except Exception as e:
        message = str(getattr(e, "message", None) or getattr(e, "detail", e))
        logger.exception("job failed id=%s conv=%s", job_id, conv_id)
        await _set_state(job_id, "failed", message=message)
        COMPRESSION_TOTAL.labels(kind=kind, status="failed").inc()
    finally:
        await redis.delete(f"novels:convjob:{conv_id}")


async def _reclaim_stale(name: str) -> None:
    try:
        # Redis 5 的 XPENDING 不支持 IDLE 过滤，空闲判定交给 XCLAIM 的 min-idle-time
        pending = await consumer_redis.xpending_range(
            STREAM, GROUP, min="-", max="+", count=10
        )
    except Exception:
        logger.warning("xpending failed during reclaim")
        return
    for entry in pending:
        message_id = entry.get("message_id")
        if not message_id:
            continue
        try:
            claimed = cast(
                Any,
                await consumer_redis.xclaim(
                    STREAM,
                    GROUP,
                    name,
                    min_idle_time=RECLAIM_IDLE_MS,
                    message_ids=[message_id],
                ),
            )
        except Exception:
            logger.warning("xclaim failed for %s", message_id)
            continue
        handled = False
        for entry_id, fields in claimed:
            if entry_id is None:
                continue
            handled = True
            if fields:
                logger.warning("reclaiming stale job %s", entry_id)
                try:
                    await _process(entry_id, fields.get("data", "{}"))
                finally:
                    await consumer_redis.xack(STREAM, GROUP, entry_id)
                    await consumer_redis.xdel(STREAM, entry_id)
            else:
                await consumer_redis.xack(STREAM, GROUP, entry_id)
        if not handled:
            # Redis 5 对已删除消息的 XCLAIM 返回空条目且不从 PEL 移除，按原 id 清理
            await consumer_redis.xack(STREAM, GROUP, message_id)


async def consumer_loop(stop_event: asyncio.Event) -> None:
    await ensure_group()
    name = consumer_name()
    logger.info("compression consumer started name=%s", name)
    last_reclaim = 0.0
    while not stop_event.is_set():
        try:
            if time.monotonic() - last_reclaim > RECLAIM_INTERVAL_S:
                last_reclaim = time.monotonic()
                await _reclaim_stale(name)
            resp = cast(
                Any,
                await consumer_redis.xreadgroup(
                    GROUP, name, {STREAM: ">"}, count=1, block=3000
                ),
            )
            if not resp:
                continue
            _, entries = resp[0]
            for entry_id, fields in entries:
                raw = fields.get("data", "{}")
                try:
                    await _process(entry_id, raw)
                finally:
                    await consumer_redis.xack(STREAM, GROUP, entry_id)
                    await consumer_redis.xdel(STREAM, entry_id)
        except asyncio.CancelledError:
            break
        except (
            redis_lib.exceptions.TimeoutError,
            redis_lib.exceptions.ConnectionError,
        ):
            logger.warning("consumer redis idle/connection issue, retrying")
            await asyncio.sleep(0.5)
        except Exception:
            logger.exception("consumer loop error")
            await asyncio.sleep(1)
    logger.info("compression consumer stopped name=%s", name)
