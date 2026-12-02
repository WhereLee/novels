import { useEffect, useRef } from "react";
import { ArrowUp, Stop } from "../../shared/Icons.jsx";

function modelLabel(id) {
  if (/pro/i.test(id)) return "Pro";
  if (/flash/i.test(id)) return "Flash";
  return id;
}

export default function Composer({
  value,
  onChange,
  onSend,
  onStop,
  busy,
  error,
  model,
  models,
  onModelChange,
}) {
  const ref = useRef(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const apply = () => {
      el.style.height = "auto";
      el.style.height = Math.min(el.scrollHeight, 220) + "px";
    };
    apply();
    requestAnimationFrame(apply);
    if (document.fonts?.ready) document.fonts.ready.then(apply);
  }, [value]);

  const submit = () => {
    if (!busy && value.trim()) onSend();
  };

  return (
    <div className="composer-wrap">
      {error && <div className="composer-error">{error}</div>}
      <div className="composer">
        <textarea
          ref={ref}
          rows={1}
          value={value}
          placeholder="写下第一句…"
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              submit();
            }
          }}
        />
        <div className="composer-bar">
          <div className="model-switch" role="group" aria-label="选择模型">
            {models.map((m) => (
              <button
                key={m}
                className={m === model ? "active" : ""}
                title={m}
                onClick={() => onModelChange(m)}
              >
                {modelLabel(m)}
              </button>
            ))}
          </div>
          {busy ? (
            <button className="send stop" onClick={onStop} title="停止生成">
              <Stop />
            </button>
          ) : (
            <button
              className="send"
              onClick={submit}
              disabled={!value.trim()}
              title="发送（Enter）"
            >
              <ArrowUp />
            </button>
          )}
        </div>
      </div>
      <div className="composer-hint">Enter 发送 · Shift + Enter 换行</div>
    </div>
  );
}
