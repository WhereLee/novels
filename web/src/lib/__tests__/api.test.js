// api 层单元测试:覆盖 jsonFetch 错误映射、getMessages 参数构造、
// streamChat SSE 分片解析与错误路径、compressConversation 请求形态。
// 通过 vi.stubGlobal 替换全局 fetch,不依赖真实后端;不使用定时器/sleep。
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, streamChat } from "../api.js";

const encoder = new TextEncoder();

function mockFetch(impl) {
  const fetchMock = vi.fn(impl);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function jsonOk(body, status = 200) {
  return { ok: true, status, json: () => Promise.resolve(body) };
}

function jsonError(body, status) {
  return { ok: false, status, json: () => Promise.resolve(body) };
}

function nonJsonError(status) {
  // 模拟 HTML/纯文本错误页:res.json() 解析失败
  return {
    ok: false,
    status,
    json: () => Promise.reject(new SyntaxError("Unexpected token < in JSON")),
  };
}

function streamResponse(chunks) {
  const body = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
  });
  return { ok: true, status: 200, body };
}

// 一次性喂入预置分片(全部同步入队,解析器仍逐 chunk 消费),无时序依赖。
async function collectEvents(chunks) {
  const events = [];
  mockFetch(() => Promise.resolve(streamResponse(chunks)));
  await streamChat({
    conversationId: 1,
    content: "hello",
    model: "test-model",
    onEvent: (event) => events.push(event),
  });
  return events;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("jsonFetch 错误映射(经 api.listConversations / api.me 驱动)", () => {
  it("非 2xx 且 JSON body 含 detail → message=detail,status=HTTP 码", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonError({ detail: "未登录" }, 401)))
    );

    const err = await api.listConversations().catch((e) => e);

    expect(err).toBeInstanceOf(Error);
    expect(err.message).toBe("未登录");
    expect(err.status).toBe(401);
  });

  it("非 2xx 且非 JSON 响应体 → message=`HTTP <code>`", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(nonJsonError(502)));

    const err = await api.me().catch((e) => e);

    expect(fetchMock.mock.calls[0][0]).toBe("/api/auth/me");
    expect(err).toBeInstanceOf(Error);
    expect(err.message).toBe("HTTP 502");
    expect(err.status).toBe(502);
  });

  it("非 2xx 且 JSON body 无 detail → 回退 message=`HTTP <code>`", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonError({ error: "conflict" }, 409)))
    );

    await expect(api.listConversations()).rejects.toMatchObject({
      message: "HTTP 409",
      status: 409,
    });
  });

  it("2xx → 返回解析后的 JSON", async () => {
    const payload = [
      { id: 1, title: "第一篇" },
      { id: 2, title: "第二篇" },
    ];
    mockFetch(() => Promise.resolve(jsonOk(payload)));

    await expect(api.listConversations()).resolves.toEqual(payload);
  });
});

describe("getMessages 参数构造", () => {
  it("默认 limit=100 且不含 before_id", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk([])));

    await api.getMessages(3);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/conversations/3/messages?limit=100"
    );
  });

  it("传入 {limit:2, beforeId:7} → limit=2&before_id=7", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk([])));

    await api.getMessages(3, { limit: 2, beforeId: 7 });

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/conversations/3/messages?limit=2&before_id=7"
    );
  });

  it("beforeId=null 时不出现 before_id", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk([])));

    await api.getMessages(3, { limit: 2, beforeId: null });

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/conversations/3/messages?limit=2"
    );
  });
});

describe("streamChat SSE 解析", () => {
  it("跨 chunk 碎片:边界落在两 chunk 之间、多事件同 chunk、data 非事件首行,顺序与 payload 正确", async () => {
    const chunks = [
      // 第一个事件完整 + 下一事件 data 行前两个字节(事件边界与 data 关键字都被切开)
      encoder.encode(
        'event: meta\ndata: {"type":"meta","conversation_id":9}\n\nda'
      ),
      // 续上 data: 行;本 chunk 含一个完整事件,并在末尾留下下一事件的 event/id 行
      encoder.encode(
        'ta: {"type":"delta","text":"Hel"}\n\nevent: delta\nid: 2\n'
      ),
      // data 行不是事件首行;同一 chunk 含两个完整事件,且以 \n\n 结束于流末尾
      encoder.encode(
        'data: {"type":"delta","text":"lo"}\n\ndata: {"type":"done"}\n\n'
      ),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([
      { type: "meta", conversation_id: 9 },
      { type: "delta", text: "Hel" },
      { type: "delta", text: "lo" },
      { type: "done" },
    ]);
  });

  it("非 data 行(注释/event/id/retry/空行)被忽略,仅解析 `data: ` 行", async () => {
    const chunks = [
      encoder.encode(
        ": keep-alive\n\nevent: delta\nid: 7\nretry: 1500\ndata: {\"type\":\"delta\",\"text\":\"ok\"}\n\n\n\n"
      ),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "delta", text: "ok" }]);
  });

  it("非法 JSON 的 data 行被忽略且不阻断后续事件", async () => {
    const chunks = [
      encoder.encode('data: not-json\n\ndata: {"type":"done"}\n\n'),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "done" }]);
  });

  it("UTF-8 多字节字符被 chunk 边界从中间切开也能正确解码", async () => {
    const bytes = encoder.encode(
      'data: {"type":"delta","text":"你好世界"}\n\n'
    );
    // 定位首个非 ASCII 字节(3 字节字符的首字节),在它的后继处切开 → 字符跨 chunk
    const firstHighByte = bytes.findIndex((b) => b >= 0x80);
    const splitAt = firstHighByte + 1;
    const chunks = [bytes.slice(0, splitAt), bytes.slice(splitAt)];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "delta", text: "你好世界" }]);
  });

  it("末尾事件终止符 \\n\\n 被拆到两个 chunk、流随即结束也能处理", async () => {
    const chunks = [
      encoder.encode('data: {"type":"done"}\n'),
      encoder.encode("\n"),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "done" }]);
  });

  it("行为锁定:流结束时 buffer 中未以空行终止的事件被丢弃(SSE 语义,见缺陷说明)", async () => {
    // 当前实现 done 后不 flush 残余 buffer;末尾未带 \n\n 的事件不会触发 onEvent。
    // 按 WHATWG SSE 规范 EOF 丢弃不完整事件是合规的,但若上游省略尾部空行会丢事件。
    const chunks = [
      encoder.encode('data: {"type":"meta"}\n\ndata: {"type":"done"}'),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "meta" }]);
  });

  it("SSE 规范允许 data: 后省略空格,两种写法都会被解析", async () => {
    const chunks = [
      encoder.encode('data:{"type":"no-space"}\n\ndata: {"type":"real"}\n\n'),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "no-space" }, { type: "real" }]);
  });

  it("同一事件的多条 data: 行按规范以换行拼接后解析", async () => {
    const chunks = [
      encoder.encode('data: {"type":"delta",\ndata: "text":"分段"}\n\n'),
    ];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "delta", text: "分段" }]);
  });

  it("CRLF 行结尾同样按空行分帧", async () => {
    const chunks = [encoder.encode('data: {"type":"done"}\r\n\r\n')];

    const events = await collectEvents(chunks);

    expect(events).toEqual([{ type: "done" }]);
  });

  it("仅含注释/event/id 行的块不触发 onEvent", async () => {
    const chunks = [encoder.encode(": keepalive\nevent: ping\nid: 9\n\n")];

    const events = await collectEvents(chunks);

    expect(events).toEqual([]);
  });
});

