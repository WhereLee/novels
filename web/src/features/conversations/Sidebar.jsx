import { Plus, Trash } from "../../shared/Icons.jsx";

export default function Sidebar({
  conversations,
  activeId,
  open,
  user,
  onClose,
  onSelect,
  onNew,
  onDelete,
  onLogout,
}) {
  return (
    <>
      {open && <div className="backdrop" onClick={onClose} />}
      <aside className={`sidebar ${open ? "open" : ""}`}>
        <div className="sidebar-head">
          <div className="wordmark" aria-label="novels">
            novels<span className="dot">.</span>
          </div>
          <button className="new-chat" onClick={onNew}>
            <Plus />
            <span>新建会话</span>
          </button>
        </div>

        <nav className="conv-list" aria-label="会话列表">
          {conversations.length === 0 && (
            <p className="conv-empty">还没有会话</p>
          )}
          {conversations.map((c, i) => (
            <div
              key={c.id}
              className={`conv-item ${c.id === activeId ? "active" : ""}`}
              onClick={() => onSelect(c.id)}
              role="button"
              tabIndex={0}
              onKeyDown={(e) => e.key === "Enter" && onSelect(c.id)}
            >
              <span className="conv-index">
                {String(i + 1).padStart(2, "0")}
              </span>
              <span className="conv-title" title={c.title}>
                {c.title}
              </span>
              <button
                className="conv-delete"
                title="删除会话"
                onClick={(e) => {
                  e.stopPropagation();
                  onDelete(c.id);
                }}
              >
                <Trash />
              </button>
            </div>
          ))}
        </nav>

        <div className="sidebar-foot">
          <span className="foot-left">
            <span className="foot-dot" />
            <span className="foot-user" title={user?.username}>
              {user?.username}
            </span>
          </span>
          <button className="logout-btn" onClick={onLogout}>
            退出
          </button>
        </div>
      </aside>
    </>
  );
}
