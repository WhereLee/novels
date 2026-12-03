"""Auth API integration tests: registration, cookies, login, logout, limits."""

from __future__ import annotations

import asyncio
import uuid

from helpers import PASSWORD

from app.core.redis import redis as app_redis
from app.core.security import SESSION_PREFIX


def _set_cookie_header(response) -> str:
    headers = response.headers.get_list("set-cookie")
    return next(h for h in headers if h.startswith("novels_session="))


def _cookie_token(response) -> str:
    header = _set_cookie_header(response)
    return header.split("novels_session=", 1)[1].split(";", 1)[0]


class TestRegister:
    async def test_register_returns_user_and_http_only_cookie(self, client):
        username = f"user_{uuid.uuid4().hex[:8]}"
        resp = await client.post(
            "/api/auth/register",
            json={"username": username, "password": PASSWORD},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["user"]["username"] == username
        uuid.UUID(body["user"]["id"])  # valid uuid

        header = _set_cookie_header(resp).lower()
        assert "httponly" in header
        assert "samesite=lax" in header
        assert "path=/" in header
        assert "max-age=" in header

        token = _cookie_token(resp)
        assert await app_redis.get(SESSION_PREFIX + token) == body["user"]["id"]

    async def test_register_logs_user_in(self, client, register_user):
        user = await register_user()
        me = await user.client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["id"] == user.id

    async def test_duplicate_username_conflicts(self, client):
        username = f"dup_{uuid.uuid4().hex[:8]}"
        first = await client.post(
            "/api/auth/register", json={"username": username, "password": PASSWORD}
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/auth/register", json={"username": username, "password": PASSWORD}
        )
        assert second.status_code == 409
        assert second.json()["detail"] == "用户名已被占用"

    async def test_duplicate_username_is_case_insensitive(self, client):
        base = f"Case_{uuid.uuid4().hex[:6]}"
        first = await client.post(
            "/api/auth/register", json={"username": base, "password": PASSWORD}
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/auth/register",
            json={"username": base.lower(), "password": PASSWORD},
        )
        assert second.status_code == 409

    async def test_schema_validation_errors(self, client):
        short = await client.post(
            "/api/auth/register", json={"username": "a", "password": PASSWORD}
        )
        assert short.status_code == 422

        weak = await client.post(
            "/api/auth/register", json={"username": "abcdef", "password": "short"}
        )
        assert weak.status_code == 422

    async def test_invalid_characters_rejected(self, client):
        resp = await client.post(
            "/api/auth/register",
            json={"username": "bad name!", "password": PASSWORD},
        )
        assert resp.status_code == 400
        assert "用户名" in resp.json()["detail"]

    async def test_username_is_trimmed(self, client):
        username = f"trim_{uuid.uuid4().hex[:6]}"
        resp = await client.post(
            "/api/auth/register",
            json={"username": f"  {username}  ", "password": PASSWORD},
        )
        assert resp.status_code == 200
        assert resp.json()["user"]["username"] == username

    async def test_chinese_username_accepted(self, client):
        resp = await client.post(
            "/api/auth/register",
            json={"username": f"读者{uuid.uuid4().hex[:4]}", "password": PASSWORD},
        )
        assert resp.status_code == 200

    async def test_register_rate_limit_returns_429(self, client):
        statuses = []
        for _ in range(11):
            resp = await client.post(
                "/api/auth/register",
                json={
                    "username": f"rl_{uuid.uuid4().hex[:10]}",
                    "password": PASSWORD,
                },
            )
            statuses.append(resp.status_code)

        assert statuses[:10] == [200] * 10
        assert statuses[10] == 429
        assert "频繁" in resp.json()["detail"]


class TestLogin:
    async def test_login_success_issues_new_session(self, client, register_user):
        user = await register_user()
        first_token = _cookie_token(user.response)

        resp = await client.post(
            "/api/auth/login",
            json={"username": user.username, "password": PASSWORD},
        )
        assert resp.status_code == 200
        assert resp.json()["user"]["id"] == user.id

        second_token = _cookie_token(resp)
        assert second_token != first_token
        assert await app_redis.get(SESSION_PREFIX + second_token) == user.id

        me = await client.get("/api/auth/me")
        assert me.status_code == 200

    async def test_login_is_case_insensitive_on_username(self, client, register_user):
        user = await register_user()
        resp = await client.post(
            "/api/auth/login",
            json={"username": user.username.upper(), "password": PASSWORD},
        )
        assert resp.status_code == 200
        assert resp.json()["user"]["id"] == user.id

    async def test_wrong_password_401(self, client, register_user):
        user = await register_user()
        resp = await client.post(
            "/api/auth/login",
            json={"username": user.username, "password": "wrong-password"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "用户名或密码错误"
        assert "novels_session" not in resp.cookies

    async def test_unknown_user_401(self, client):
        resp = await client.post(
            "/api/auth/login",
            json={"username": "nobody-here", "password": PASSWORD},
        )
        assert resp.status_code == 401

    async def test_login_rate_limit_per_username(self, client, register_user):
        user = await register_user()
        statuses = []
        for _ in range(11):
            resp = await client.post(
                "/api/auth/login",
                json={"username": user.username, "password": "bad-password"},
            )
            statuses.append(resp.status_code)

        assert statuses[:10] == [401] * 10
        assert statuses[10] == 429


class TestSessionLifecycle:
    async def test_me_without_cookie_is_401(self, client):
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401
        assert resp.json()["detail"] == "未登录"

    async def test_logout_invalidates_session(self, register_user):
        user = await register_user()
        token = _cookie_token(user.response)
        assert await app_redis.exists(SESSION_PREFIX + token) == 1

        out = await user.client.post("/api/auth/logout")
        assert out.status_code == 200
        assert out.json() == {"ok": True}
        assert await app_redis.exists(SESSION_PREFIX + token) == 0

        me = await user.client.get("/api/auth/me")
        assert me.status_code == 401

    async def test_logout_without_cookie_is_idempotent(self, client):
        resp = await client.post("/api/auth/logout")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}

    async def test_tampered_cookie_is_rejected(self, client):
        client.cookies.set("novels_session", "forged-token")
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401
        assert "登录已过期" in resp.json()["detail"]

    async def test_expired_session_key_returns_login_expired(self, register_user):
        """G2-A: a session that lapses in Redis must yield 401, not a 500.

        The key is expired through a real Redis PEXPIRE (no TTL value is
        asserted); the endpoint must treat the vanished session as expired.
        """
        user = await register_user()
        token = _cookie_token(user.response)
        key = SESSION_PREFIX + token
        assert await app_redis.exists(key) == 1

        await app_redis.pexpire(key, 1)
        await asyncio.sleep(0.05)

        resp = await user.client.get("/api/auth/me")
        assert resp.status_code == 401
        assert "登录已过期" in resp.json()["detail"]

    async def test_session_survives_for_other_tabs(self, register_user, client_factory):
        user = await register_user()
        token = _cookie_token(user.response)

        other = await client_factory()
        other.cookies.set("novels_session", token)
        me = await other.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["id"] == user.id


class TestStaleSessions:
    async def test_session_for_deleted_user_is_401(self, client):
        import uuid as uuidlib

        from app.core.security import create_session

        token = await create_session(uuidlib.uuid4())  # no such user row
        client.cookies.set("novels_session", token)

        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401
        assert "账号不存在" in resp.json()["detail"]
