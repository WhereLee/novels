import asyncio
import json

import redis as redis_lib
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ...services import event_bus
from ..deps import current_user

router = APIRouter()


@router.get("/api/events")
async def event_stream(request: Request, user=Depends(current_user)):
    async def gen():
        cursor = request.headers.get("last-event-id") or "$"
        try:
            yield ": connected\n\n"
            if cursor not in ("", "$", "0", "0-0"):
                first = await event_bus.earliest_id(str(user.id))
                if first and event_bus.compare_ids(first, cursor) > 0:
                    payload = json.dumps(
                        {"type": "resync_required"}, ensure_ascii=False
                    )
                    yield f"data: {payload}\n\n"
                    cursor = "0"
            while True:
                try:
                    entries = await event_bus.read(str(user.id), cursor)
                except (
                    redis_lib.exceptions.TimeoutError,
                    redis_lib.exceptions.ConnectionError,
                ):
                    yield ": retry\n\n"
                    await asyncio.sleep(0.5)
                    continue
                if entries:
                    for entry_id, ev in entries:
                        cursor = entry_id
                        payload = json.dumps(ev, ensure_ascii=False)
                        yield f"id: {entry_id}\ndata: {payload}\n\n"
                else:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
