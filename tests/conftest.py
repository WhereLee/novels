"""Shared fixtures. Configures a throw-away DB (novels_test) / Redis db 13.

Import order matters: ``configure()`` runs before any ``app.*`` import because
``app.core.config`` snapshots the environment when it is imported.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest
from _env import BASE_URL, RESET_TABLES, ROOT, configure

_ENV = configure()

import helpers  # noqa: E402
from fake_llm import FakeLLM  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.core.db import SessionLocal, engine  # noqa: E402
from app.core.redis import redis as app_redis  # noqa: E402
from app.main import app  # noqa: E402


# --------------------------------------------------------------------------- #
# schema / state management
# --------------------------------------------------------------------------- #
def run_alembic(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    env["PGCLIENTENCODING"] = "UTF8"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )


async def reset_state() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '15s'"))
        await conn.execute(
            text(f"TRUNCATE TABLE {RESET_TABLES} RESTART IDENTITY CASCADE")
        )
    await app_redis.flushdb()


@pytest.fixture(scope="session", autouse=True)
def migrated() -> None:
    result = run_alembic("upgrade", "head")
    if result.returncode != 0:
        pytest.fail(
            "alembic upgrade head failed\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


@pytest.fixture(scope="session", autouse=True)
async def _session_cleanup(migrated):
    yield
    await reset_state()
    await engine.dispose()
    shutil.rmtree(_ENV["prom_dir"], ignore_errors=True)


@pytest.fixture(autouse=True)
async def _clean_state(_session_cleanup):
    await reset_state()
    yield


# --------------------------------------------------------------------------- #
# clients / users
# --------------------------------------------------------------------------- #
def make_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=BASE_URL,
        timeout=60,
        follow_redirects=False,
    )


@pytest.fixture
async def client():
    async with make_client() as c:
        yield c


@pytest.fixture
async def client_factory():
    created: list[AsyncClient] = []

    async def factory() -> AsyncClient:
        c = make_client()
        created.append(c)
        return c

    yield factory
    for c in created:
        await c.aclose()


@pytest.fixture
async def register_user(client_factory):
    """Register a fresh, logged-in user. Returns a SimpleNamespace."""

    async def register(
        client: AsyncClient | None = None,
        username: str | None = None,
        password: str = helpers.PASSWORD,
        expect: int = 200,
    ) -> SimpleNamespace:
        c = client if client is not None else await client_factory()
        username = username or f"u{uuid.uuid4().hex[:10]}"
        response = await c.post(
            "/api/auth/register",
            json={"username": username, "password": password},
        )
        assert response.status_code == expect, response.text
        payload = response.json()
        return SimpleNamespace(
            client=c,
            username=username,
            password=password,
            id=payload["user"]["id"],
            user=payload["user"],
            response=response,
        )

    return register


@pytest.fixture
async def auth_user(register_user):
    return await register_user()


@pytest.fixture
async def make_user(register_user, client_factory):
    async def factory(username: str | None = None) -> SimpleNamespace:
        return await register_user(client=await client_factory(), username=username)

    return factory


# --------------------------------------------------------------------------- #
# DB seeding
# --------------------------------------------------------------------------- #
@pytest.fixture
async def db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def conversation_factory(db):
    async def factory(user, **fields):
        return await helpers.create_conversation(db, uuid.UUID(user.id), **fields)

    return factory


# --------------------------------------------------------------------------- #
# LLM stubs
# --------------------------------------------------------------------------- #
@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
    stub = FakeLLM(monkeypatch)
    stub.use()
    return stub


def pytest_configure(config):
    # Surface the effective infra targets once, without leaking credentials.
    config.addinivalue_line(
        "markers", "migration: schema-mutating alembic roundtrip test"
    )
