import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db import get_session
from ...core.errors import ServiceError
from ...models import Conversation
from ...repositories import compressions as compressions_repo
from ...repositories import conversations as conversations_repo
from ...repositories import messages as messages_repo
from ...schemas import CompressRequest, ConversationPatch
from ...schemas.serializers import conv_dict, msg_dict
from ...services import compression, event_bus, jobs
from ..deps import current_user

router = APIRouter()


async def _owned(session: AsyncSession, user, cid: str) -> Conversation:
    try:
        conv_id = uuid.UUID(cid)
    except ValueError:
        raise ServiceError("会话不存在", 404) from None
    conv = await conversations_repo.get_owned(session, conv_id, user.id)
    if conv is None:
        raise ServiceError("会话不存在", 404)
    return conv


@router.get("/api/conversations")
async def list_conversations(
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    rows = await conversations_repo.list_for_user(session, user.id)
    return {"conversations": [conv_dict(c) for c in rows]}


@router.patch("/api/conversations/{cid}")
async def patch_conversation(
    cid: str,
    body: ConversationPatch,
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await _owned(session, user, cid)
    conversations_repo.apply_patch(
        session,
        conv,
        title=body.title,
        model=body.model,
        auto_compress=body.auto_compress,
        context_limit=body.context_limit,
    )
    await session.commit()
    await session.refresh(conv)
    payload = conv_dict(conv)
    await event_bus.publish(
        str(user.id), {"type": "conversation.updated", "conversation": payload}
    )
    return {"conversation": payload}


@router.delete("/api/conversations/{cid}")
async def remove_conversation(
    cid: str,
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await _owned(session, user, cid)
    await conversations_repo.remove(session, conv)
    await session.commit()
    await event_bus.publish(
        str(user.id), {"type": "conversation.deleted", "id": str(conv.id)}
    )
    return {"ok": True}


@router.get("/api/conversations/{cid}/messages")
async def messages(
    cid: str,
    limit: int = Query(100, ge=1, le=500),
    before_id: int | None = Query(None),
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await _owned(session, user, cid)
    rows, has_more = await messages_repo.page(session, conv.id, limit, before_id)
    tin, tout, count = await messages_repo.totals(session, conv.id)
    context_estimate = await compression.estimate_context_tokens(session, conv)
    last_kind = await compressions_repo.last_kind(session, conv.id)
    return {
        "conversation": conv_dict(conv),
        "summary": conv.summary,
        "summary_until_id": conv.summary_until_id,
        "messages": [msg_dict(m) for m in rows],
        "totals": {"tokens_in": tin, "tokens_out": tout, "message_count": count},
        "has_more": has_more,
        "context_estimate": context_estimate,
        "last_compression_kind": last_kind,
    }


@router.post("/api/conversations/{cid}/compress")
async def compress_endpoint(
    cid: str,
    body: CompressRequest,
    user=Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await _owned(session, user, cid)
    job_id, queued = await jobs.enqueue(
        str(conv.id), str(user.id), "manual", body.keep_tokens
    )
    return JSONResponse(
        {"ok": True, "job_id": job_id, "queued": queued}, status_code=202
    )
