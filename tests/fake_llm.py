"""Helpers for fake OpenAI-compatible streaming responses.

The real MiMo API is never contacted: tests monkeypatch
``app.services.llm.stream_chat`` (and ``app.services.compression.llm.client``
where needed) with the objects below.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

DEFAULT_USAGE = (11, 22)


def make_usage(prompt_tokens: int = 11, completion_tokens: int = 22) -> Any:
    return SimpleNamespace(
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
    )


def make_chunk(
    reasoning: str | None = None,
    content: str | None = None,
    usage: Any = None,
) -> Any:
    """One OpenAI-style stream chunk.

    A chunk with neither reasoning nor content is the terminal
    ``choices == []`` usage frame.
    """
    has_choice = reasoning is not None or content is not None
    choices = []
    if has_choice:
        delta = SimpleNamespace(reasoning_content=reasoning, content=content, role=None)
        choices = [SimpleNamespace(index=0, delta=delta, finish_reason=None)]
    return SimpleNamespace(choices=choices, usage=usage)


def default_chunks(
    reasoning: str = "先想一想", content1: str = "你好", content2: str = "，世界"
) -> list[Any]:
    return [
        make_chunk(reasoning=reasoning),
        make_chunk(content=content1),
        make_chunk(content=content2),
        make_chunk(usage=make_usage(*DEFAULT_USAGE)),
    ]


class FakeStream:
    """Async context manager / async iterator mimicking the SDK stream."""

    def __init__(
        self,
        chunks: list[Any],
        error: BaseException | None = None,
        error_after: int | None = None,
    ) -> None:
        self.chunks = list(chunks)
        self.error = error
        self.error_after = error_after
        self.index = 0
        self.entered = False
        self.exited = False
        self.consumed = 0

    async def __aenter__(self) -> FakeStream:
        self.entered = True
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        self.exited = True
        return False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> Any:
        if self.error is not None and self.index == self.error_after:
            raise self.error
        if self.index >= len(self.chunks):
            raise StopAsyncIteration
        item = self.chunks[self.index]
        self.index += 1
        self.consumed += 1
        return item


class FakeLLM:
    """Fixture-friendly recorder that patches ``llm.stream_chat``."""

    def __init__(self, monkeypatch) -> None:
        self._monkeypatch = monkeypatch
        self.calls: list[dict[str, Any]] = []
        self.streams: list[FakeStream] = []

    def use(
        self,
        chunks: list[Any] | None = None,
        *,
        usage: Any = None,
        with_usage: bool = True,
        error: BaseException | None = None,
        error_after: int | None = None,
    ) -> FakeStream:
        if chunks is None:
            frame = make_chunk(usage=usage if usage is not None else make_usage())
            chunks = [
                make_chunk(reasoning="先想一想"),
                make_chunk(content="你好"),
                make_chunk(content="，世界"),
                frame,
            ]
        elif with_usage and usage is not False:
            chunks = [*chunks, make_chunk(usage=usage or make_usage())]
        stream = FakeStream(list(chunks), error=error, error_after=error_after)
        self.streams.append(stream)

        from app.services import llm

        async def fake_stream_chat(model: str, messages: list[dict]):
            self.calls.append({"model": model, "messages": list(messages)})
            return stream

        self._monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)
        return stream
