from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core import metrics
from ...core.config import settings
from ...core.db import SessionLocal
from ...core.redis import redis
from ...services import llm
from ..deps import current_user

router = APIRouter()


@router.get("/metrics", include_in_schema=False)
async def metrics_endpoint():
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


@router.get("/api/health")
async def health():
    db_ok = True
    redis_ok = True
    try:
        async with SessionLocal() as s:
            await s.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    try:
        await redis.ping()
    except Exception:
        redis_ok = False
    return {
        "ok": db_ok and redis_ok,
        "db": db_ok,
        "redis": redis_ok,
        "has_key": bool(settings.api_key),
    }


@router.get("/api/models")
async def models(user=Depends(current_user)):
    configured = [settings.model_default, settings.model_alt]
    upstream = await llm.list_upstream_models()
    budget = {
        "context_budget": settings.context_budget,
        "context_trigger": int(
            settings.context_budget * settings.context_trigger_ratio
        ),
    }
    if upstream:
        present = [m for m in configured if m in upstream]
        if present:
            default = (
                settings.model_default
                if settings.model_default in present
                else present[0]
            )
            return {
                "models": present,
                "default": default,
                "source": "upstream",
                **budget,
            }
    return {
        "models": configured,
        "default": configured[0],
        "source": "fallback",
        **budget,
    }
