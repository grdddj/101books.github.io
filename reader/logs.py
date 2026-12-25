"""Everything goes to stderr; under systemd as one JSON object per line, ready for Loki.

Three kinds of entries share the format: requests (`request`), business events (`event` with
its `context`) and ordinary messages. The file is the same in every app, see ~/app-standard.
"""

import json
import logging
import os
import re
import time
from enum import StrEnum
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

PRIORITIES = {"DEBUG": 7, "INFO": 6, "WARNING": 4, "ERROR": 3, "CRITICAL": 2}
CLIENT_CLOSED = 499  # nginx's number for a visitor who left before the answer

event_log = logging.getLogger("event")
request_log = logging.getLogger("request")


class JournalFormatter(logging.Formatter):
    """The prefix gives the entry its level, so `journalctl -p err` works."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "message": record.getMessage(),
            "level": record.levelname.lower(),
            "logger": record.name,
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            entry["traceback"] = self.formatException(record.exc_info)
        line = json.dumps(entry, ensure_ascii=False, default=str)
        return f"<{PRIORITIES.get(record.levelname, 6)}>{line}"


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        context = getattr(record, "fields", {}).get("context")
        return super().format(record) + (f" {context}" if context else "")


def log_event(event: StrEnum, **context: Any) -> None:
    """Record that something happened in the app. Never pass passwords or tokens."""
    known = {name: value for name, value in context.items() if value is not None}
    event_log.info(event.value, extra={"fields": {"event": event.value, "context": known}})


def visitor_ip(scope: Scope) -> str:
    # The last proxy is Cloudflare, so its headers name the visitor. They can be forged,
    # which makes this good for the log only.
    headers = dict(scope["headers"])
    forwarded = headers.get(b"cf-connecting-ip") or headers.get(b"x-forwarded-for", b"")
    client = scope.get("client") or ("-",)
    return forwarded.decode("latin-1").split(",")[0].strip() or client[0]


class RequestLog:
    """One entry per request or WebSocket. A query is never logged: it can hold a token.

    An app names the visitor with `request.state.user = ...`. `secret_path` has one group,
    the part to keep in front of a secret: `^(/ping/)[^/]+`.
    """

    def __init__(self, app: ASGIApp, secret_path: str | None = None) -> None:
        self.app = app
        self.secret_path = re.compile(secret_path) if secret_path else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        status = CLIENT_CLOSED
        start = time.perf_counter()

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "websocket.accept":
                status = 101
            elif message["type"] == "websocket.close" and status == CLIENT_CLOSED:
                status = 403
            await send(message)

        try:
            await self.app(scope, receive, watch)
        except Exception:
            status = 500
            raise
        finally:
            self.log(scope, status, round((time.perf_counter() - start) * 1000, 1))

    def log(self, scope: Scope, status: int, duration_ms: float) -> None:
        path = scope["path"]
        if path.endswith("/healthz") and status == 200:
            return
        if self.secret_path:
            path = self.secret_path.sub(r"\1***", path)
        method = scope.get("method", "WEBSOCKET")
        agent = dict(scope["headers"]).get(b"user-agent", b"").decode("latin-1")
        request = {
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": duration_ms,
            "ip": visitor_ip(scope),
            "user": scope.get("state", {}).get("user"),
            "agent": agent[:200],
        }
        request_log.log(
            logging.ERROR if status >= 500 else logging.INFO,
            "%s %s %d %.0fms",
            method,
            path,
            status,
            duration_ms,
            extra={"fields": {"request": request}},
        )


def is_not_websocket_line(record: logging.LogRecord) -> bool:
    # RequestLog covers them, and these would contain the query
    message = record.getMessage()
    return '"WebSocket ' not in message and message not in ("connection open", "connection closed")


def configure_logging() -> None:
    handler = logging.StreamHandler()
    if "JOURNAL_STREAM" in os.environ:
        handler.setFormatter(JournalFormatter())
    else:
        handler.setFormatter(ConsoleFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("uvicorn.access").disabled = True  # RequestLog replaces it
    logging.getLogger("uvicorn.error").addFilter(is_not_websocket_line)
    for client in ("httpx", "httpx2"):
        logging.getLogger(client).setLevel(logging.WARNING)  # their lines contain whole addresses
