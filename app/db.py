import sqlite3
import time
import uuid
from contextlib import contextmanager

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  model TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  reasoning TEXT,
  reasoning_ms INTEGER,
  tokens_in INTEGER,
  tokens_out INTEGER,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);
"""


def init_db() -> None:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        if "reasoning" not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN reasoning TEXT")
        if "reasoning_ms" not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN reasoning_ms INTEGER")


@contextmanager
def connect():
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _now() -> int:
    return int(time.time())


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def list_conversations() -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_conversation(cid: str) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
    return _row(r)


def create_conversation(title: str, model: str) -> dict:
    cid, ts = uuid.uuid4().hex, _now()
    with connect() as c:
        c.execute(
            "INSERT INTO conversations (id,title,model,created_at,updated_at)"
            " VALUES (?,?,?,?,?)",
            (cid, title, model, ts, ts),
        )
    return get_conversation(cid)


def update_conversation(
    cid: str, title: str | None = None, model: str | None = None
) -> dict | None:
    conv = get_conversation(cid)
    if conv is None:
        return None
    with connect() as c:
        c.execute(
            "UPDATE conversations SET title=?, model=?, updated_at=? WHERE id=?",
            (
                title if title is not None else conv["title"],
                model if model is not None else conv["model"],
                _now(),
                cid,
            ),
        )
    return get_conversation(cid)


def touch_conversation(cid: str) -> None:
    with connect() as c:
        c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (_now(), cid))


def delete_conversation(cid: str) -> bool:
    with connect() as c:
        cur = c.execute("DELETE FROM conversations WHERE id=?", (cid,))
    return cur.rowcount > 0


def list_messages(cid: str) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (cid,)
        ).fetchall()
    return [dict(r) for r in rows]


def add_message(
    cid: str,
    role: str,
    content: str,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    reasoning: str | None = None,
    reasoning_ms: int | None = None,
) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO messages"
            " (conversation_id,role,content,reasoning,reasoning_ms,tokens_in,tokens_out,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                cid,
                role,
                content,
                reasoning,
                reasoning_ms,
                tokens_in,
                tokens_out,
                _now(),
            ),
        )
        c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (_now(), cid))
    return cur.lastrowid


def token_totals(cid: str) -> dict:
    with connect() as c:
        r = c.execute(
            "SELECT COALESCE(SUM(tokens_in),0) AS tokens_in,"
            " COALESCE(SUM(tokens_out),0) AS tokens_out,"
            " COUNT(*) AS message_count"
            " FROM messages WHERE conversation_id=?",
            (cid,),
        ).fetchone()
    return dict(r)
