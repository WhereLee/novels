"""Cross-user isolation matrix: another user's conversation must look absent."""

from __future__ import annotations

import uuid

from helpers import add_message, seed_messages


class TestIsolationMatrix:
    async def test_conversation_list_is_scoped(
        self, auth_user, make_user, conversation_factory
    ):
        mine = await conversation_factory(auth_user, title="A 的会话")
        other = await make_user()

        resp = await other.client.get("/api/conversations")
        assert resp.status_code == 200
        ids = [c["id"] for c in resp.json()["conversations"]]
        assert str(mine.id) not in ids

        own_view = await auth_user.client.get("/api/conversations")
        assert [c["id"] for c in own_view.json()["conversations"]] == [str(mine.id)]

    async def test_messages_of_foreign_conversation_404(
        self, auth_user, make_user, conversation_factory, db
    ):
        mine = await conversation_factory(auth_user)
        await add_message(db, mine.id, "user", "私有内容")
        other = await make_user()

        resp = await other.client.get(f"/api/conversations/{mine.id}/messages")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "会话不存在"

    async def test_patch_foreign_conversation_404(
        self, auth_user, make_user, conversation_factory
    ):
        mine = await conversation_factory(auth_user, title="原标题")
        other = await make_user()

        resp = await other.client.patch(
            f"/api/conversations/{mine.id}", json={"title": "hijacked"}
        )
        assert resp.status_code == 404

        still = await auth_user.client.get("/api/conversations")
        assert still.json()["conversations"][0]["title"] == "原标题"

    async def test_delete_foreign_conversation_404(
        self, auth_user, make_user, conversation_factory
    ):
        mine = await conversation_factory(auth_user)
        other = await make_user()

        resp = await other.client.delete(f"/api/conversations/{mine.id}")
        assert resp.status_code == 404

        still = await auth_user.client.get(f"/api/conversations/{mine.id}/messages")
        assert still.status_code == 200

    async def test_compress_foreign_conversation_404(
        self, auth_user, make_user, conversation_factory
    ):
        mine = await conversation_factory(auth_user)
        other = await make_user()

        resp = await other.client.post(
            f"/api/conversations/{mine.id}/compress", json={}
        )
        assert resp.status_code == 404

    async def test_foreign_job_lookup_404(
        self, auth_user, make_user, conversation_factory
    ):
        mine = await conversation_factory(auth_user)
        job_id = (
            await auth_user.client.post(
                f"/api/conversations/{mine.id}/compress", json={}
            )
        ).json()["job_id"]

        other = await make_user()
        resp = await other.client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "任务不存在"

    async def test_chat_into_foreign_conversation_404(
        self, auth_user, make_user, conversation_factory, fake_llm
    ):
        mine = await conversation_factory(auth_user)
        other = await make_user()

        resp = await other.client.post(
            "/api/chat", json={"conversation_id": str(mine.id), "content": "hi"}
        )
        assert resp.status_code == 404
        assert fake_llm.calls == []

    async def test_unknown_uuid_is_404_for_everyone(self, auth_user):
        random_id = uuid.uuid4()
        client = auth_user.client
        assert (
            await client.get(f"/api/conversations/{random_id}/messages")
        ).status_code == 404
        assert (
            await client.patch(f"/api/conversations/{random_id}", json={})
        ).status_code == 404
        assert (
            await client.delete(f"/api/conversations/{random_id}")
        ).status_code == 404
        assert (
            await client.post(f"/api/conversations/{random_id}/compress", json={})
        ).status_code == 404

    async def test_unauthenticated_cannot_touch_conversations(
        self, auth_user, conversation_factory, client
    ):
        mine = await conversation_factory(auth_user)
        assert (await client.get("/api/conversations")).status_code == 401
        assert (
            await client.get(f"/api/conversations/{mine.id}/messages")
        ).status_code == 401
        assert (
            await client.patch(f"/api/conversations/{mine.id}", json={})
        ).status_code == 401
        assert (await client.delete(f"/api/conversations/{mine.id}")).status_code == 401
        assert (
            await client.post(f"/api/conversations/{mine.id}/compress", json={})
        ).status_code == 401

    async def test_two_users_each_see_own_data(
        self, auth_user, make_user, conversation_factory, db
    ):
        a_conv = await conversation_factory(auth_user, title="A")
        user_b = await make_user()
        b_conv = await conversation_factory(user_b, title="B")
        await seed_messages(db, a_conv.id, 1, content="A-secret")
        await seed_messages(db, b_conv.id, 2, content="B-secret")

        a_msgs = (
            await auth_user.client.get(f"/api/conversations/{a_conv.id}/messages")
        ).json()
        b_msgs = (
            await user_b.client.get(f"/api/conversations/{b_conv.id}/messages")
        ).json()

        assert len(a_msgs["messages"]) == 1
        assert len(b_msgs["messages"]) == 2
        assert a_msgs["totals"]["message_count"] == 1
        assert b_msgs["totals"]["message_count"] == 2
