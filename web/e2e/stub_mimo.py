"""Local OpenAI-compatible stub used by the Playwright E2E suite.

Never talks to the real MiMo upstream and never produces cost.

Endpoints:
  GET  /v1/models            -> mimo-v2.6-pro / mimo-v2.6-flash
  POST /v1/chat/completions  -> stream=true : reasoning_content frames, then
                                content frames, a usage frame and [DONE]
                                stream=false: structured Markdown summary

Run: <repo>/.venv/Scripts/python.exe web/e2e/stub_mimo.py
"""

import asyncio
import json
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI(title="novels-e2e-stub")

MODELS = ["mimo-v2.6-pro", "mimo-v2.6-flash"]
STUB_MODEL = "mimo-test"
LONG_MARKER = "【长文回复结束标记】"
SHORT_MARKER = "【短回复结束标记】"
SUMMARY_MARKER = "测试摘要要点"

SUMMARY_MD = """## 对话摘要

### 主题与目标
- 用户围绕一段长文提出了结构化梳理请求。

### 已确认的事实与结论
- 测试摘要要点：文中给出了背景、结论、方法、风险与下一步建议。
- 长文的关键信息已压缩保存，原始消息仍保留在数据库中。

### 用户的偏好与指令
- 偏好结构化的 Markdown 输出，要求保留关键数字与专有名词。

### 进行中的任务
- 继续围绕长文补充问题并展开细节。

### 下一步待办
- 视需要按小节展开说明。
"""

LONG_PARAGRAPHS = [
    "关于你提交的长文，我按结构梳理如下。以下内容只基于文中出现的信息，不做额外推测；如需展开某一节，可以继续追问。",
    "一、主题与背景。材料围绕一个核心议题展开：先交代背景、动因与约束条件，再进入具体做法。叙述顺序清晰，时间线与因果关系基本一致，读者可以逐段理解作者的意图与取舍。",
    "二、事实与结论。文中给出的关键事实包括：目标已经明确、主要路径已经确定、执行过程中存在两类风险。据此得到的结论是：先做小范围验证，再逐步扩大范围，同时保留回退方案，避免一次性投入过大。",
    "三、方法与步骤。建议把工作拆成四步：第一步界定范围与验收标准；第二步准备最小可用的材料与工具；第三步按周迭代并记录偏差；第四步复盘并固化流程。每一步都应有明确的责任人、时间点和可检查的产出物。",
    "四、风险与对策。主要风险有三类：信息不完整导致误判，资源不足导致延期，外部条件变化导致方案失效。对应的对策分别是：提前核对数据来源，预留缓冲时间与备用资源，设置触发条件并定期回顾。",
    "五、沟通与协作。跨角色的协作需要统一术语与节奏：用同一份文档记录决策，用固定的例会同步进展，用简短的周报暴露风险。遇到分歧时，先回到目标与约束，再讨论方案细节，避免在细枝末节上消耗时间。",
    "六、度量与复盘。建议设定三类指标：进度指标、质量指标、成本指标。进度指标关注里程碑完成率；质量指标关注返工次数与问题密度；成本指标关注投入与产出比。每轮结束后用半小时复盘，把有效的做法写进清单。",
    "七、下一步建议。先确认目标与验收标准，再补齐关键数据，随后启动小范围试点。试点期间保持信息透明，及时记录假设与验证结果；如果验证通过，再按既定节奏扩大范围，并同步更新文档与流程。",
    "八、补充说明。以上梳理以结构清晰为优先，省略了部分细节。如果文中有特别强调的数字、专有名词或引用，请以原文为准；需要我按某一节继续展开时，直接指出小节编号即可。",
]

REASONING_FRAMES = [
    "先理解用户意图：这条消息需要结构化地梳理要点。",
    "计划：先概括主题与背景，再分点给出结论、方法与风险，最后说明下一步建议。",
]

PROMPT_TOKENS = 1500
COMPLETION_TOKENS = 500


def long_reply() -> str:
    body = "\n\n".join(LONG_PARAGRAPHS).strip()
    while len(body) < 820:
        body += "\n\n补充：以上内容为结构化梳理，如需更细的条目可以继续说明。"
    return body + "\n\n" + LONG_MARKER


def short_reply() -> str:
    return "收到。已根据你的消息生成简短回复，测试用文本到此结束。" + SHORT_MARKER


def _now() -> int:
    return int(time.time())


def _chunk(model: str, delta: dict, finish_reason=None) -> dict:
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion.chunk",
        "created": _now(),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _usage_chunk(model: str) -> dict:
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion.chunk",
        "created": _now(),
        "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": PROMPT_TOKENS,
            "completion_tokens": COMPLETION_TOKENS,
            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
        },
    }


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _is_slow(messages: list) -> bool:
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content") or ""
            return isinstance(content, str) and "慢速" in content
    return False


def _is_long(messages: list) -> bool:
    # Only the latest user turn decides the reply length: older turns (and the
    # compression summary) may legitimately contain the keyword as well.
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content") or ""
            return isinstance(content, str) and "长文" in content
    return False


@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": 0, "owned_by": "novels-e2e-stub"}
            for m in MODELS
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model") or STUB_MODEL
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))

    if not stream:
        # compression summary path
        await asyncio.sleep(1.5)
        return {
            "id": "chatcmpl-stub-summary",
            "object": "chat.completion",
            "created": _now(),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": SUMMARY_MD},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "total_tokens": 1500,
            },
        }

    reply = long_reply() if _is_long(messages) else short_reply()
    chunk_delay = 0.25 if _is_slow(messages) else 0.02

    async def gen():
        yield _sse(_chunk(model, {"role": "assistant", "content": ""}))
        for frame in REASONING_FRAMES:
            yield _sse(_chunk(model, {"reasoning_content": frame}))
            await asyncio.sleep(0.3)
        for i in range(0, len(reply), 60):
            yield _sse(_chunk(model, {"content": reply[i : i + 60]}))
            await asyncio.sleep(chunk_delay)
        yield _sse(_chunk(model, {}, finish_reason="stop"))
        yield _sse(_usage_chunk(model))
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=9100, log_level="info")
