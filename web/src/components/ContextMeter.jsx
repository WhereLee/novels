import { useEffect, useRef, useState } from "react";

const RADIUS = 7;
const CIRC = 2 * Math.PI * RADIUS;
const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

export default function ContextMeter({
  pct,
  used,
  budget,
  trigger,
  autoCompress,
  compressDisabled,
  onToggleAuto,
  onCompress,
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    };
    const onKey = (e) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const tone = pct >= 80 ? "high" : pct >= 60 ? "mid" : "low";

  return (
    <div className="ctx" ref={ref}>
      <button
        className={`ctx-chip ${tone}`}
        onClick={() => setOpen((v) => !v)}
        title="上下文用量"
        aria-expanded={open}
      >
        <svg width="14" height="14" viewBox="0 0 18 18" aria-hidden="true">
          <circle
            cx="9"
            cy="9"
            r={RADIUS}
            fill="none"
            stroke="var(--line-strong)"
            strokeWidth="2"
          />
          <circle
            cx="9"
            cy="9"
            r={RADIUS}
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeDasharray={`${(Math.min(100, pct) / 100) * CIRC} ${CIRC}`}
            strokeLinecap="round"
            transform="rotate(-90 9 9)"
          />
        </svg>
        <span className="ctx-pct">{pct}%</span>
      </button>

      {open && (
        <div className="ctx-pop" role="dialog" aria-label="上下文用量">
          <div className="ctx-pop-title">上下文用量</div>
          <div className="ctx-pop-nums">
            ≈ {fmt(used)} / {fmt(budget)} tokens
          </div>
          <div className="ctx-bar">
            <span className={tone} style={{ width: `${Math.min(100, pct)}%` }} />
          </div>
          <div className="ctx-row">
            <span>自动压缩</span>
            <button
              className={`switch ${autoCompress ? "on" : ""}`}
              onClick={onToggleAuto}
              aria-pressed={autoCompress}
              title={autoCompress ? "已开启" : "已关闭"}
            >
              <span />
            </button>
          </div>
          <div className="ctx-pop-hint">
            触发阈值 {fmt(trigger)}
            {budget ? `（${Math.round((trigger / budget) * 100)}%）` : ""}
          </div>
          <button
            className="ctx-compress"
            onClick={() => {
              setOpen(false);
              onCompress();
            }}
            disabled={compressDisabled}
          >
            立即压缩
          </button>
        </div>
      )}
    </div>
  );
}
