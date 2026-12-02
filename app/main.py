import asyncio
import json
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import db, llm
from .config import ROOT, settings
from .schemas import ChatRequest, ConversationPatch

WEB_DIST = ROOT / "web" / "dist"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="novels", lifespan=lifespan)


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def make_title(text: str) -> str:
    t = " ".join(text.strip().split())
    return t[:20] + ("…" if len(t) > 20 else "")


@app.get("/api/health")
async def health():
    return {"ok": True, "has_key": bool(settings.api_key)}


@app.get("/api/models")
async def models():
    configured = [settings.model_default, settings.model_alt]
    upstream = await llm.list_upstream_models()
    if upstream:
        present = [m for m in configured if m in upstream]
        if present:
            default = (
                settings.model_default
                if settings.model_default in present
                else present[0]
            )
            return {"models": present, "default": default, "source": "upstream"}
    return {"models": configured, "default": configured[0], "source": "fallback"}


@app.get("/api/conversations")
async def conversations():
    return {"conversations": db.list_conversations()}


@app.patch("/api/conversations/{cid}")
async def patch_conversation(cid: str, body: ConversationPatch):
    conv = db.update_conversation(cid, title=body.title, model=body.model)
    if conv is None:
        raise HTTPException(404, "会话不存在")
    return {"conversation": conv}


@app.delete("/api/conversations/{cid}")
async def remove_conversation(cid: str):
    if not db.delete_conversation(cid):
        raise HTTPException(404, "会话不存在")
    return {"ok": True}


@app.get("/api/conversations/{cid}/messages")
async def messages(cid: str):
    conv = db.get_conversation(cid)
    if conv is None:
        raise HTTPException(404, "会话不存在")
    return {
        "conversation": conv,
        "messages": db.list_messages(cid),
        "totals": db.token_totals(cid),
    }


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    if not settings.api_key:
        raise HTTPException(400, "尚未配置 MIMO_API_KEY，请在 .env 中填入后重启服务")
    content = req.content.strip()
    if not content:
        raise HTTPException(400, "消息不能为空")

    conv = None
    if req.conversation_id:
        conv = db.get_conversation(req.conversation_id)
        if conv is None:
            raise HTTPException(404, "会话不存在")
    model = req.model or (conv["model"] if conv else settings.model_default)

    if conv is None:
        conv = db.create_conversation(make_title(content), model)
    elif req.model and req.model != conv["model"]:
        conv = db.update_conversation(conv["id"], model=req.model) or conv

    user_msg_id = db.add_message(conv["id"], "user", content)
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in db.list_messages(conv["id"])
    ]

    async def event_stream():
        yield sse({"type": "meta", "conversation": conv, "user_message_id": user_msg_id})
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tokens_in: int | None = None
        tokens_out: int | None = None
        t_reasoning: float | None = None
        t_content: float | None = None
        try:
            stream = await llm.stream_chat(model, history)
            async with stream:
                async for chunk in stream:
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        rc = getattr(delta, "reasoning_content", None)
                        if rc:
                            if t_reasoning is None:
                                t_reasoning = time.monotonic()
                            reasoning_parts.append(rc)
                            yield sse({"type": "reasoning", "text": rc})
                        text = getattr(delta, "content", None)
                        if text:
                            if t_content is None:
                                t_content = time.monotonic()
                            content_parts.append(text)
                            yield sse({"type": "delta", "text": text})
                    usage = getattr(chunk, "usage", None)
                    if usage:
                        tokens_in = usage.prompt_tokens
                        tokens_out = usage.completion_tokens
        except asyncio.CancelledError:
            _persist_partial(
                conv["id"],
                content_parts,
                reasoning_parts,
                t_reasoning,
                t_content,
                tokens_in,
                tokens_out,
            )
            raise
        except Exception as e:
            _persist_partial(
                conv["id"],
                content_parts,
                reasoning_parts,
                t_reasoning,
                t_content,
                tokens_in,
                tokens_out,
            )
            yield sse({"type": "error", "message": llm.describe_error(e)})
            return

        text = "".join(content_parts)
        reasoning = "".join(reasoning_parts)
        if not text and not reasoning:
            yield sse({"type": "error", "message": "模型没有返回内容，再试一次"})
            return
        mid = db.add_message(
            conv["id"],
            "assistant",
            text,
            tokens_in,
            tokens_out,
            reasoning or None,
            _reasoning_ms(t_reasoning, t_content),
        )
        yield sse(
            {
                "type": "done",
                "message_id": mid,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
            }
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _reasoning_ms(
    t_reasoning: float | None, t_content: float | None
) -> int | None:
    if t_reasoning is None:
        return None
    end = t_content if t_content is not None else time.monotonic()
    return max(0, int((end - t_reasoning) * 1000))


def _persist_partial(
    cid: str,
    parts: list[str],
    reasoning_parts: list[str],
    t_reasoning: float | None,
    t_content: float | None,
    tokens_in: int | None,
    tokens_out: int | None,
) -> None:
    text = "".join(parts)
    reasoning = "".join(reasoning_parts)
    if text or reasoning:
        db.add_message(
            cid,
            "assistant",
            text,
            tokens_in,
            tokens_out,
            reasoning or None,
            _reasoning_ms(t_reasoning, t_content),
        )


if WEB_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
async def spa(path: str):
    if path.startswith("api"):
        raise HTTPException(404)
    if path:
        file = WEB_DIST / path
        if file.is_file():
            return FileResponse(file)
    index = WEB_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    raise HTTPException(404, "前端尚未构建：cd web && npm run build")
