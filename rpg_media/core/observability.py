"""Structured events: allowlisted fields, no input values or exception messages."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from logging.config import dictConfig

LOGGER = logging.getLogger("rpg.media")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        event = getattr(record,'event',None) if record.name=='rpg.media' and getattr(record,'event',None) in ('http_request','mcp_tool','campaign_not_allocated') else 'library_event'
        message = ('HTTP request completed' if event=='http_request' else 'MCP invocation completed' if event=='mcp_tool'
                   else 'Hub reports media not allocated on campaign' if event=='campaign_not_allocated' else 'Library event')
        fields = {"timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                  "level": record.levelname, "service": "rpg-media", "event": event, "message": message}
        if record.name == "rpg.media":
            for key in ("request_id", "method", "route", "status", "duration_ms", "tool", "campaign"):
                if hasattr(record, key):
                    fields[key] = getattr(record, key)
        return json.dumps(fields, ensure_ascii=False)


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
