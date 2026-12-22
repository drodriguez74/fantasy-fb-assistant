"""Application logging: one handler, a request id on every line, secrets
redacted.

The root logger stays at WARNING on purpose. httpx logs each request URL at
INFO, and the Odds API key travels in that URL; only the app's own loggers
are turned up (LOG_LEVEL).
"""
import logging
import re
import uuid
from contextvars import ContextVar

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from starlette.responses import JSONResponse

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
logger = logging.getLogger("app.requests")

_REDACTIONS = [
    # key=value in URLs, reprs and JSON: apiKey, tokens, ESPN cookies, OAuth codes
    (re.compile(r"""(?i)((?:api_?key|access_token|refresh_token|token|secret|password|espn_s2|swid|client_secret|authorization_code|code)["']?\s*[=:]\s*["']?)(?!\d{3}\b)[^&\s"',}]{6,}"""), r"\1[redacted]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [redacted]"),
    # credentials inside a connection string
    (re.compile(r"(\b[a-z][a-z0-9+]*://[^:/\s]+:)[^@\s]+@"), r"\1[redacted]@"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.request_id = request_id_var.get()
        return redact(super().format(record))


def setup_logging(level: str = "INFO") -> None:
    """Safe to call more than once: the app's handler is added only once."""
    root = logging.getLogger()
    if not any(isinstance(h.formatter, RedactingFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(RedactingFormatter(
            "%(asctime)s %(levelname)s [%(name)s] [req %(request_id)s] %(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.WARNING)
    chosen = logging.getLevelName(level.upper())
    logging.getLogger("app").setLevel(chosen if isinstance(chosen, int) else logging.INFO)


class RequestContextMiddleware:
    """Give each request an id (returned as X-Request-ID) and log anything
    that escapes the route handlers. Plain ASGI, so the id stays set for the
    whole request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex[:12]
        reset = request_id_var.set(request_id)
        started = False

        async def send_with_id(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = [*message.get("headers", []), (b"x-request-id", request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            # Path only: query strings can carry secrets.
            logger.exception("Unhandled error on %s %s", scope["method"], scope["path"])
            if started:
                raise
            await JSONResponse({"detail": "Internal server error"}, status_code=500)(scope, receive, send_with_id)
        finally:
            request_id_var.reset(reset)


async def log_server_errors(request: Request, exc):
    """Routes turn failures into HTTPException(500, ...) without logging
    them. Log those here, with the original traceback, then respond as usual."""
    if exc.status_code >= 500:
        cause = exc.__cause__ or exc.__context__
        logger.error("%s on %s %s: %s", exc.status_code, request.method, request.url.path, exc.detail,
                     exc_info=(type(cause), cause, cause.__traceback__) if cause else None)
    return await http_exception_handler(request, exc)
