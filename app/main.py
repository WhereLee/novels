import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from .api.routers import auth, chat, conversations, events, system
from .api.routers import jobs as jobs_router
from .core import metrics
from .core.config import ROOT, settings
from .core.db import SessionLocal, engine
from .core.errors import ServiceError
from .core.logging import request_id_var, setup_logging
from .core.redis import redis
from .services import jobs as job_service

setup_logging()
logger = logging.getLogger("novels.api")

WEB_DIST = ROOT / "web" / "dist"


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    await redis.ping()
    stop_event = asyncio.Event()
    consumer = asyncio.create_task(job_service.consumer_loop(stop_event))
    logger.info("startup complete")
    yield
    stop_event.set()
    consumer.cancel()
    with suppress(asyncio.CancelledError):
        await consumer
    await redis.aclose()
    await engine.dispose()
    logger.info("shutdown complete")


app = FastAPI(title="novels", lifespan=lifespan)


@app.exception_handler(ServiceError)
async def service_error_handler(_: Request, exc: ServiceError):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


@app.middleware("http")
async def observability(request: Request, call_next):
    rid = uuid.uuid4().hex[:12]
    token = request_id_var.set(rid)
    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("api_error %s %s", request.method, request.url.path)
        request_id_var.reset(token)
        raise
    duration = int((time.monotonic() - start) * 1000)
    path = request.url.path
    if not path.startswith("/assets") and path != "/metrics":
        route = request.scope.get("route")
        path_label = getattr(route, "path", None) or path
        status_label = str(response.status_code)
        metrics.API_REQUESTS.labels(request.method, path_label, status_label).inc()
        metrics.API_DURATION.labels(request.method, path_label).observe(duration / 1000)
        level = logging.WARNING if response.status_code >= 400 else logging.INFO
        logger.log(
            level,
            "api %s %s -> %d (%dms)",
            request.method,
            path,
            response.status_code,
            duration,
        )
        if duration >= settings.slow_request_ms:
            logger.warning(
                "slow_request %s %s -> %d (%dms, threshold=%dms)",
                request.method,
                path,
                response.status_code,
                duration,
                settings.slow_request_ms,
            )
    response.headers["X-Request-ID"] = rid
    if path.startswith("/assets") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    request_id_var.reset(token)
    return response


@app.middleware("http")
async def same_origin_guard(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin:
            if urlsplit(origin).netloc != urlsplit(settings.app_origin).netloc:
                return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)


app.include_router(auth.router)
app.include_router(system.router)
app.include_router(conversations.router)
app.include_router(jobs_router.router)
app.include_router(events.router)
app.include_router(chat.router)


if WEB_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
async def spa(path: str):
    if path.startswith("api"):
        raise ServiceError("Not Found", 404)
    if path:
        file = WEB_DIST / path
        if file.is_file():
            return FileResponse(file)
    index = WEB_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    raise ServiceError("前端尚未构建：cd web && npm run build", 404)
