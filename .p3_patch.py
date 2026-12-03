from pathlib import Path

p = Path("app/services/compression.py")
t = p.read_text(encoding="utf-8")

t = t.replace(
    """async def estimate_context_tokens(
    session: AsyncSession, conv: Conversation, extra_chars: int = 0
) -> int:
    total = await messages_repo.sum_content_chars(
        session, conv.id, conv.summary_until_id
    )
    if conv.summary:
        total += len(conv.summary)
    return int((total + extra_chars) / chars_per_token(conv))""",
    """async def estimate_context_tokens(
    session: AsyncSession, conv: Conversation, extra_chars: int = 0
) -> int:
    total = await messages_repo.sum_content_chars(
        session, conv.id, conv.summary_until_id
    )
    if conv.summary_until_id:
        boundary = await messages_repo.get_by_id(session, conv.summary_until_id)
        if boundary is not None:
            total += max(0, len(boundary.content) - conv.summary_from_offset)
    if conv.summary:
        total += len(conv.summary)
    return int((total + extra_chars) / chars_per_token(conv))""",
)

t = t.replace(
    """def _chunk_items(items: list[Message], max_chars: int) -> list[list[Message]]:
    chunks: list[list[Message]] = []
    current: list[Message] = []
    size = 0
    for m in items:
        length = len(m.content)
        if current and size + length > max_chars:
            chunks.append(current)
            current = []
            size = 0
        current.append(m)
        size += length
    if current:
        chunks.append(current)
    return chunks


def _transcript(items: list[Message]) -> str:
    lines = []
    for m in items:
        role = "用户" if m.role == "user" else "助手"
        lines.append(f"[#{m.id}] {role}：{m.content}")
    return "\\n\\n".join(lines)""",
    """def _chunk_items(
    items: list[tuple[Message, str]], max_chars: int
) -> list[list[tuple[Message, str]]]:
    chunks: list[list[tuple[Message, str]]] = []
    current: list[tuple[Message, str]] = []
    size = 0
    for m, text in items:
        length = len(text)
        if current and size + length > max_chars:
            chunks.append(current)
            current = []
            size = 0
        current.append((m, text))
        size += length
    if current:
        chunks.append(current)
    return chunks


def _transcript(items: list[tuple[Message, str]]) -> str:
    lines = []
    for m, text in items:
        role = "用户" if m.role == "user" else "助手"
        note = "" if len(text) == len(m.content) else "（仅前段，后文保留）"
        lines.append(f"[#{m.id}] {role}：{text}{note}")
    return "\\n\\n".join(lines)""",
)

t = t.replace(
    """async def _summarize(
    model: str, old_summary: str | None, items: list[Message]
) -> tuple[str, int | None, int | None]:""",
    """async def _summarize(
    model: str, old_summary: str | None, items: list[tuple[Message, str]]
) -> tuple[str, int | None, int | None]:""",
)

old_block = '''        rows = await messages_repo.list_all(session, conv.id)
        window = [
            m
            for m in rows
            if not conv.summary_until_id or m.id > conv.summary_until_id
        ]
        cpt = chars_per_token(conv)
        total_chars = sum(len(m.content) for m in window)
        if total_chars < keep * cpt * 1.1 and not conv.summary:
            if allow_skip:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info("compression skipped conv=%s reason=too_short", conv_id)
                return {"skipped": True}
            raise ServiceError("当前对话还很短，无需压缩")
        keep_chars = keep * cpt
        cut_idx = len(window)
        acc = 0
        for i in range(len(window) - 1, -1, -1):
            acc += len(window[i].content)
            if acc >= keep_chars:
                cut_idx = i
                break
        fold = window[:cut_idx]
        if not fold:
            if allow_skip:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info(
                    "compression skipped conv=%s reason=no_foldable_history",
                    conv_id,
                )
                return {"skipped": True}
            raise ServiceError("没有可压缩的新增历史")
        until_id = fold[-1].id
        chunk_cap = int(settings.compress_chunk_tokens * cpt)
        chunks = _chunk_items(fold, chunk_cap)'''

new_block = '''        rows = await messages_repo.list_all(session, conv.id)
        effective: list[tuple[Message, str]] = []
        if conv.summary_until_id:
            boundary = await messages_repo.get_by_id(
                session, conv.summary_until_id
            )
            if boundary is not None and conv.summary_from_offset < len(
                boundary.content
            ):
                effective.append(
                    (boundary, boundary.content[conv.summary_from_offset :])
                )
        for m in rows:
            if not conv.summary_until_id or m.id > conv.summary_until_id:
                effective.append((m, m.content))
        cpt = chars_per_token(conv)
        total_chars = sum(len(text) for _, text in effective)
        if total_chars < keep * cpt * 1.1 and not conv.summary:
            if allow_skip:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info("compression skipped conv=%s reason=too_short", conv_id)
                return {"skipped": True}
            raise ServiceError("当前对话还很短，无需压缩")
        keep_chars = keep * cpt
        fold_end = 0
        partial = 0
        foldable = False
        acc = 0.0
        for i in range(len(effective) - 1, -1, -1):
            text = effective[i][1]
            if acc >= keep_chars:
                fold_end = i + 1
                partial = 0
                foldable = True
                break
            if acc + len(text) > keep_chars:
                need = int(keep_chars - acc)
                partial = len(text) - need
                fold_end = i
                foldable = partial > 0 or i > 0
                break
            acc += len(text)
        if not foldable:
            if allow_skip:
                await event_bus.publish(
                    user_id,
                    {
                        "type": "compression.finished",
                        "conversation_id": conv_id,
                        "skipped": True,
                        "kind": kind,
                    },
                )
                logger.info(
                    "compression skipped conv=%s reason=no_foldable_history",
                    conv_id,
                )
                return {"skipped": True}
            raise ServiceError("没有可压缩的新增历史")
        fold_items: list[tuple[Message, str]] = effective[:fold_end]
        if partial > 0:
            boundary_msg, visible = effective[fold_end]
            fold_items = fold_items + [(boundary_msg, visible[:partial])]
            base_offset = (
                conv.summary_from_offset
                if conv.summary_until_id == boundary_msg.id
                else 0
            )
            until_id = boundary_msg.id
            new_offset = base_offset + partial
        else:
            last_msg, _ = fold_items[-1]
            until_id = last_msg.id
            new_offset = len(last_msg.content)
        chunk_cap = int(settings.compress_chunk_tokens * cpt)
        chunks = _chunk_items(fold_items, chunk_cap)'''

if old_block not in t:
    raise SystemExit("cut block not found")
t = t.replace(old_block, new_block)

t = t.replace(
    """                until_message_id=until_id,
                keep_tokens=keep,""",
    """                until_message_id=until_id,
                char_offset=new_offset,
                keep_tokens=keep,""",
)
t = t.replace(
    "        conversations_repo.apply_compression(conv, summary, until_id)",
    "        conversations_repo.apply_compression(conv, summary, until_id, new_offset)",
)

t = t.replace(
    '''        return {
            "until_message_id": until_id,
            "summary_tokens": est,
            "fold_count": len(fold),
        }''',
    '''        return {
            "until_message_id": until_id,
            "summary_from_offset": new_offset,
            "summary_tokens": est,
            "fold_count": len(fold_items),
        }''',
)

t = t.replace(
    '"compressed conv=%s kind=%s until=%s chunks=%d fold=%d keep=%d "',
    '"compressed conv=%s kind=%s until=%s offset=%d chunks=%d fold=%d keep=%d "',
)
t = t.replace(
    """            conv_id,
            kind,
            until_id,
            len(chunks),
            len(fold),
            keep,""",
    """            conv_id,
            kind,
            until_id,
            new_offset,
            len(chunks),
            len(fold_items),
            keep,""",
)

p.write_text(t, encoding="utf-8")
print("compression service patched")
