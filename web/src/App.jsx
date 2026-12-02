import { useCallback, useEffect, useRef, useState } from "react";
import { api, streamChat } from "./api.js";
import Sidebar from "./components/Sidebar.jsx";
import Composer from "./components/Composer.jsx";
import Markdown from "./components/Markdown.jsx";
import { Menu } from "./components/Icons.jsx";

const STARTERS = [
  "写一个雨夜开场的悬疑短篇开头",
  "把这段文字改得更克制，保留信息量",
  "列一个三幕剧的故事结构大纲",
];

const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

export default function App() {
  const [conversations, setConversations] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [totals, setTotals] = useState({ tokens_in: 0, tokens_out: 0, message_count: 0 });
  const [models, setModels] = useState([]);
  const [model, setModel] = useState(null);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [sidebarOpen, setSidebarOpen] = useState(false);

  const abortRef = useRef(null);
  const convRef = useRef(null);
  const activeIdRef = useRef(null);
  const streamTextRef = useRef("");
  const threadRef = useRef(null);
  const pinnedRef = useRef(true);

  const activeConv = conversations.find((c) => c.id === activeId) || null;
  const currentModel = model || activeConv?.model || models[0] || null;
  const isEmpty = !activeId && messages.length === 0 && !busy;

  const refreshConversations = useCallback(async () => {
    try {
      const data = await api.listConversations();
      setConversations(data.conversations);
    } catch (e) {
      setError(e.message);
    }
  }, []);

  const refreshMessages = useCallback(async (id) => {
    if (!id) return;
    try {
      const data = await api.getMessages(id);
      setMessages(data.messages);
      setTotals(data.totals);
      setConversations((prev) => {
        const rest = prev.filter((c) => c.id !== id);
        return [data.conversation, ...rest];
      });
    } catch {}
  }, []);

  useEffect(() => {
    (async () => {
      try {
        const m = await api.models();
        setModels(m.models);
        setModel(m.default);
      } catch (e) {
        setError(e.message);
      }
      await refreshConversations();
    })();
  }, [refreshConversations]);

  useEffect(() => {
    const el = threadRef.current;
    if (!el || !pinnedRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [messages, streaming, busy, activeId]);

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
    setError(null);
    setMessages([]);
    setSidebarOpen(false);
    const conv = conversations.find((c) => c.id === id);
    if (conv) setModel(conv.model);
    await refreshMessages(id);
  };

  const newChat = () => {
    abortRef.current?.abort();
    pinnedRef.current = true;
    activeIdRef.current = null;
    setActiveId(null);
    setMessages([]);
    setTotals({ tokens_in: 0, tokens_out: 0, message_count: 0 });
    setStreaming("");
    setError(null);
    setSidebarOpen(false);
  };

  const deleteConversation = async (id) => {
    if (!window.confirm("删除这个会话？此操作不可恢复。")) return;
    try {
      await api.deleteConversation(id);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      if (id === activeId) newChat();
    } catch (e) {
      setError(e.message);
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
    setBusy(true);
    setStreaming("");
    streamTextRef.current = "";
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
          } else if (ev.type === "delta") {
            streamTextRef.current += ev.text;
            setStreaming(streamTextRef.current);
          } else if (ev.type === "error") {
            setError(ev.message);
          }
        },
      });
    } catch (e) {
      if (e.name !== "AbortError") setError(e.message);
      if (!metaReceived) {
        setMessages((prev) => prev.filter((m) => m.id !== localId));
        setInput((v) => v || content);
      }
    } finally {
      abortRef.current = null;
      setBusy(false);
      setStreaming("");
      const id = convRef.current || startingId;
      if (id && id === activeIdRef.current) await refreshMessages(id);
      await refreshConversations();
    }
  };

  return (
    <div className="app">
      <Sidebar
        conversations={conversations}
        activeId={activeId}
        open={sidebarOpen}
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
        </header>

        <div className="thread" ref={threadRef} onScroll={onThreadScroll}>
          <div className="thread-inner">
            {isEmpty && (
              <div className="empty">
                <h2 className="empty-title">从一个句子开始。</h2>
                <p className="empty-sub">小说、剧本或随手草稿，都从这里开始。</p>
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
              <article key={m.id} className={`msg ${m.role}`}>
                {m.role === "assistant" ? (
                  <>
                    <div className="msg-role">MiMo</div>
                    <Markdown>{m.content}</Markdown>
                    {m.tokens_out != null && (
                      <div className="msg-tokens">
                        ↑ {fmt(m.tokens_in)} 上下文 · ↓ {fmt(m.tokens_out)} 输出
                      </div>
                    )}
                  </>
                ) : (
                  <div className="user-bubble">{m.content}</div>
                )}
              </article>
            ))}

            {busy && (
              <article className="msg assistant">
                <div className="msg-role">MiMo</div>
                {streaming ? <Markdown>{streaming}</Markdown> : null}
                <span className="caret" />
              </article>
            )}
          </div>
        </div>

        <div className="dock">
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
    </div>
  );
}
