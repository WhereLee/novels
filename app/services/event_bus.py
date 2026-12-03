import json
from typing import Any, cast

from ..core.redis import redis

STREAM_PREFIX = "novels:events:"
STREAM_MAXLEN = 500


def _key(user_id: str) -> str:
    return STREAM_PREFIX + user_id


async def publish(user_id: str, event: dict[str, Any]) -> None:
    await redis.xadd(
        _key(user_id),
        {"type": event["type"], "data": json.dumps(event, ensure_ascii=False)},
        maxlen=STREAM_MAXLEN,
        approximate=True,
    )


async def earliest_id(user_id: str) -> str | None:
    try:
        info = await redis.xinfo_stream(_key(user_id))
    except Exception:
        return None
    first = info.get("first-entry") if isinstance(info, dict) else None
    if not first:
        return None
    return first[0]


def compare_ids(a: str, b: str) -> int:
    """Compare two redis stream ids like ``1700000000000-0``."""
    am, _, aseq = a.partition("-")
    bm, _, bseq = b.partition("-")
    left = (int(am), int(aseq or 0))
    right = (int(bm), int(bseq or 0))
    return (left > right) - (left < right)


async def read(user_id: str, last_id: str, block_ms: int = 15000):
    resp = cast(
        Any, await redis.xread({_key(user_id): last_id}, block=block_ms, count=100)
    )
    if not resp:
        return []
    _, entries = resp[0]
    out = []
    for entry_id, fields in entries:
        try:
            out.append((entry_id, json.loads(fields["data"])))
        except (KeyError, json.JSONDecodeError):
            continue
    return out
