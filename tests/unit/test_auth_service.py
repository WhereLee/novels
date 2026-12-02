"""Unit tests for app.services.auth using stub sessions (no DB)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.security import hash_password
from app.services import auth as auth_service


class FakeSession:
    def __init__(self, commit_error: BaseException | None = None) -> None:
        self.commit_error = commit_error
        self.added: list = []
        self.rolled_back = False
        self.refreshed: list = []
        self.commits = 0

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1
        if self.commit_error is not None:
            raise self.commit_error

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)


@pytest.fixture
def no_existing_user(monkeypatch):
    async def missing(session, username):
        return None

    monkeypatch.setattr(auth_service.users_repo, "get_by_username", missing)
    monkeypatch.setattr(
        auth_service.users_repo, "add", lambda session, user: session.add(user)
    )


class TestRegister:
    async def test_duplicate_short_circuits_with_409(self, monkeypatch):
        async def existing(session, username):
            return SimpleNamespace(username=username)

        monkeypatch.setattr(auth_service.users_repo, "get_by_username", existing)
        session = FakeSession()

        with pytest.raises(auth_service.ServiceError) as excinfo:
            await auth_service.register(session, "alice", "password123")

        assert excinfo.value.status == 409
        assert session.added == []
        assert session.commits == 0

    async def test_unique_violation_maps_to_409(self, no_existing_user):
        session = FakeSession(
            commit_error=IntegrityError("INSERT", {}, Exception("duplicate key"))
        )

        with pytest.raises(auth_service.ServiceError) as excinfo:
            await auth_service.register(session, "alice", "password123")

        assert excinfo.value.status == 409
        assert session.rolled_back is True

    async def test_success_hashes_password_and_refreshes(self, no_existing_user):
        session = FakeSession()

        user = await auth_service.register(session, "alice", "password123")

        assert user.username == "alice"
        assert user.password_hash.startswith("$argon2")
        assert user.password_hash != "password123"
        assert session.refreshed == [user]


class TestAuthenticate:
    async def test_returns_user_for_correct_password(self, monkeypatch):
        stored = SimpleNamespace(
            username="bob", password_hash=hash_password("correct-horse")
        )

        async def found(session, username):
            return stored

        monkeypatch.setattr(auth_service.users_repo, "get_by_username", found)
        user = await auth_service.authenticate(None, "bob", "correct-horse")
        assert user is stored

    async def test_wrong_password_is_401(self, monkeypatch):
        stored = SimpleNamespace(
            username="bob", password_hash=hash_password("correct-horse")
        )

        async def found(session, username):
            return stored

        monkeypatch.setattr(auth_service.users_repo, "get_by_username", found)
        with pytest.raises(auth_service.ServiceError) as excinfo:
            await auth_service.authenticate(None, "bob", "wrong")
        assert excinfo.value.status == 401

    async def test_unknown_user_is_401(self, monkeypatch):
        async def missing(session, username):
            return None

        monkeypatch.setattr(auth_service.users_repo, "get_by_username", missing)
        with pytest.raises(auth_service.ServiceError) as excinfo:
            await auth_service.authenticate(None, "ghost", "whatever")
        assert excinfo.value.status == 401

    async def test_plaintext_hash_never_matches(self, monkeypatch):
        stored = SimpleNamespace(username="legacy", password_hash="plaintext")

        async def found(session, username):
            return stored

        monkeypatch.setattr(auth_service.users_repo, "get_by_username", found)
        with pytest.raises(auth_service.ServiceError):
            await auth_service.authenticate(None, "legacy", "plaintext")
