import { useEffect, useRef, useState } from "react";
import { Chevron } from "../../shared/Icons.jsx";

function fmtDur(secs) {
  if (secs == null) return null;
  if (secs < 60) return `${secs} 秒`;
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return s ? `${m} 分 ${s} 秒` : `${m} 分钟`;
}

export default function ThinkingBlock({
  text,
  reasoningMs,
  live = false,
  liveStart,
}) {
  const [open, setOpen] = useState(live);
  const [now, setNow] = useState(Date.now());
  const bodyRef = useRef(null);

  useEffect(() => {
    if (live) {
      setOpen(true);
      const timer = setInterval(() => setNow(Date.now()), 500);
      return () => clearInterval(timer);
    }
    setOpen(false);
  }, [live]);

  useEffect(() => {
    const el = bodyRef.current;
    if (el && open) el.scrollTop = el.scrollHeight;
  }, [text, open]);

  const secs =
    live && liveStart
      ? Math.max(1, Math.round((now - liveStart) / 1000))
      : reasoningMs != null
      ? Math.round(reasoningMs / 1000)
      : null;

  return (
    <div className="think">
      <button
        type="button"
        className={`think-head ${live ? "live" : ""}`}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <Chevron />
        <span className="think-title">思考过程</span>
        <span className="think-meta">
          {live
            ? `正在思考 · ${secs ?? 0} 秒`
            : fmtDur(secs)
            ? `已思考 ${fmtDur(secs)}`
            : ""}
        </span>
      </button>
      <div className={`think-wrap ${open ? "open" : ""}`}>
        <div className="think-body">
          <div className="think-scroll" ref={bodyRef}>
            {text.trim()}
          </div>
        </div>
      </div>
    </div>
  );
}
