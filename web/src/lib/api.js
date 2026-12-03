async function jsonFetch(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body.detail) message = body.detail;
    } catch {}
    const err = new Error(message);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

export const api = {
  me: () => jsonFetch("/api/auth/me"),
  login: (username, password) =>
    jsonFetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    }),
  register: (username, password) =>
    jsonFetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    }),
  logout: () => jsonFetch("/api/auth/logout", { method: "POST" }),
  listConversations: () => jsonFetch("/api/conversations"),
  deleteConversation: (id) =>
    jsonFetch(`/api/conversations/${id}`, { method: "DELETE" }),
  patchConversation: (id, patch) =>
    jsonFetch(`/api/conversations/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    }),
  getMessages: (id, { limit = 100, beforeId = null } = {}) => {
    const params = new URLSearchParams();
    params.set("limit", String(limit));
    if (beforeId != null) params.set("before_id", String(beforeId));
    return jsonFetch(`/api/conversations/${id}/messages?${params.toString()}`);
  },
  compressConversation: (id, keepTokens) =>
    jsonFetch(`/api/conversations/${id}/compress`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ keep_tokens: keepTokens ?? null }),
    }),
  models: () => jsonFetch("/api/models"),
};

export async function streamChat({
  conversationId,
  content,
  model,
  signal,
  onEvent,
}) {
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      conversation_id: conversationId,
      content,
      model,
    }),
    signal,
  });
  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body.detail) message = body.detail;
    } catch {}
    const err = new Error(message);
    err.status = res.status;
    throw err;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const raw = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      for (const line of raw.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const payload = line.slice(5).replace(/^ /, "");
        try {
          onEvent(JSON.parse(payload));
        } catch {}
      }
    }
  }
}
