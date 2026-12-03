"""Conversation CRUD, pagination, compression job endpoint and job lookup."""

from __future__ import annotations

import json
import uuid

from helpers import add_message, seed_messages

from app.core.redis import redis as app_redis
from app.services.event_bus import STREAM_PREFIX


async def _user_events(user_id: str) -> list[dict]:
    entries = await app_redis.xrange(STREAM_PREFIX + user_id)
    return [json.loads(fields["data"]) for _, fields in entries]


class TestListConversations:
    async def test_empty_list(self, auth_user):
        resp = await auth_user.client.get("/api/conversations")
        assert resp.status_code == 200
        assert resp.json() == {"conversations": []}

    async def test_lists_newest_first_with_full_payload(
        self, auth_user, conversation_factory, db
    ):
        older = await conversation_factory(auth_user, title="旧会话")
        newer = await conversation_factory(auth_user, title="新会话")
        await add_message(db, older.id, "user", "hi")

        resp = await auth_user.client.get("/api/conversations")
        assert resp.status_code == 200
        rows = resp.json()["conversations"]
        assert [r["id"] for r in rows] == [str(newer.id), str(older.id)]

        first = rows[0]
        assert set(first) == {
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
        assert first["title"] == "新会话"
        assert first["auto_compress"] is True
        assert first["context_tokens"] == 0
        assert first["summary_until_id"] is None
        assert first["summary_from_offset"] == 0

    async def test_requires_login(self, client):
        assert (await client.get("/api/conversations")).status_code == 401


class TestPatchConversation:
    async def test_patch_updates_fields_and_emits_event(
        self, auth_user, conversation_factory
    ):
        conv = await conversation_factory(auth_user, title="before", model="m0")

        resp = await auth_user.client.patch(
            f"/api/conversations/{conv.id}",
            json={"title": "after", "auto_compress": False, "context_limit": 50000},
        )
        assert resp.status_code == 200
        payload = resp.json()["conversation"]
        assert payload["title"] == "after"
        assert payload["auto_compress"] is False
        assert payload["context_limit"] == 50000
        assert payload["model"] == "m0"

        events = await _user_events(auth_user.id)
        assert [e["type"] for e in events] == ["conversation.updated"]
        assert events[0]["conversation"]["title"] == "after"

    async def test_patch_model_only(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user, title="keep", model="m0")
        resp = await auth_user.client.patch(
            f"/api/conversations/{conv.id}", json={"model": "m1"}
        )
        assert resp.status_code == 200
        body = resp.json()["conversation"]
        assert (body["model"], body["title"]) == ("m1", "keep")

    async def test_patch_empty_body_changes_nothing(
        self, auth_user, conversation_factory
    ):
        conv = await conversation_factory(auth_user, title="stable", model="m0")
        resp = await auth_user.client.patch(f"/api/conversations/{conv.id}", json={})
        assert resp.status_code == 200
        body = resp.json()["conversation"]
        assert (body["title"], body["model"]) == ("stable", "m0")

    async def test_patch_validation_bounds(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        for payload in (
            {"title": "x" * 201},
            {"context_limit": 999},
            {"context_limit": 1000001},
        ):
            resp = await auth_user.client.patch(
                f"/api/conversations/{conv.id}", json=payload
            )
            assert resp.status_code == 422, payload

    async def test_patch_unknown_conversation_404(self, auth_user):
        resp = await auth_user.client.patch(
            f"/api/conversations/{uuid.uuid4()}", json={"title": "x"}
        )
        assert resp.status_code == 404

    async def test_patch_invalid_uuid_404(self, auth_user):
        resp = await auth_user.client.patch(
            "/api/conversations/not-a-uuid", json={"title": "x"}
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "会话不存在"


class TestDeleteConversation:
    async def test_delete_removes_messages_and_emits_event(
        self, auth_user, conversation_factory, db
    ):
        conv = await conversation_factory(auth_user)
        await seed_messages(db, conv.id, 2)
        event_count_before = len(await _user_events(auth_user.id))

        resp = await auth_user.client.delete(f"/api/conversations/{conv.id}")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}

        listing = await auth_user.client.get("/api/conversations")
        assert listing.json()["conversations"] == []

        events = await _user_events(auth_user.id)
        deleted = events[event_count_before:]
        assert [e["type"] for e in deleted] == ["conversation.deleted"]
        assert deleted[0]["id"] == str(conv.id)

    async def test_delete_twice_404(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        assert (
            await auth_user.client.delete(f"/api/conversations/{conv.id}")
        ).status_code == 200
        assert (
            await auth_user.client.delete(f"/api/conversations/{conv.id}")
        ).status_code == 404


class TestMessagesEndpoint:
    async def test_empty_conversation(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        resp = await auth_user.client.get(f"/api/conversations/{conv.id}/messages")

        assert resp.status_code == 200
        body = resp.json()
        assert body["messages"] == []
        assert body["has_more"] is False
        assert body["totals"] == {
            "tokens_in": 0,
            "tokens_out": 0,
            "message_count": 0,
        }
        assert body["context_estimate"] == 0
        assert body["summary"] is None
        assert body["last_compression_kind"] is None

    async def test_pagination_and_totals(self, auth_user, conversation_factory, db):
        conv = await conversation_factory(auth_user)
        seeded = await seed_messages(db, conv.id, 5, content="x" * 100)
        extra = await add_message(
            db, conv.id, "assistant", "y", tokens_in=3, tokens_out=7
        )
        all_ids = [m.id for m in seeded] + [extra.id]

        body = (
            await auth_user.client.get(
                f"/api/conversations/{conv.id}/messages", params={"limit": 2}
            )
        ).json()
        assert body["has_more"] is True
        assert [m["id"] for m in body["messages"]] == all_ids[-2:]

        body2 = (
            await auth_user.client.get(
                f"/api/conversations/{conv.id}/messages",
                params={"limit": 2, "before_id": body["messages"][0]["id"]},
            )
        ).json()
        assert [m["id"] for m in body2["messages"]] == all_ids[-4:-2]
        assert body2["has_more"] is True

        body3 = (
            await auth_user.client.get(
                f"/api/conversations/{conv.id}/messages",
                params={"limit": 2, "before_id": body2["messages"][0]["id"]},
            )
        ).json()
        assert [m["id"] for m in body3["messages"]] == all_ids[:2]
        assert body3["has_more"] is False

        totals = body3["totals"]
        assert totals["message_count"] == 6
        assert totals["tokens_in"] == 3
        assert totals["tokens_out"] == 7

    async def test_limit_bounds(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        for limit in (0, 501):
            resp = await auth_user.client.get(
                f"/api/conversations/{conv.id}/messages", params={"limit": limit}
            )
            assert resp.status_code == 422

    async def test_invalid_before_id(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        resp = await auth_user.client.get(
            f"/api/conversations/{conv.id}/messages",
            params={"before_id": "abc"},
        )
        assert resp.status_code == 422

    async def test_summary_and_last_kind_exposed(
        self, auth_user, conversation_factory, db
    ):
        conv = await conversation_factory(auth_user)
        seeded = await seed_messages(db, conv.id, 2)
        conv.summary = "已有摘要"
        conv.summary_until_id = seeded[0].id
        await db.commit()

        from app.models import Compression

        db.add(
            Compression(
                conversation_id=conv.id,
                kind="auto",
                model="m",
                until_message_id=seeded[0].id,
                summary="已有摘要",
            )
        )
        await db.commit()

        resp = await auth_user.client.get(f"/api/conversations/{conv.id}/messages")
        body = resp.json()
        assert body["summary"] == "已有摘要"
        assert body["summary_until_id"] == seeded[0].id
        assert body["last_compression_kind"] == "auto"
        assert body["conversation"]["summary_until_id"] == seeded[0].id
        assert body["conversation"]["summary_from_offset"] == 0


class TestCompressEndpoint:
    async def test_enqueues_manual_job(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)

        resp = await auth_user.client.post(
            f"/api/conversations/{conv.id}/compress", json={"keep_tokens": 5000}
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["ok"] is True
        assert body["queued"] is True
        job_id = body["job_id"]

        state = await app_redis.hgetall(f"novels:job:{job_id}")
        assert state["state"] == "queued"
        payload = json.loads(state["payload"])
        assert payload["conversation_id"] == str(conv.id)
        assert payload["user_id"] == auth_user.id
        assert payload["kind"] == "manual"
        assert payload["keep_tokens"] == 5000

    async def test_second_request_joins_existing_job(
        self, auth_user, conversation_factory
    ):
        conv = await conversation_factory(auth_user)
        url = f"/api/conversations/{conv.id}/compress"

        first = await auth_user.client.post(url, json={})
        second = await auth_user.client.post(url, json={})

        assert first.status_code == second.status_code == 202
        assert second.json()["queued"] is False
        assert second.json()["job_id"] == first.json()["job_id"]

    async def test_compress_unknown_conversation_404(self, auth_user):
        resp = await auth_user.client.post(
            f"/api/conversations/{uuid.uuid4()}/compress", json={}
        )
        assert resp.status_code == 404

    async def test_keep_tokens_bounds(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        for value in (999, 600001):
            resp = await auth_user.client.post(
                f"/api/conversations/{conv.id}/compress",
                json={"keep_tokens": value},
            )
            assert resp.status_code == 422


class TestJobEndpoint:
    async def test_job_visible_to_owner_only(
        self, auth_user, make_user, conversation_factory
    ):
        conv = await conversation_factory(auth_user)
        job_id = (
            await auth_user.client.post(
                f"/api/conversations/{conv.id}/compress", json={}
            )
        ).json()["job_id"]

        mine = await auth_user.client.get(f"/api/jobs/{job_id}")
        assert mine.status_code == 200
        assert mine.json()["state"] == "queued"
        assert mine.json()["result"] is None

        stranger = await make_user()
        theirs = await stranger.client.get(f"/api/jobs/{job_id}")
        assert theirs.status_code == 404

    async def test_unknown_job_404(self, auth_user):
        resp = await auth_user.client.get("/api/jobs/nonexistent-job-id")
        assert resp.status_code == 404

    async def test_done_job_exposes_result(self, auth_user, conversation_factory):
        conv = await conversation_factory(auth_user)
        job_id = (
            await auth_user.client.post(
                f"/api/conversations/{conv.id}/compress", json={}
            )
        ).json()["job_id"]

        await app_redis.hset(
            f"novels:job:{job_id}",
            mapping={"state": "done", "result": json.dumps({"fold_count": 3})},
        )
        resp = await auth_user.client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200
        assert resp.json()["state"] == "done"
        assert resp.json()["result"] == {"fold_count": 3}

    async def test_job_requires_login(self, client):
        assert (await client.get("/api/jobs/x")).status_code == 401
