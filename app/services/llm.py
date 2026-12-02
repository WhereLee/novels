from typing import Any, cast

from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

from ..core.config import settings


def client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=settings.api_key or "not-set",
        base_url=settings.base_url,
        timeout=180.0,
        max_retries=1,
    )


async def list_upstream_models() -> list[str]:
    try:
        resp = await client().models.list()
        return sorted(m.id for m in resp.data)
    except Exception:
        return []


async def stream_chat(model: str, messages: list[dict]):
    c = client()
    try:
        return await c.chat.completions.create(
            model=model,
            messages=cast(Any, messages),
            stream=True,
            stream_options={"include_usage": True},
        )
    except APIStatusError as e:
        if e.status_code == 400:
            return await c.chat.completions.create(
                model=model, messages=cast(Any, messages), stream=True
            )
        raise


def describe_error(e: Exception) -> str:
    if isinstance(e, AuthenticationError):
        return "API Key 无效，请检查 .env 里的 MIMO_API_KEY"
    if isinstance(e, RateLimitError):
        return "请求被限流（429），稍后再试"
    if isinstance(e, APIConnectionError):
        return "无法连接 MiMo 服务，请检查网络或 MIMO_BASE_URL"
    if isinstance(e, APIStatusError):
        return f"MiMo 返回错误 {e.status_code}: {str(e.message)[:300]}"
    return f"未知错误: {type(e).__name__}: {e}"


def is_context_overflow(e: Exception) -> bool:
    if not isinstance(e, APIStatusError) or e.status_code != 400:
        return False
    msg = (str(getattr(e, "message", "")) or str(e)).lower()
    return any(
        k in msg
        for k in ("context", "length", "maximum", "too many tokens", "token limit")
    )
