"""Minimal threaded HTTP framework on http.server: routing, JSON, errors, body limits, request ids."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from excelrag.common.logging import bind_context, get_logger

log = get_logger(__name__)


class HttpError(Exception):
    """An error that maps to an HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        """Set status and message."""
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Request:
    """Parsed incoming request."""

    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    request_id: str

    def json(self) -> dict[str, Any]:
        """Body parsed as a JSON object."""
        try:
            data = json.loads(self.body or b"{}")
        except json.JSONDecodeError as exc:
            raise HttpError(400, f"invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise HttpError(400, "JSON body must be an object")
        return data


@dataclass
class Response:
    """Outgoing response."""

    status: int = 200
    body: bytes = b""
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(cls, data: Any, status: int = 200) -> Response:
        """JSON response."""
        return cls(status, json.dumps(data, default=str).encode(), "application/json")


Handler = Callable[[Request], Response]


class Router:
    """Maps (method, path) to handlers."""

    def __init__(self) -> None:
        """Create an empty route table."""
        self._routes: dict[tuple[str, str], Handler] = {}

    def route(self, method: str, path: str) -> Callable[[Handler], Handler]:
        """Decorator that registers a handler."""
        def register(fn: Handler) -> Handler:
            """Store the handler."""
            self._routes[(method.upper(), path)] = fn
            return fn
        return register

    def dispatch(self, req: Request) -> Response:
        """Find and call the handler."""
        handler = self._routes.get((req.method, req.path))
        if handler is None:
            raise HttpError(404 if not any(p == req.path for _, p in self._routes) else 405, "not found")
        return handler(req)


def serve(router: Router, port: int, max_body_bytes: int) -> None:
    """Run a threaded HTTP server until stopped (Cloud Run sends SIGTERM on scale-in)."""

    class _Handler(BaseHTTPRequestHandler):
        """Adapts http.server to the Router."""

        protocol_version = "HTTP/1.1"

        def _handle(self) -> None:
            """Parse, dispatch, write the response."""
            rid = self.headers.get("X-Request-Id") or uuid.uuid4().hex
            trace = (self.headers.get("X-Cloud-Trace-Context") or "").split("/")[0]
            bind_context(trace=trace or rid)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > max_body_bytes:
                    raise HttpError(413, "request body too large")
                url = urlparse(self.path)
                req = Request(self.command, url.path, {k: v[0] for k, v in parse_qs(url.query).items()},
                              {k.lower(): v for k, v in self.headers.items()}, self.rfile.read(length) if length else b"",
                              rid)
                resp = router.dispatch(req)
            except HttpError as exc:
                resp = Response.json({"error": exc.message, "request_id": rid}, exc.status)
            except Exception:  # noqa: BLE001 - last-resort handler
                log.exception("unhandled_error")
                resp = Response.json({"error": "internal error", "request_id": rid}, 500)
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(resp.body)))
            self.send_header("X-Request-Id", rid)
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in resp.headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(resp.body)

        do_GET = do_POST = do_DELETE = _handle  # noqa: N815 - http.server naming

        def log_message(self, fmt: str, *args: object) -> None:
            """Silence default access logs (Cloud Run already logs requests)."""

    server = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
    server.daemon_threads = True
    log.info(f"listening on :{port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()
