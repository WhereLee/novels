"""Service-level tests for the Redis Streams compression job queue."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

import pytest
from helpers import create_conversation, create_user
from sqlalchemy import inspect as sa_inspect

from app.core.errors import ServiceError
from app.services import jobs

PAYLOAD_KEYS = {"job_id", "conversation_id", "user_id", "kind", "keep_tokens"}


@pytest.fixture
def compress_spy(monkeypatch):
    state = {"result": {"until_message_id": 1, "summary_tokens": 5, "fold_count": 2}}
    state["error"] = None
    calls: list[dict] = []

    async def fake_compress(
        session, conv, user_id, kind, keep_tokens=None, allow_skip=False
    ):
        calls.append(
            {
                "conversation_id": str(conv.id),
                "user_id": user_id,
                "kind": kind,
                "keep_tokens": keep_tokens,
                "allow_skip": allow_skip,
            }
        )
        if state["error"] is not None:
            raise state["error"]
        return state["result"]

    monkeypatch.setattr(jobs.compression, "compress_conversation", fake_compress)
    return type("CompressSpy", (), {"calls": calls, "state": state})


async def _conv(db):
    user = await create_user(db)
    conv = await create_conversation(db, user.id)
    return user, conv


async def _stream_entries():
    return await jobs.redis.xrange(jobs.STREAM)


async def _pending_count() -> int:
    info = await jobs.consumer_redis.xpending(jobs.STREAM, jobs.GROUP)
    return int(info.get("pending", 0)) if isinstance(info, dict) else int(info[0])


class TestGroupAndEnqueue:
    async def test_busygroup_error_is_swallowed(self, monkeypatch):
        async def busy(name, group, *, id, mkstream):
            raise Exception("BUSYGROUP Consumer Group name already exists")

        monkeypatch.setattr(jobs.redis, "xgroup_create", busy)
        await jobs.ensure_group()

    async def test_unexpected_group_error_propagates(self, monkeypatch):
        async def broken(name, group, *, id, mkstream):
            raise RuntimeError("boom")

        monkeypatch.setattr(jobs.redis, "xgroup_create", broken)
        with pytest.raises(RuntimeError):
            await jobs.ensure_group()

    async def test_ensure_group_is_idempotent(self):
        await jobs.ensure_group()
        await jobs.ensure_group()
        groups = await jobs.redis.xinfo_groups(jobs.STREAM)
        assert [g["name"] for g in groups] == [jobs.GROUP]

    async def test_consumer_name_has_host_and_pid(self):
        name = jobs.consumer_name()
        assert "-" in name
        assert name.rsplit("-", 1)[-1].isdigit()


class TestEnqueue:
    async def test_enqueue_creates_job_state_and_stream_entry(self, db):
        user, conv = await _conv(db)
        job_id, queued = await jobs.enqueue(str(conv.id), str(user.id), "manual")

        assert queued is True
        assert len(job_id) == 16

        state = await jobs.job_state(job_id)
        assert state["state"] == "queued"
        payload = json.loads(state["payload"])
        assert set(payload) == PAYLOAD_KEYS
        assert payload["job_id"] == job_id
        assert payload["conversation_id"] == str(conv.id)
        assert payload["user_id"] == str(user.id)
        assert payload["kind"] == "manual"
        assert payload["keep_tokens"] is None
        assert int(state["created_at"]) > 0

        entries = await _stream_entries()
        assert len(entries) == 1
        assert json.loads(entries[0][1]["data"]) == payload

    async def test_enqueue_ttl_set_on_job_hash(self, db):
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        ttl = await jobs.redis.ttl(f"novels:job:{job_id}")
        assert 0 < ttl <= jobs.JOB_TTL

    async def test_second_enqueue_is_deduplicated(self, db):
        user, conv = await _conv(db)
        job_id, queued = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        second_id, second_queued = await jobs.enqueue(
            str(conv.id), str(user.id), "auto", keep_tokens=5000
        )

        assert queued is True
        assert second_queued is False
        assert second_id == job_id
        assert len(await _stream_entries()) == 1

    async def test_enqueue_keeps_keep_tokens(self, db):
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(
            str(conv.id), str(user.id), "manual", keep_tokens=1234
        )
        payload = json.loads((await jobs.job_state(job_id))["payload"])
        assert payload["keep_tokens"] == 1234

    async def test_enqueue_per_conversation(self, db):
        user, conv = await _conv(db)
        other = await create_conversation(db, user.id)

        first, q1 = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        second, q2 = await jobs.enqueue(str(other.id), str(user.id), "manual")

        assert q1 and q2
        assert first != second
        assert len(await _stream_entries()) == 2


class TestJobStateAndWait:
    async def test_missing_job_state_is_empty(self):
        assert await jobs.job_state(uuid.uuid4().hex) == {}

    async def test_wait_for_job_returns_terminal_states(self, db):
        user, conv = await _conv(db)
        for terminal in ("done", "failed", "skipped"):
            job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
            await jobs.redis.hset(f"novels:job:{job_id}", "state", terminal)
            data = await jobs.wait_for_job(job_id, timeout=5)
            assert data["state"] == terminal
            await jobs.redis.delete(f"novels:convjob:{conv.id}")

    async def test_wait_for_job_times_out(self, db):
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        data = await jobs.wait_for_job(job_id, timeout=0)
        assert data["state"] == "timeout"
        assert data["payload"]

    async def test_wait_for_job_polls_until_done(self, db):
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")

        async def finish_soon():
            await asyncio.sleep(0.4)
            await jobs.redis.hset(f"novels:job:{job_id}", "state", "done")

        updater = asyncio.create_task(finish_soon())
        async with asyncio.timeout(10):
            data = await jobs.wait_for_job(job_id, timeout=8)
        await updater
        assert data["state"] == "done"


class TestEnqueueAndWait:
    async def test_returns_terminal_payload_on_success(self, db, monkeypatch):
        user, conv = await _conv(db)

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            return {"state": "done", "result": "{}"}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        data = await jobs.enqueue_and_wait(db, conv, str(user.id), "manual")
        assert data["state"] == "done"

    async def test_caller_conversation_stays_readable_after_success(
        self, db, monkeypatch
    ):
        """G2-B contract: enqueue_and_wait must not expire the caller's conv.

        A worker-side commit happens elsewhere; the caller keeps using its own
        instance right after the job resolves. If enqueue_and_wait expired it
        (e.g. via session.expire_all()), attribute access here would raise
        MissingGreenlet instead of returning values.
        """
        user, conv = await _conv(db)

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            return {"state": "done"}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        data = await jobs.enqueue_and_wait(db, conv, str(user.id), "auto")

        assert data["state"] == "done"
        assert not sa_inspect(conv).expired
        assert isinstance(conv.id, uuid.UUID)
        assert conv.title == "测试会话"
        assert conv.summary is None
        assert conv.summary_until_id is None
        assert conv.context_tokens == 0
        assert conv.auto_compress is True

    async def test_joining_existing_job_waits_for_it(self, db, monkeypatch):
        user, conv = await _conv(db)
        conv_id = conv.id
        first_id, queued = await jobs.enqueue(str(conv_id), str(user.id), "manual")
        assert queued

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            assert job_id == first_id
            return {"state": "done"}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        data = await jobs.enqueue_and_wait(db, conv, str(user.id), "manual")

        assert data["state"] == "done"
        assert await jobs.redis.get(f"novels:convjob:{conv_id}") == first_id

    async def test_skipped_state_is_returned(self, db, monkeypatch):
        user, conv = await _conv(db)

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            return {"state": "skipped", "result": '{"skipped": true}'}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        data = await jobs.enqueue_and_wait(db, conv, str(user.id), "auto")
        assert data["state"] == "skipped"

    async def test_failed_state_raises_502(self, db, monkeypatch):
        user, conv = await _conv(db)

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            return {"state": "failed", "message": "上游炸了"}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        with pytest.raises(ServiceError) as excinfo:
            await jobs.enqueue_and_wait(db, conv, str(user.id), "manual")
        assert excinfo.value.status == 502
        assert "上游炸了" in excinfo.value.message

    async def test_timeout_raises_504(self, db, monkeypatch):
        user, conv = await _conv(db)

        async def fake_wait(job_id, timeout=jobs.WAIT_TIMEOUT):
            return {"state": "timeout"}

        monkeypatch.setattr(jobs, "wait_for_job", fake_wait)
        with pytest.raises(ServiceError) as excinfo:
            await jobs.enqueue_and_wait(db, conv, str(user.id), "manual")
        assert excinfo.value.status == 504


class TestProcess:
    async def test_success_sets_done_and_releases_dedupe_key(self, db, compress_spy):
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        entry_id, fields = (await _stream_entries())[0]

        await jobs._process(entry_id, fields["data"])

        state = await jobs.job_state(job_id)
        assert state["state"] == "done"
        assert json.loads(state["result"]) == compress_spy.state["result"]
        assert await jobs.redis.exists(f"novels:convjob:{conv.id}") == 0
        assert compress_spy.calls[0]["kind"] == "manual"
        assert compress_spy.calls[0]["allow_skip"] is False
        assert compress_spy.calls[0]["conversation_id"] == str(conv.id)

    async def test_auto_kind_enables_allow_skip(self, db, compress_spy):
        user, conv = await _conv(db)
        await jobs.enqueue(str(conv.id), str(user.id), "auto")
        _, fields = (await _stream_entries())[0]

        await jobs._process("0-1", fields["data"])

        assert compress_spy.calls[0]["kind"] == "auto"
        assert compress_spy.calls[0]["allow_skip"] is True

    async def test_skipped_result_marks_skipped(self, db, compress_spy):
        compress_spy.state["result"] = {"skipped": True}
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "auto")
        _, fields = (await _stream_entries())[0]

        await jobs._process("0-1", fields["data"])

        assert (await jobs.job_state(job_id))["state"] == "skipped"

    async def test_missing_conversation_fails_job(self, db, compress_spy):
        payload = {
            "job_id": "deadbeefdeadbeef",
            "conversation_id": str(uuid.uuid4()),
            "user_id": str(uuid.uuid4()),
            "kind": "manual",
            "keep_tokens": None,
        }
        await jobs.redis.hset(
            f"novels:job:{payload['job_id']}", mapping={"state": "queued"}
        )

        await jobs._process("0-1", json.dumps(payload))

        state = await jobs.job_state("deadbeefdeadbeef")
        assert state["state"] == "failed"
        assert state["message"] == "会话不存在"
        assert compress_spy.calls == []

    async def test_service_error_becomes_failed_message(self, db, compress_spy):
        compress_spy.state["error"] = ServiceError("锁冲突", 409)
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        _, fields = (await _stream_entries())[0]

        await jobs._process("0-1", fields["data"])

        state = await jobs.job_state(job_id)
        assert state["state"] == "failed"
        assert state["message"] == "锁冲突"

    async def test_unexpected_error_stringifies(self, db, compress_spy):
        compress_spy.state["error"] = RuntimeError("boom")
        user, conv = await _conv(db)
        job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
        _, fields = (await _stream_entries())[0]

        await jobs._process("0-1", fields["data"])

        state = await jobs.job_state(job_id)
        assert state["state"] == "failed"
        assert state["message"] == "boom"


class TestReclaimStale:
    """Stale-job reclamation.

    ``_reclaim_stale`` lists pending entries then re-claims them with
    ``XCLAIM min-idle-time``; on this Redis 5.0.14 server the ``XPENDING ...
    IDLE`` filter is unavailable, so the listing must not use it. A few tests
    additionally shim ``xpending_range`` to emulate the 6.2 semantics.
    """

    @pytest.fixture
    def xpending_shim(self, monkeypatch):
        real = jobs.consumer_redis.xpending_range

        async def shim(
            name,
            groupname,
            min="-",
            max="+",
            count=5,
            consumername=None,
            idle=None,
        ):
            rows = await real(
                name,
                groupname,
                min=min,
                max=max,
                count=count,
                consumername=consumername,
            )
            if idle is not None:
                rows = [r for r in rows if r.get("time_since_delivered", 0) >= idle]
            return rows

        monkeypatch.setattr(jobs.consumer_redis, "xpending_range", shim)
        return shim

    async def _make_pending(self, conv_id, user_id, kind="manual"):
        job_id, _ = await jobs.enqueue(str(conv_id), str(user_id), kind)
        await jobs.ensure_group()
        read = await jobs.consumer_redis.xreadgroup(
            jobs.GROUP, "dead-worker", {jobs.STREAM: ">"}, count=1
        )
        entry_id, fields = read[0][1][0]
        return job_id, entry_id, fields

    async def test_reclaim_processes_pending_entry(
        self, db, compress_spy, monkeypatch, xpending_shim
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        user, conv = await _conv(db)
        job_id, _, _ = await self._make_pending(conv.id, user.id)

        await jobs._reclaim_stale("reclaimer")

        assert (await jobs.job_state(job_id))["state"] == "done"
        assert await _pending_count() == 0
        assert await jobs.redis.xlen(jobs.STREAM) == 0
        assert compress_spy.calls

    async def test_reclaim_works_on_this_redis_without_shim(
        self, db, compress_spy, monkeypatch
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        user, conv = await _conv(db)
        job_id, _, _ = await self._make_pending(conv.id, user.id)

        await jobs._reclaim_stale("reclaimer")

        assert (await jobs.job_state(job_id))["state"] == "done"

    async def test_reclaim_acks_entries_already_deleted(
        self, db, compress_spy, monkeypatch, xpending_shim
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        user, conv = await _conv(db)
        _, entry_id, _ = await self._make_pending(conv.id, user.id)
        await jobs.consumer_redis.xdel(jobs.STREAM, entry_id)

        await jobs._reclaim_stale("reclaimer")

        assert await _pending_count() == 0

    async def test_reclaim_skips_pending_rows_without_message_id(
        self, compress_spy, monkeypatch
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)

        async def fake_pending(*args, **kwargs):
            return [{"message_id": ""}]

        monkeypatch.setattr(jobs.consumer_redis, "xpending_range", fake_pending)
        await jobs._reclaim_stale("reclaimer")
        assert compress_spy.calls == []

    async def test_reclaim_continues_when_xclaim_fails(self, compress_spy, monkeypatch):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)

        async def fake_pending(*args, **kwargs):
            return [{"message_id": "1-1"}]

        async def broken_claim(*args, **kwargs):
            raise RuntimeError("xclaim exploded")

        monkeypatch.setattr(jobs.consumer_redis, "xpending_range", fake_pending)
        monkeypatch.setattr(jobs.consumer_redis, "xclaim", broken_claim)

        await jobs._reclaim_stale("reclaimer")
        assert compress_spy.calls == []

    async def test_reclaim_acks_claimed_entries_without_fields(
        self, compress_spy, monkeypatch
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)

        async def fake_pending(*args, **kwargs):
            return [{"message_id": "1-1"}]

        async def empty_claim(*args, **kwargs):
            return [("1-1", None)]

        monkeypatch.setattr(jobs.consumer_redis, "xpending_range", fake_pending)
        monkeypatch.setattr(jobs.consumer_redis, "xclaim", empty_claim)

        await jobs._reclaim_stale("reclaimer")
        assert compress_spy.calls == []

    async def test_reclaim_noop_without_pending(self, compress_spy, monkeypatch):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        await jobs.ensure_group()
        await jobs._reclaim_stale("reclaimer")
        assert compress_spy.calls == []

    async def test_reclaim_survives_broken_stream(self, compress_spy, monkeypatch):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        monkeypatch.setattr(jobs, "STREAM", "novels:jobs:does-not-exist")
        await jobs._reclaim_stale("reclaimer")  # must not raise


class TestConsumerLoopResilience:
    async def test_connection_errors_are_retried(self, monkeypatch):
        stop = asyncio.Event()
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise jobs.redis_lib.exceptions.ConnectionError("gone")
            stop.set()
            return []

        monkeypatch.setattr(jobs.consumer_redis, "xreadgroup", flaky)
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        task = asyncio.create_task(jobs.consumer_loop(stop))
        async with asyncio.timeout(20):
            await task
        assert calls["n"] >= 2

    async def test_unexpected_errors_are_retried(self, monkeypatch):
        stop = asyncio.Event()
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("weird")
            stop.set()
            return []

        monkeypatch.setattr(jobs.consumer_redis, "xreadgroup", flaky)
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        task = asyncio.create_task(jobs.consumer_loop(stop))
        async with asyncio.timeout(20):
            await task
        assert calls["n"] >= 2


class TestConsumerLoop:
    async def test_consumer_loop_processes_enqueued_job(
        self, db, compress_spy, monkeypatch
    ):
        monkeypatch.setattr(jobs, "RECLAIM_IDLE_MS", 0)
        user, conv = await _conv(db)
        stop = asyncio.Event()
        task = asyncio.create_task(jobs.consumer_loop(stop))
        try:
            job_id, _ = await jobs.enqueue(str(conv.id), str(user.id), "manual")
            async with asyncio.timeout(15):
                state = await jobs.wait_for_job(job_id, timeout=12)
            assert state["state"] == "done"
        finally:
            stop.set()
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
