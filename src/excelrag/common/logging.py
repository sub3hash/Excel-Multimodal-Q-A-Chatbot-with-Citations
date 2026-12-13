"""Structured JSON logging that Cloud Logging parses natively (severity, trace, labels)."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar

_trace_ctx: ContextVar[str] = ContextVar("trace", default="")
_tenant_ctx: ContextVar[str] = ContextVar("tenant", default="")


def bind_context(trace: str = "", tenant: str = "") -> None:
    """Attach a trace id and tenant to every log line in this request/task."""
    if trace:
        _trace_ctx.set(trace)
    if tenant:
        _tenant_ctx.set(tenant)


class JsonFormatter(logging.Formatter):
    """Formats a log record as one JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialize the record with Cloud Logging field names."""
        payload = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "tenant": _tenant_ctx.get(),
            "logging.googleapis.com/trace": _trace_ctx.get(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def get_logger(name: str) -> logging.Logger:
    """Return a logger that writes JSON to stdout."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(logger: logging.Logger, message: str, **fields: object) -> None:
    """Log a message with structured fields."""
    logger.info(message, extra={"fields": fields})
