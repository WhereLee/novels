"""Unit tests for the LLM adapter (no network: the OpenAI client is stubbed)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

from app.core.config import settings
from app.services import llm


def _response(status: int, message: str = "boom") -> httpx.Response:
    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    return httpx.Response(status, request=request, json={"error": {"message": message}})


def status_error(status: int, message: str = "boom") -> APIStatusError:
    return APIStatusError(message, response=_response(status, message), body=None)


class FakeCompletions:
    def __init__(self, results):
        self.results = list(results)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class FakeClient:
    def __init__(self, results=(), models=()):
        self.chat = SimpleNamespace(completions=FakeCompletions(results))
        self._models = list(models)

        async def list_models():
            return SimpleNamespace(data=[SimpleNamespace(id=m) for m in self._models])

        self.models = SimpleNamespace(list=list_models)


class TestClientFactory:
    def test_builds_openai_compatible_client(self):
        client = llm.client()
        assert isinstance(client, AsyncOpenAI)
        assert str(client.base_url).startswith("http")
        assert client.api_key

    def test_missing_key_falls_back_placeholder(self, monkeypatch):
        monkeypatch.setattr(
            llm,
            "settings",
            SimpleNamespace(api_key="", base_url=settings.base_url, model_default="m"),
        )
        assert llm.client().api_key == "not-set"


class TestListUpstreamModels:
    async def test_returns_sorted_ids(self, monkeypatch):
        fake = FakeClient(models=["zeta", "alpha", "mid"])
        monkeypatch.setattr(llm, "client", lambda: fake)

        assert await llm.list_upstream_models() == ["alpha", "mid", "zeta"]

    async def test_returns_empty_on_failure(self, monkeypatch):
        def broken():
            raise RuntimeError("no network")

        monkeypatch.setattr(llm, "client", broken)
        assert await llm.list_upstream_models() == []


class TestStreamChat:
    async def test_requests_usage_frames(self, monkeypatch):
        fake = FakeClient(results=["stream-obj"])
        monkeypatch.setattr(llm, "client", lambda: fake)

        result = await llm.stream_chat("m1", [{"role": "user", "content": "hi"}])
        assert result == "stream-obj"

        call = fake.chat.completions.calls[0]
        assert call["model"] == "m1"
        assert call["stream"] is True
        assert call["stream_options"] == {"include_usage": True}

    async def test_retries_without_usage_on_400(self, monkeypatch):
        fake = FakeClient(results=[status_error(400, "bad option"), "stream-obj"])
        monkeypatch.setattr(llm, "client", lambda: fake)

        result = await llm.stream_chat("m1", [{"role": "user", "content": "hi"}])
        assert result == "stream-obj"

        first, second = fake.chat.completions.calls
        assert first["stream_options"] == {"include_usage": True}
        assert "stream_options" not in second
        assert second["stream"] is True

    async def test_reraises_other_status_errors(self, monkeypatch):
        fake = FakeClient(results=[status_error(500)])
        monkeypatch.setattr(llm, "client", lambda: fake)

        with pytest.raises(APIStatusError) as excinfo:
            await llm.stream_chat("m1", [])
        assert excinfo.value.status_code == 500


class TestDescribeError:
    def test_authentication(self):
        err = AuthenticationError("bad", response=_response(401), body=None)
        assert "API Key" in llm.describe_error(err)

    def test_rate_limit(self):
        err = RateLimitError("slow", response=_response(429), body=None)
        assert "429" in llm.describe_error(err)

    def test_connection(self):
        err = APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:9/v1"))
        assert "MiMo" in llm.describe_error(err)

    def test_status_error_includes_code(self):
        text = llm.describe_error(status_error(502, "upstream died"))
        assert "502" in text
        assert "upstream died" in text

    def test_generic_error(self):
        text = llm.describe_error(ValueError("weird"))
        assert "ValueError" in text
        assert "weird" in text


class TestIsContextOverflow:
    @pytest.mark.parametrize(
        "message",
        ["context length exceeded", "maximum tokens", "too many tokens", "token limit"],
    )
    def test_detects_overflow_phrases(self, message):
        assert llm.is_context_overflow(status_error(400, message)) is True

    def test_400_without_keyword_is_not_overflow(self):
        assert llm.is_context_overflow(status_error(400, "invalid model")) is False

    def test_non_400_status_is_not_overflow(self):
        assert llm.is_context_overflow(status_error(500, "context length")) is False

    def test_plain_exception_is_not_overflow(self):
        assert llm.is_context_overflow(RuntimeError("context length")) is False
