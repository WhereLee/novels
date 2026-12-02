"""Unit tests for JSON logging helpers."""

from __future__ import annotations

import json
import logging

from app.core.logging import JsonFormatter, request_id_var, setup_logging


def _record(**kwargs) -> logging.LogRecord:
    return logging.LogRecord(
        name="novels.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg=kwargs.pop("msg", "hello"),
        args=kwargs.pop("args", ()),
        exc_info=kwargs.pop("exc_info", None),
    )


class TestJsonFormatter:
    def test_basic_payload(self):
        formatter = JsonFormatter()
        payload = json.loads(formatter.format(_record()))

        assert payload["level"] == "INFO"
        assert payload["logger"] == "novels.test"
        assert payload["msg"] == "hello"
        assert payload["req"] == "-"
        assert "ts" in payload
        assert "exc" not in payload

    def test_includes_request_id(self):
        token = request_id_var.set("abc123")
        try:
            payload = json.loads(JsonFormatter().format(_record()))
        finally:
            request_id_var.reset(token)
        assert payload["req"] == "abc123"

    def test_serializes_exception(self):
        try:
            raise ValueError("kaboom")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        payload = json.loads(JsonFormatter().format(_record(exc_info=exc_info)))
        assert "ValueError" in payload["exc"]
        assert "kaboom" in payload["exc"]

    def test_interpolates_args(self):
        payload = json.loads(JsonFormatter().format(_record(msg="a=%s", args=(1,))))
        assert payload["msg"] == "a=1"

    def test_unicode_is_not_escaped(self):
        payload = json.loads(JsonFormatter().format(_record(msg="中文日志")))
        assert payload["msg"] == "中文日志"


class TestSetupLogging:
    def test_is_idempotent(self):
        root = logging.getLogger()
        before = len(root.handlers)
        setup_logging()
        setup_logging()
        assert len(root.handlers) == before
        assert getattr(root, "_novels_configured", False) is True