describe("streamChat 错误路径", () => {
  it("HTTP 400 且 JSON detail → 抛出 Error(detail) 且 err.status === 400", async () => {
    mockFetch(() => Promise.resolve(jsonError({ detail: "模型不可用" }, 400)));

    const err = await streamChat({
      conversationId: 1,
      content: "hi",
      model: "m",
      onEvent: () => {},
    }).catch((e) => e);

    expect(err).toBeInstanceOf(Error);
    expect(err.message).toBe("模型不可用");
    expect(err.status).toBe(400);
  });

  it("HTTP 500 且非 JSON 响应体 → 抛出 message=`HTTP 500`", async () => {
    mockFetch(() => Promise.resolve(nonJsonError(500)));

    await expect(
      streamChat({ conversationId: 1, content: "hi", model: "m", onEvent: () => {} })
    ).rejects.toMatchObject({ message: "HTTP 500" });
  });

  it("controller.abort() → promise 以 name === \"AbortError\" 拒绝", async () => {
    const controller = new AbortController();
    let streamController;
    // 永不结束的流;abort 时让挂起的 reader.read() 以 AbortError 拒绝,模拟原生 fetch 行为
    const body = new ReadableStream({
      start(c) {
        streamController = c;
      },
    });
    mockFetch((url, options) => {
      options.signal.addEventListener("abort", () => {
        streamController.error(
          new DOMException("The operation was aborted.", "AbortError")
        );
      });
      return Promise.resolve({ ok: true, status: 200, body });
    });

    // 先行挂好拒绝分支,避免未处理拒绝告警;用首个事件确定读取已开始(无 sleep)
    let resolveFirstEvent;
    const firstEvent = new Promise((resolve) => {
      resolveFirstEvent = resolve;
    });
    const settled = streamChat({
      conversationId: 1,
      content: "hi",
      model: "m",
      signal: controller.signal,
      onEvent: (event) => {
        if (event.type === "delta") resolveFirstEvent(event);
      },
    }).then(
      () => {
        throw new Error("streamChat 不应正常完成");
      },
      (e) => e
    );

    streamController.enqueue(
      encoder.encode('data: {"type":"delta","text":"继续"}\n\n')
    );
    await firstEvent;
    controller.abort();

    const err = await settled;
    // jsdom 的 DOMException 不一定继承测试环境的 Error,按任务口径断言 name
    expect(err).toBeTruthy();
    expect(err.name).toBe("AbortError");
  });
});

describe("compressConversation 请求形态", () => {
  it("默认 → POST,body 为 {\"keep_tokens\": null}", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk({ ok: true })));

    await api.compressConversation(7);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/conversations/7/compress");
    expect(options.method).toBe("POST");
    expect(options.headers).toEqual({ "Content-Type": "application/json" });
    expect(options.body).toBe('{"keep_tokens":null}');
  });

  it("指定 keepTokens=512 → body 为 {\"keep_tokens\":512}", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk({ ok: true })));

    await api.compressConversation(7, 512);

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/conversations/7/compress");
    expect(options.method).toBe("POST");
    expect(options.headers).toEqual({ "Content-Type": "application/json" });
    expect(JSON.parse(options.body)).toEqual({ keep_tokens: 512 });
  });

  it("keepTokens=0 不会被隐式转成 null(?? 语义)", async () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonOk({ ok: true })));

    await api.compressConversation(7, 0);

    const [, options] = fetchMock.mock.calls[0];
    expect(JSON.parse(options.body)).toEqual({ keep_tokens: 0 });
  });
});
