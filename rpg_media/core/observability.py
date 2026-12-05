"""Structured events: allowlisted fields, no input values or exception messages.

Every line carries the context of the current action (`request_id`, `session_id`, `user_id`) and goes through a
secret-pattern filter before being written; outgoing httpx calls carry the action's `X-Request-ID`, except towards
third-party providers (rpg-platform `docs/conventions-inter-services.md`, « Contexte d'une action et propagation »).
"""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
from logging.config import dictConfig
import re

LOGGER = logging.getLogger("rpg.media")
# One mutable dict per action: values bound in a worker thread or a child task stay visible to the request log.
CONTEXT: ContextVar[dict | None] = ContextVar("media_log_context", default=None)
CONTEXT_FIELDS = ("request_id", "session_id", "user_id")
# Set `extensions={NO_REQUEST_ID: True}` on a call to a third-party provider: our request ids stay on our infrastructure.
NO_REQUEST_ID = "rpg_no_request_id"

_SECRET = re.compile(
    r"(?P<pair>(?i:password|passwd|secret|token|api[_-]?key)\\?\"?\s*[=:]\s*\\?\"?)[^\s\"\\&,;}]+"
    r"|(?i:bearer)\s+[\w.~+/=-]+"
    r"|eyJ[\w-]{4,}\.[\w-]{4,}\.[\w-]*"
    r"|sk-(?:ant-|or-)?[\w-]{8,}"
    r"|AIza[\w-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?P<scheme>://)[^/\s:@\"]+:[^/\s@\"]+@"
    r"|(?P<sig>[?&](?i:sig|signature|x-amz-signature)=)[^&\s\"]+", re.S)
# Words without which no pattern can match: most lines skip the regular expression.
_TRIGGERS = ("passw", "secret", "token", "api_key", "api-key", "apikey", "bearer", "eyj", "sk-", "aiza", "private key", "://", "sig=", "signature=")


def redact(text: str) -> str:
    """Safety net: replace known secret shapes (keys, tokens, passwords, signed URLs) by `[redacted]`."""
    lowered = text.lower()
    if not any(word in lowered for word in _TRIGGERS):
        return text
    def mask(match):
        prefix = match.group("pair") or match.group("scheme") or match.group("sig") or ""
        return prefix + "[redacted]" + ("@" if match.group("scheme") else "")
    return _SECRET.sub(mask, text)


def begin(request_id: str):
    """Open the context of one action (HTTP request, MCP tool, job); returns the reset token."""
    return CONTEXT.set({"request_id": request_id})


def bind(**fields) -> None:
    """Add `session_id` / `user_id` to the current action, if any."""
    context = CONTEXT.get()
    if context is not None:
        context.update({key: str(value) for key, value in fields.items() if key in CONTEXT_FIELDS and value})


def current_request_id() -> str | None:
    return (CONTEXT.get() or {}).get("request_id")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        event = getattr(record,'event',None) if record.name=='rpg.media' and getattr(record,'event',None) in ('http_request','mcp_tool','campaign_not_allocated') else 'library_event'
        message = ('HTTP request completed' if event=='http_request' else 'MCP invocation completed' if event=='mcp_tool'
                   else 'Hub reports media not allocated on campaign' if event=='campaign_not_allocated' else 'Library event')
        fields = {"timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                  "level": record.levelname, "service": "rpg-media", "event": event, "message": message}
        fields.update(CONTEXT.get() or {})
        if record.name == "rpg.media":
            for key in ("request_id", "method", "route", "status", "duration_ms", "tool", "campaign"):
                if hasattr(record, key):
                    fields[key] = getattr(record, key)
        return redact(json.dumps(fields, ensure_ascii=False))


def propagate_request_id() -> None:
    """Every httpx call (REST clients, and httpx2 used by the MCP client of the SDK) made during an action carries
    its `X-Request-ID`, unless the caller already set one or marked the request `NO_REQUEST_ID`."""
    import importlib

    classes = []
    for name in ("httpx", "httpx2"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        classes += [module.Client, module.AsyncClient]
    for cls in classes:
        send = cls.send
        if getattr(send, "_rpg_media_request_id", False):
            continue

        def wrapper(self, request, *args, _send=send, **kwargs):
            ident = current_request_id()
            if ident and "x-request-id" not in request.headers and not request.extensions.get(NO_REQUEST_ID):
                request.headers["X-Request-ID"] = ident
            return _send(self, request, *args, **kwargs)
        wrapper._rpg_media_request_id = True
        cls.send = wrapper


LOG_CONFIG = {
    "version": 1, "disable_existing_loggers": False,
    "formatters": {"json": {"()": JsonFormatter}},
    "handlers": {"stderr": {"class": "logging.StreamHandler", "stream": "ext://sys.stderr", "formatter": "json"}},
    "root": {"level": "INFO", "handlers": ["stderr"]},
    "loggers": {name: {"handlers": [], "propagate": True, "level": "INFO"}
                for name in ("rpg.media", "uvicorn", "uvicorn.error", "uvicorn.access", "mcp", "httpx")},
}


def configure_logging():
    dictConfig(LOG_CONFIG)
    propagate_request_id()
