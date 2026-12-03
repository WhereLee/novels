import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { api, streamChat } from "../lib/api.js";
import Sidebar from "../features/conversations/Sidebar.jsx";
import Composer from "../features/chat/Composer.jsx";
import AuthScreen from "../features/auth/AuthScreen.jsx";
import Markdown from "../features/chat/Markdown.jsx";
import MessageRow from "../features/chat/MessageRow.jsx";
import ConfirmDialog from "../shared/ConfirmDialog.jsx";
import ContextMeter from "../features/context/ContextMeter.jsx";
import ThinkingBlock from "../features/chat/ThinkingBlock.jsx";
import { Menu } from "../shared/Icons.jsx";

const STARTERS = [
  "总结一下下面这段内容的关键点",
  "把这段文字改得更清晰、更简洁",
  "给我一个可执行的方案大纲",
];

const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

function mergeMessages(prev, incoming) {
  const base = prev.filter(
    (m) => !(typeof m.id === "string" && m.id.startsWith("local-"))
  );
  const map = new Map(base.map((m) => [m.id, m]));
  for (const m of incoming) map.set(m.id, m);
  return [...map.values()].sort((a, b) => a.id - b.id);
}

export default function App() {
  const [user, setUser] = useState(null);
  const [booting, setBooting] = useState(true);
  const [conversations, setConversations] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [totals, setTotals] = useState({ tokens_in: 0, tokens_out: 0, message_count: 0 });
  const [models, setModels] = useState([]);
  const [model, setModel] = useState(null);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState("");
  const [streamReasoning, setStreamReasoning] = useState("");
  const [phase, setPhase] = useState(null);
  const [busy, setBusy] = useState(false);
  const [remoteGen, setRemoteGen] = useState(null);
  const [remoteText, setRemoteText] = useState("");
  const [error, setError] = useState(null);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [budget, setBudget] = useState({
    context_budget: 650000,
    context_trigger: 520000,
  });
  const [compInfo, setCompInfo] = useState({
    summary: null,
    untilId: null,
    kind: null,
  });
  const [ctxEstimate, setCtxEstimate] = useState(0);
  const [compression, setCompression] = useState(null);
  const [summaryOpen, setSummaryOpen] = useState(false);
  const [confirmDialog, setConfirmDialog] = useState(null);
  const [hasMore, setHasMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);

  const abortRef = useRef(null);
  const busyRef = useRef(false);
  const convRef = useRef(null);
  const activeIdRef = useRef(null);
  const streamTextRef = useRef("");
  const streamReasoningRef = useRef("");
  const reasoningStartRef = useRef(null);
  const phaseRef = useRef(null);
  const streamTimerRef = useRef(null);
  const streamReasonTimerRef = useRef(null);
  const pendingScrollRef = useRef(null);
  const threadRef = useRef(null);
  const pinnedRef = useRef(true);

  const activeConv = conversations.find((c) => c.id === activeId) || null;
  const currentModel = model || activeConv?.model || models[0] || null;
  const isEmpty = !activeId && messages.length === 0 && !busy;
  const archived = compInfo.untilId
    ? messages.filter((m) => m.id <= compInfo.untilId)
    : [];
  const lastArchivedId = archived.length ? archived[archived.length - 1].id : null;
  const archivedCount = archived.length;
  const ctxBudget = activeConv?.context_limit || budget.context_budget;
  const ctxRatio = budget.context_budget
    ? budget.context_trigger / budget.context_budget
    : 0.8;
  const ctxTrigger = Math.round(ctxBudget * ctxRatio);
  const ctxUsed = ctxEstimate;
  const ctxPct = ctxBudget
    ? Math.min(100, Math.round((ctxUsed / ctxBudget) * 100))
    : 0;
  const remoteGenerating =
    !!remoteGen && remoteGen.conversationId === activeId && !busy;

  const refreshConversations = useCallback(async () => {
    try {
      const data = await api.listConversations();
      setConversations(data.conversations);
    } catch (e) {
      if (e.status === 401) setUser(null);
      else setError(e.message);
    }
  }, []);

  const refreshMessages = useCallback(async (id, { merge = true } = {}) => {
    if (!id) return;
    const data = await api.getMessages(id);
    setTotals(data.totals);
    setCompInfo({
      summary: data.summary,
      untilId: data.summary_until_id,
      kind: data.last_compression_kind || null,
    });
    setCtxEstimate(data.context_estimate ?? 0);
    if (merge) {
      setMessages((prev) => mergeMessages(prev, data.messages));
    } else {
      setMessages(data.messages);
      setHasMore(data.has_more);
    }
    setConversations((prev) => {
      const rest = prev.filter((c) => c.id !== id);
      return [data.conversation, ...rest];
    });
  }, []);

  const handleStaleConversation = useCallback((id) => {
    setConversations((prev) => prev.filter((c) => c.id !== id));
    if (activeIdRef.current === id) {
      activeIdRef.current = null;
      setActiveId(null);
      setMessages([]);
      setTotals({ tokens_in: 0, tokens_out: 0, message_count: 0 });
      setCompInfo({ summary: null, untilId: null, kind: null });
    setCtxEstimate(0);
    setCompression(null);
      setError("该会话已不存在，可能已在别处删除");
    }
  }, []);

  const handleServerEvent = useCallback(
    (ev) => {
      if (
        ev.type === "conversation.created" ||
        ev.type === "conversation.updated"
      ) {
        setConversations((prev) => {
          const rest = prev.filter((c) => c.id !== ev.conversation.id);
          return [ev.conversation, ...rest];
        });
      } else if (ev.type === "conversation.deleted") {
        handleStaleConversation(ev.id);
      } else if (ev.type === "chat.started") {
        if (!busyRef.current && activeIdRef.current === ev.conversation_id) {
          setRemoteGen({
            conversationId: ev.conversation_id,
            generationId: ev.generation_id,
          });
          setRemoteText("");
        }
      } else if (ev.type === "chat.delta") {
        if (!busyRef.current && activeIdRef.current === ev.conversation_id) {
          setRemoteGen((prev) =>
            prev && prev.generationId === ev.generation_id
              ? prev
              : {
                  conversationId: ev.conversation_id,
                  generationId: ev.generation_id,
                }
          );
          setRemoteText((prev) => prev + ev.text);
        }
      } else if (ev.type === "chat.completed") {
        setRemoteGen((prev) =>
          prev && prev.generationId === ev.generation_id ? null : prev
        );
        setRemoteText("");
        refreshConversations();
        if (!busyRef.current && activeIdRef.current === ev.conversation_id) {
          refreshMessages(ev.conversation_id);
        }
      } else if (ev.type === "chat.cancelled") {
        setRemoteGen((prev) =>
          prev && prev.generationId === ev.generation_id ? null : prev
        );
        setRemoteText("");
        if (!busyRef.current && activeIdRef.current === ev.conversation_id) {
          refreshMessages(ev.conversation_id);
          refreshConversations();
        }
      } else if (ev.type === "resync_required") {
        refreshConversations();
        const id = activeIdRef.current;
        if (id && !busyRef.current) refreshMessages(id);
      } else if (ev.type === "compression.started") {
        setCompression({ phase: "started", kind: ev.kind, chunk: 0, total: 0 });
      } else if (ev.type === "compression.progress") {
        setCompression((prev) => ({
          ...(prev || {}),
          phase: "progress",
          chunk: ev.chunk,
          total: ev.total,
        }));
      } else if (ev.type === "compression.finished") {
        if (ev.skipped) {
          setCompression({ phase: "skipped", kind: ev.kind });
        } else {
          setCompression((prev) => ({ ...(prev || {}), phase: "finished" }));
          const id = activeIdRef.current;
          if (id === ev.conversation_id) refreshMessages(id);
          refreshConversations();
        }
      } else if (ev.type === "compression.failed") {
        setCompression((prev) => ({
          ...(prev || {}),
          phase: "failed",
          message: ev.message,
        }));
      }
    },
    [handleStaleConversation, refreshMessages, refreshConversations]
  );

  useEffect(() => {
    (async () => {
      try {
        const data = await api.me();
        setUser(data.user);
      } catch (e) {
        if (e.status !== 401) setError(e.message);
      } finally {
        setBooting(false);
      }
    })();
  }, []);
  useEffect(() => {
    if (!user) return;
    let cancelled = false;
    (async () => {
      try {
        const m = await api.models();
        if (cancelled) return;
        setModels(m.models);
        setModel((prev) => prev || m.default);
        if (m.context_budget) {
          setBudget({
            context_budget: m.context_budget,
            context_trigger: m.context_trigger || m.context_budget,
          });
        }
      } catch (e) {
        if (e.status === 401) setUser(null);
        else setError(e.message);
      }
      await refreshConversations();
    })();
    const es = new EventSource("/api/events");
    es.onmessage = (e) => {
      try {
        handleServerEvent(JSON.parse(e.data));
      } catch {}
    };
    return () => {
      cancelled = true;
      es.close();
    };
  }, [user, refreshConversations, handleServerEvent]);

  useEffect(() => {
    const onFocus = async () => {
      if (abortRef.current) return;
      try {
        const data = await api.listConversations();
        setConversations(data.conversations);
        const id = activeIdRef.current;
        if (id && !data.conversations.some((c) => c.id === id)) {
          handleStaleConversation(id);
        }
      } catch {}
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [handleStaleConversation]);

  useLayoutEffect(() => {
    const el = threadRef.current;
    if (el && pendingScrollRef.current != null) {
      el.scrollTop += el.scrollHeight - pendingScrollRef.current;
      pendingScrollRef.current = null;
    }
  }, [messages]);

  useEffect(() => {
    const el = threadRef.current;
    if (!el || !pinnedRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [messages, streaming, streamReasoning, busy, activeId]);

  useEffect(() => {
    if (!compression) return;
    if (
      compression.phase === "finished" ||
      compression.phase === "failed" ||
      compression.phase === "skipped"
    ) {
      const t = setTimeout(
        () => setCompression(null),
        compression.phase === "finished" ? 2500 : compression.phase === "skipped" ? 4000 : 6000
      );
      return () => clearTimeout(t);
    }
  }, [compression]);

  const onThreadScroll = () => {
    const el = threadRef.current;
    if (!el) return;
    pinnedRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  };

  const selectConversation = async (id) => {
    abortRef.current?.abort();
    pinnedRef.current = true;
    activeIdRef.current = id;
    setActiveId(id);
    setStreaming("");
    setStreamReasoning("");
    setPhase(null);
    setError(null);
    setMessages([]);
    setHasMore(false);
    setRemoteGen(null);
    setRemoteText("");
    setCompInfo({ summary: null, untilId: null, kind: null });
    setCtxEstimate(0);
    setSummaryOpen(false);
    setSidebarOpen(false);
    const conv = conversations.find((c) => c.id === id);
    if (conv) setModel(conv.model);
    try {
      await refreshMessages(id, { merge: false });
    } catch (e) {
      if (e.status === 404) handleStaleConversation(id);
      else if (e.status === 401) setUser(null);
      else setError(e.message);
    }
  };

  const loadOlder = async () => {
    if (!activeId || loadingOlder || messages.length === 0) return;
    setLoadingOlder(true);
    const el = threadRef.current;
    pendingScrollRef.current = el ? el.scrollHeight : null;
    try {
      const data = await api.getMessages(activeId, {
        beforeId: messages[0].id,
        limit: 100,
      });
      setMessages((prev) => mergeMessages(prev, data.messages));
      setHasMore(data.has_more);
    } catch (e) {
      pendingScrollRef.current = null;
      if (e.status === 401) setUser(null);
      else setError(e.message);
    } finally {
      setLoadingOlder(false);
    }
  };

  const newChat = () => {
    abortRef.current?.abort();
    pinnedRef.current = true;
    activeIdRef.current = null;
    setActiveId(null);
    setMessages([]);
    setHasMore(false);
    setRemoteGen(null);
    setRemoteText("");
    setTotals({ tokens_in: 0, tokens_out: 0, message_count: 0 });
    setStreaming("");
    setStreamReasoning("");
    setPhase(null);
    setCompInfo({ summary: null, untilId: null, kind: null });
    setCtxEstimate(0);
    setSummaryOpen(false);
    setError(null);
    setSidebarOpen(false);
  };

  const deleteConversation = (id) => {
    const conv = conversations.find((c) => c.id === id);
    if (!conv) return;
    setConfirmDialog({ type: "delete", id });
  };

  const performDelete = async (id) => {
    try {
      await api.deleteConversation(id);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      if (id === activeIdRef.current) newChat();
    } catch (e) {
      if (e.status === 401) setUser(null);
      else setError(e.message);
    }
  };

  const changeModel = async (m) => {
    if (busy) return;
    setModel(m);
    if (activeId) {
      try {
        await api.patchConversation(activeId, { model: m });
        setConversations((prev) =>
          prev.map((c) => (c.id === activeId ? { ...c, model: m } : c))
        );
      } catch (e) {
        setError(e.message);
      }
    }
  };

  const stop = () => abortRef.current?.abort();

  const send = async () => {
    const content = input.trim();
    if (!content || busy) return;
    setInput("");
    setError(null);
    busyRef.current = true;
    setBusy(true);
    setStreaming("");
    setStreamReasoning("");
    setPhase(null);
    streamTextRef.current = "";
    streamReasoningRef.current = "";
    reasoningStartRef.current = null;
    phaseRef.current = null;
    const startingId = activeId;
    convRef.current = startingId;
    const controller = new AbortController();
    abortRef.current = controller;

    const localId = `local-${Date.now()}`;
    let metaReceived = false;
    setMessages((prev) => [
      ...prev,
      {
        id: localId,
        role: "user",
        content,
        created_at: Math.floor(Date.now() / 1000),
      },
    ]);

    try {
      await streamChat({
        conversationId: startingId,
        content,
        model: currentModel,
        signal: controller.signal,
        onEvent: (ev) => {
          if (ev.type === "meta") {
            metaReceived = true;
            convRef.current = ev.conversation.id;
            activeIdRef.current = ev.conversation.id;
            setActiveId(ev.conversation.id);
            setConversations((prev) => [
              ev.conversation,
              ...prev.filter((c) => c.id !== ev.conversation.id),
            ]);
          } else if (ev.type === "reasoning") {
            if (reasoningStartRef.current == null) {
              reasoningStartRef.current = Date.now();
              phaseRef.current = "reasoning";
              setPhase("reasoning");
            }
            streamReasoningRef.current += ev.text;
            if (!streamReasonTimerRef.current) {
              streamReasonTimerRef.current = setTimeout(() => {
                streamReasonTimerRef.current = null;
                setStreamReasoning(streamReasoningRef.current);
              }, 80);
            }
          } else if (ev.type === "delta") {
            if (phaseRef.current !== "content") {
              phaseRef.current = "content";
              setPhase("content");
            }
            streamTextRef.current += ev.text;
            if (!streamTimerRef.current) {
              streamTimerRef.current = setTimeout(() => {
                streamTimerRef.current = null;
                setStreaming(streamTextRef.current);
              }, 80);
            }
          } else if (ev.type === "error") {
            setError(ev.message);
          }
        },
      });
    } catch (e) {
      if (e.status === 401) setUser(null);
      if (e.name !== "AbortError") setError(e.message);
      if (!metaReceived) {
        setMessages((prev) => prev.filter((m) => m.id !== localId));
        setInput((v) => v || content);
      }
      if (e.status === 404 && startingId) handleStaleConversation(startingId);
    } finally {
      abortRef.current = null;
      busyRef.current = false;
      if (streamTimerRef.current) {
        clearTimeout(streamTimerRef.current);
        streamTimerRef.current = null;
      }
      if (streamReasonTimerRef.current) {
        clearTimeout(streamReasonTimerRef.current);
        streamReasonTimerRef.current = null;
      }
      setBusy(false);
      setStreaming("");
      setStreamReasoning("");
      setPhase(null);
      const id = convRef.current || startingId;
      if (id && id === activeIdRef.current) {
        try {
          await refreshMessages(id);
        } catch (e) {
          if (e.status === 404) handleStaleConversation(id);
          else if (e.status === 401) setUser(null);
        }
      }
      await refreshConversations();
    }
  };

  const compressNow = () => {
    if (!activeId || busy) return;
    setConfirmDialog({ type: "compress" });
  };

  const toggleAutoCompress = async () => {
    if (!activeConv || busy) return;
    const next = !(activeConv.auto_compress !== false);
    try {
      const r = await api.patchConversation(activeConv.id, {
        auto_compress: next,
      });
      setConversations((prev) =>
        prev.map((c) => (c.id === r.conversation.id ? r.conversation : c))
      );
    } catch (e) {
      if (e.status === 401) setUser(null);
      else setError(e.message);
    }
  };

  const performCompress = async () => {
    if (!activeId) return;
    try {
      await api.compressConversation(activeId);
    } catch (e) {
      if (e.status === 401) setUser(null);
      else setError(e.message);
    }
  };

  const logout = async () => {
    abortRef.current?.abort();
    try {
      await api.logout();
    } catch {}
    setUser(null);
    setConversations([]);
    setModels([]);
    setActiveId(null);
    activeIdRef.current = null;
    setMessages([]);
    setTotals({ tokens_in: 0, tokens_out: 0, message_count: 0 });
    setStreaming("");
    setStreamReasoning("");
    setPhase(null);
    setError(null);
  };

  if (booting) {
    return (
      <div className="boot">
        <span className="wordmark boot-wordmark">
          novels<span className="dot">.</span>
        </span>
      </div>
    );
  }

  if (!user) {
    return <AuthScreen onAuthed={setUser} />;
  }

  return (
    <div className="app">
      <Sidebar
        conversations={conversations}
        activeId={activeId}
        open={sidebarOpen}
        user={user}
        onLogout={logout}
        onClose={() => setSidebarOpen(false)}
        onSelect={selectConversation}
        onNew={newChat}
        onDelete={deleteConversation}
      />

      <main className="main">
        <header className="topbar">
          <button
            className="menu-btn"
            onClick={() => setSidebarOpen(true)}
            title="会话列表"
          >
            <Menu />
          </button>
          <div className="topbar-title">
            <h1 title={activeConv?.title || "新会话"}>
              {activeConv?.title || "新会话"}
            </h1>
            {totals.message_count > 0 && (
              <span className="topbar-totals">
                ↑ {fmt(totals.tokens_in)} · ↓ {fmt(totals.tokens_out)} tokens
              </span>
            )}
          </div>
          {activeConv && (
            <div className="topbar-actions">
              <ContextMeter
                pct={ctxPct}
                used={ctxUsed}
                budget={ctxBudget}
                trigger={ctxTrigger}
                autoCompress={activeConv.auto_compress !== false}
                compressDisabled={busy || !!compression}
                onToggleAuto={toggleAutoCompress}
                onCompress={compressNow}
              />
            </div>
          )}
        </header>

        <div className="thread" ref={threadRef} onScroll={onThreadScroll}>
          <div className="thread-inner">
            {activeId && hasMore && (
              <div className="load-older">
                <button onClick={loadOlder} disabled={loadingOlder}>
                  {loadingOlder ? "加载中…" : "加载更早的消息"}
                </button>
              </div>
            )}
            {isEmpty && (
              <div className="empty">
                <h2 className="empty-title">从一个句子开始。</h2>
                <p className="empty-sub">
                  提出问题、贴一段需要处理的内容，或者直接开始聊。
                </p>
                <ol className="starters">
                  {STARTERS.map((s, i) => (
                    <li key={s}>
                      <button
                        onClick={() => {
                          setInput(s);
                          requestAnimationFrame(() =>
                            document.querySelector(".composer textarea")?.focus()
                          );
                        }}
                      >
                        <span className="starter-index">
                          {String(i + 1).padStart(2, "0")}
                        </span>
                        <span>{s}</span>
                      </button>
                    </li>
                  ))}
                </ol>
              </div>
            )}

            {messages.map((m) => (
              <Fragment key={m.id}>
                <MessageRow m={m} />
                {m.id === lastArchivedId && (
                  <div className="archive-divider">
                    <button onClick={() => setSummaryOpen(true)}>
                      以上 {archivedCount} 条已压缩为摘要
                      {compInfo.kind === "auto" ? "（自动）" : ""} · 点击查看
                    </button>
                  </div>
                )}
              </Fragment>
            ))}

            {remoteGenerating && remoteText ? (
              <article className="msg assistant">
                <div className="msg-role">MiMo</div>
                <Markdown>{remoteText}</Markdown>
                <span className="caret" />
              </article>
            ) : null}

            {busy && (
              <article className="msg assistant">
                <div className="msg-role">MiMo</div>
                {streamReasoning ? (
                  <ThinkingBlock
                    text={streamReasoning}
                    live={phase === "reasoning"}
                    liveStart={reasoningStartRef.current}
                  />
                ) : null}
                {streaming ? <Markdown>{streaming}</Markdown> : null}
                <span className="caret" />
              </article>
            )}
          </div>
        </div>

        <div className="dock">
          {remoteGenerating && (
            <div className="compress-status progress">
              另一个窗口正在生成…
            </div>
          )}
          {compression && (
            <div className={`compress-status ${compression.phase}`}>
              {compression.phase === "started" &&
                (compression.kind === "auto"
                  ? "上下文接近预算，正在自动压缩…"
                  : "正在压缩上下文…")}
              {compression.phase === "progress" &&
                `${compression.kind === "auto" ? "自动压缩" : "正在压缩"} · 第 ${
                  compression.chunk
                }/${compression.total} 段`}
              {compression.phase === "finished" &&
                (compression.kind === "auto"
                  ? "自动压缩完成"
                  : "上下文压缩完成")}
              {compression.phase === "failed" &&
                `${compression.kind === "auto" ? "自动压缩" : "压缩"}失败：${
                  compression.message || "请稍后重试"
                }`}
              {compression.phase === "skipped" &&
                (compression.kind === "auto"
                  ? "上下文已超预算，但当前没有可折叠的历史（单条消息过长）"
                  : "当前没有可折叠的历史")}
            </div>
          )}
          <Composer
            value={input}
            onChange={setInput}
            onSend={send}
            onStop={stop}
            busy={busy}
            error={error}
            model={currentModel}
            models={models}
            onModelChange={changeModel}
          />
        </div>
      </main>

      <ConfirmDialog
        open={!!confirmDialog}
        title={
          confirmDialog?.type === "delete" ? "删除这个会话？" : "压缩上下文"
        }
        description={
          confirmDialog?.type === "delete"
            ? "删除后该会话与消息将不可恢复。"
            : "将把较早的消息压缩为摘要，并保留最近一段原文。原始消息仍保存在数据库中。"
        }
        confirmLabel={confirmDialog?.type === "delete" ? "删除" : "开始压缩"}
        danger={confirmDialog?.type === "delete"}
        onCancel={() => setConfirmDialog(null)}
        onConfirm={() => {
          const dialog = confirmDialog;
          setConfirmDialog(null);
          if (dialog?.type === "delete") performDelete(dialog.id);
          else if (dialog?.type === "compress") performCompress();
        }}
      />

      {summaryOpen && compInfo.summary ? (
        <div className="summary-overlay" onClick={() => setSummaryOpen(false)}>
          <div className="summary-panel" onClick={(e) => e.stopPropagation()}>
            <div className="summary-head">
              <span>压缩摘要</span>
              <button onClick={() => setSummaryOpen(false)}>关闭</button>
            </div>
            <div className="summary-body">
              <Markdown>{compInfo.summary}</Markdown>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
