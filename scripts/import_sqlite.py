"""Import conversations from the legacy SQLite store into PostgreSQL.

Usage:
    .venv/Scripts/python scripts/import_sqlite.py <username>

The target user must exist (register in the web UI first).
"""

import argparse
import asyncio
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.models import Conversation, Message, User  # noqa: E402

SQLITE_PATH = ROOT / "data" / "chat.db"


def ts(value: int) -> datetime:
    return datetime.fromtimestamp(int(value), tz=timezone.utc)


async def main(username: str, db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"未找到 {db_path}")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    convs = conn.execute("SELECT * FROM conversations ORDER BY created_at").fetchall()
    msgs = conn.execute("SELECT * FROM messages ORDER BY id").fetchall()

    async with SessionLocal() as s:
        user = await s.scalar(
            select(User).where(func.lower(User.username) == username.lower())
        )
        if user is None:
            raise SystemExit(f"用户 {username} 不存在，请先在网页注册")
        id_map: dict[str, uuid.UUID] = {}
        for c in convs:
            new_id = uuid.uuid4()
            id_map[c["id"]] = new_id
            s.add(
                Conversation(
                    id=new_id,
                    user_id=user.id,
                    title=c["title"],
                    model=c["model"],
                    created_at=ts(c["created_at"]),
                    updated_at=ts(c["updated_at"]),
                )
            )
        await s.commit()
        imported_msgs = 0
        for m in msgs:
            cid = id_map.get(m["conversation_id"])
            if cid is None:
                continue
            s.add(
                Message(
                    conversation_id=cid,
                    role=m["role"],
                    content=m["content"],
                    reasoning=m["reasoning"],
                    reasoning_ms=m["reasoning_ms"],
                    tokens_in=m["tokens_in"],
                    tokens_out=m["tokens_out"],
                    created_at=ts(m["created_at"]),
                )
            )
            imported_msgs += 1
        await s.commit()

    print(
        f"imported {len(convs)} conversations, {imported_msgs} messages -> {username}"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("--db", default=str(SQLITE_PATH))
    args = ap.parse_args()
    asyncio.run(main(args.username, Path(args.db)))
