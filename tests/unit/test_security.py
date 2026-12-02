"""Unit tests for app.core.security (Argon2, sessions, rate limiting)."""

from __future__ import annotations

import uuid

import pytest

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.redis import redis
from app.core.security import (
    SESSION_PREFIX,
    create_session,
    destroy_session,
    hash_password,
    rate_limit,
    session_user_id,
    verify_password,
)


class TestPasswordHashing:
    def test_roundtrip(self):
        digest = hash_password("s3cret-pass")
        assert digest != "s3cret-pass"
        assert digest.startswith("$argon2")
        assert verify_password(digest, "s3cret-pass") is True

    def test_wrong_password_rejected(self):
        digest = hash_password("s3cret-pass")
        assert verify_password(digest, "s3cret-pasS") is False

    def test_salted(self):
        assert hash_password("same-password") != hash_password("same-password")

    @pytest.mark.parametrize("broken", ["", "not-a-hash", "$argon2id$garbage"])
    def test_malformed_hash_returns_false(self, broken):
        assert verify_password(broken, "whatever") is False


class TestSessions:
    async def test_create_session_stores_user_and_ttl(self):
        user_id = uuid.uuid4()
        token = await create_session(user_id)

        assert token
        assert await redis.get(SESSION_PREFIX + token) == str(user_id)
        assert await session_user_id(token) == user_id

        ttl = await redis.ttl(SESSION_PREFIX + token)
        assert 0 < ttl <= settings.session_ttl
        assert ttl > settings.session_ttl - 120

    async def test_tokens_are_unique(self):
        tokens = {await create_session(uuid.uuid4()) for _ in range(3)}
        assert len(tokens) == 3

    async def test_missing_session_returns_none(self):
        assert await session_user_id("does-not-exist") is None

    async def test_non_uuid_payload_returns_none(self):
        await redis.set(SESSION_PREFIX + "tampered", "not-a-uuid")
        assert await session_user_id("tampered") is None

    async def test_destroy_session_removes_token(self):
        token = await create_session(uuid.uuid4())
        await destroy_session(token)
        assert await redis.get(SESSION_PREFIX + token) is None
        assert await session_user_id(token) is None

    async def test_destroy_unknown_token_is_noop(self):
        await destroy_session("never-created")


class TestRateLimit:
    async def test_allows_requests_up_to_limit(self):
        for _ in range(5):
            await rate_limit("novels:rl:test:ok", 5, 60)

    async def test_exceeding_limit_raises_429(self):
        key = "novels:rl:test:block"
        for _ in range(3):
            await rate_limit(key, 3, 60)
        with pytest.raises(ServiceError) as excinfo:
            await rate_limit(key, 3, 60)
        assert excinfo.value.status == 429
        assert "频繁" in excinfo.value.message

    async def test_counter_expiry_is_set(self):
        key = "novels:rl:test:ttl"
        await rate_limit(key, 10, 45)
        ttl = await redis.ttl(key)
        assert 0 < ttl <= 45

    async def test_window_resets_after_expiry(self):
        key = "novels:rl:test:reset"
        await rate_limit(key, 1, 60)
        with pytest.raises(ServiceError):
            await rate_limit(key, 1, 60)
        await redis.delete(key)
        await rate_limit(key, 1, 60)

    async def test_limit_boundary_is_exact(self):
        key = "novels:rl:test:boundary"
        calls = 0
        with pytest.raises(ServiceError):
            for _ in range(10):
                calls += 1
                await rate_limit(key, 2, 60)
        assert calls == 3
