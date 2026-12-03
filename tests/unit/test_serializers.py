"""Unit tests for schemas and serializers (pure, no DB)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas import (
    ChatRequest,
    CompressRequest,
    ConversationPatch,
    LoginRequest,
    RegisterRequest,
)
from app.schemas.serializers import conv_dict, make_title, msg_dict


class TestMakeTitle:
    def test_short_text_kept_as_is(self):
        assert make_title("你好世界") == "你好世界"

    def test_whitespace_collapsed(self):
        assert make_title("  a \n  b\t c  ") == "a b c"

    def test_exactly_twenty_chars_has_no_ellipsis(self):
        text = "a" * 20
        assert make_title(text) == text

    def test_over_twenty_chars_truncated_with_ellipsis(self):
        result = make_title("b" * 21)
        assert result == "b" * 20 + "…"
        assert len(result) == 21

    def test_empty_string(self):
        assert make_title("   ") == ""


class TestConvDict:
    def test_serializes_all_fields(self):
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        conv_id = uuid.uuid4()
        conv = SimpleNamespace(
            id=conv_id,
            title="标题",
            model="mimo-test",
            created_at=now,
            updated_at=now,
            summary_until_id=42,
            summary_from_offset=17,
            context_tokens=1234,
            auto_compress=False,
            context_limit=9000,
        )
        data = conv_dict(conv)

        assert data == {
            "id": str(conv_id),
            "title": "标题",
            "model": "mimo-test",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "summary_until_id": 42,
            "summary_from_offset": 17,
            "context_tokens": 1234,
            "auto_compress": False,
            "context_limit": 9000,
        }

    def test_missing_timestamps_become_none(self):
        conv = SimpleNamespace(
            id=uuid.uuid4(),
            title="t",
            model="m",
            created_at=None,
            updated_at=None,
            summary_until_id=None,
            summary_from_offset=0,
            context_tokens=0,
            auto_compress=True,
            context_limit=None,
        )
        data = conv_dict(conv)
        assert data["created_at"] is None
        assert data["updated_at"] is None

    def test_payload_is_json_safe(self):
        import json

        conv = SimpleNamespace(
            id=uuid.uuid4(),
            title="t",
            model="m",
            created_at=datetime.now(UTC),
            updated_at=None,
            summary_until_id=None,
            summary_from_offset=0,
            context_tokens=0,
            auto_compress=True,
            context_limit=None,
        )
        json.dumps(conv_dict(conv))  # must not raise


class TestMsgDict:
    def test_serializes_message(self):
        created = datetime(2026, 5, 6, 7, 8, 9, tzinfo=UTC)
        msg = SimpleNamespace(
            id=7,
            role="assistant",
            content="回答",
            reasoning="推理",
            reasoning_ms=120,
            tokens_in=10,
            tokens_out=20,
            created_at=created,
        )
        assert msg_dict(msg) == {
            "id": 7,
            "role": "assistant",
            "content": "回答",
            "reasoning": "推理",
            "reasoning_ms": 120,
            "tokens_in": 10,
            "tokens_out": 20,
            "created_at": created.isoformat(),
        }

    def test_nullable_fields(self):
        msg = SimpleNamespace(
            id=1,
            role="user",
            content="hi",
            reasoning=None,
            reasoning_ms=None,
            tokens_in=None,
            tokens_out=None,
            created_at=None,
        )
        data = msg_dict(msg)
        assert data["reasoning"] is None
        assert data["created_at"] is None


class TestRequestSchemas:
    def test_register_accepts_valid(self):
        req = RegisterRequest(username="abc", password="12345678")
        assert req.username == "abc"

    @pytest.mark.parametrize("username", ["a", "x" * 33])
    def test_register_username_length_enforced(self, username):
        with pytest.raises(ValidationError):
            RegisterRequest(username=username, password="12345678")

    def test_register_password_too_short(self):
        with pytest.raises(ValidationError):
            RegisterRequest(username="abc", password="1234567")

    def test_register_password_too_long(self):
        with pytest.raises(ValidationError):
            RegisterRequest(username="abc", password="x" * 129)

    def test_login_allows_single_char_password(self):
        assert LoginRequest(username="ab", password="x").password == "x"

    def test_chat_requires_non_empty_content(self):
        with pytest.raises(ValidationError):
            ChatRequest(content="")
        assert ChatRequest(content="hi").conversation_id is None

    def test_chat_content_length_cap(self):
        with pytest.raises(ValidationError):
            ChatRequest(content="x" * 20001)

    def test_conversation_patch_defaults_are_none(self):
        patch = ConversationPatch()
        assert patch.title is None
        assert patch.model is None
        assert patch.auto_compress is None
        assert patch.context_limit is None

    @pytest.mark.parametrize("value", [999, 1000001])
    def test_conversation_patch_context_limit_bounds(self, value):
        with pytest.raises(ValidationError):
            ConversationPatch(context_limit=value)

    def test_conversation_patch_title_cap(self):
        with pytest.raises(ValidationError):
            ConversationPatch(title="x" * 201)

    @pytest.mark.parametrize("value", [999, 600001])
    def test_compress_request_bounds(self, value):
        with pytest.raises(ValidationError):
            CompressRequest(keep_tokens=value)

    def test_compress_request_accepts_none(self):
        assert CompressRequest().keep_tokens is None
