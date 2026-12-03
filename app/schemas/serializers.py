from ..models import Conversation, Message


def make_title(content: str) -> str:
    t = " ".join(content.strip().split())
    return t[:20] + ("…" if len(t) > 20 else "")


def conv_dict(c: Conversation) -> dict:
    return {
        "id": str(c.id),
        "title": c.title,
        "model": c.model,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        "summary_until_id": c.summary_until_id,
        "summary_from_offset": c.summary_from_offset,
        "context_tokens": c.context_tokens,
        "auto_compress": c.auto_compress,
        "context_limit": c.context_limit,
    }


def msg_dict(m: Message) -> dict:
    return {
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "reasoning": m.reasoning,
        "reasoning_ms": m.reasoning_ms,
        "tokens_in": m.tokens_in,
        "tokens_out": m.tokens_out,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }
