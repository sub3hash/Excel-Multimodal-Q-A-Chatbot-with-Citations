"""Ingestion worker (Cloud Run, Pub/Sub push target): one storage event in, one document ingested."""

from __future__ import annotations

import os

from excelrag.common.logging import bind_context, get_logger, log_event
from excelrag.common.resilience import is_transient
from excelrag.container import Container
from excelrag.ingestion.events import InvalidEvent, doc_from_pubsub
from excelrag.ingestion.xlsx_reader import XlsxSecurityError
from excelrag.web.http import Request, Response, Router, serve

log = get_logger(__name__)


def build_router(c: Container) -> Router:
    """Register the worker routes."""
    r = Router()

    @r.route("GET", "/healthz")
    def health(_: Request) -> Response:
        """Liveness probe."""
        return Response.json({"ok": True})

    @r.route("POST", "/pubsub")
    def handle(req: Request) -> Response:
        """2xx = ack (done, skipped or permanently bad); 5xx = nack so Pub/Sub retries, then dead-letters."""
        try:
            doc = doc_from_pubsub(req.json())
        except InvalidEvent as exc:
            log_event(log, "event_ignored", reason=str(exc))
            return Response(204)
        bind_context(tenant=doc.tenant_id, trace=doc.doc_id)
        try:
            outcome = c.pipeline().run(doc)
            log_event(log, "ingest_done", doc_id=doc.doc_id, status=outcome.status.value, **outcome.metrics)
            return Response(204)
        except (XlsxSecurityError, ValueError, KeyError) as exc:
            log_event(log, "ingest_rejected", doc_id=doc.doc_id, error=str(exc))
            return Response(204)          # retrying won't help; status is FAILED in the manifest
        except Exception as exc:  # noqa: BLE001
            if is_transient(exc):
                return Response.json({"error": "transient, retry"}, 503)
            log.exception("ingest_failed")
            return Response.json({"error": str(exc)[:300]}, 500)

    return r


def main() -> None:
    """Start the worker."""
    serve(build_router(Container()), int(os.environ.get("PORT", "8080")), max_body_bytes=1024 * 1024)


if __name__ == "__main__":
    main()
