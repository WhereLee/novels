import { memo } from "react";
import Markdown from "./Markdown.jsx";
import ThinkingBlock from "./ThinkingBlock.jsx";

const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

export default memo(function MessageRow({ m }) {
  if (m.role === "assistant") {
    return (
      <article className="msg assistant">
        <div className="msg-role">MiMo</div>
        {m.reasoning ? (
          <ThinkingBlock text={m.reasoning} reasoningMs={m.reasoning_ms} />
        ) : null}
        <Markdown>{m.content}</Markdown>
        {m.tokens_out != null && (
          <div className="msg-tokens">
            ↑ {fmt(m.tokens_in)} 上下文 · ↓ {fmt(m.tokens_out)} 输出
          </div>
        )}
      </article>
    );
  }
  return (
    <article className="msg user">
      <div className="user-bubble">{m.content}</div>
    </article>
  );
});
