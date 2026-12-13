"""Public API service (Cloud Run): chat, upload, cited image assets, health and the chat UI."""

from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

from excelrag.common.logging import bind_context
from excelrag.container import Container
from excelrag.ingestion.events import doc_from_object, upload_path
from excelrag.web.auth import TenantResolver
from excelrag.web.http import HttpError, Request, Response, Router, serve

_UI = Path(__file__).with_name("static") / "index.html"
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def safe_file_name(name: str) -> str:
    """Keep a plain, safe file name (no paths)."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    base = re.sub(r"[^A-Za-z0-9 ._-]", "_", base)[:200]
    if not base.lower().endswith((".xlsx", ".xlsm")):
        raise HttpError(415, "only .xlsx and .xlsm files are supported")
    return base


def build_router(c: Container, auth: TenantResolver) -> Router:
    """Register all API routes."""
    r = Router()

    @r.route("GET", "/healthz")
    def health(_: Request) -> Response:
        """Liveness probe."""
        return Response.json({"ok": True, "backend": c.s.backend})

    @r.route("GET", "/")
    def ui(_: Request) -> Response:
        """Serve the chat page."""
        return Response(200, _UI.read_bytes(), "text/html; charset=utf-8")

    @r.route("POST", "/v1/chat")
    def chat(req: Request) -> Response:
        """Answer a question with citations."""
        tenant = auth.resolve(req)
        bind_context(tenant=tenant)
        question = str(req.json().get("question", "")).strip()
        if not question:
            raise HttpError(400, "question is required")
        return Response.json(c.qa.ask(tenant, question).to_dict())

    @r.route("POST", "/v1/documents")
    def upload(req: Request) -> Response:
        """Store an Excel file; in GCP the storage event triggers the pipeline, locally it runs inline."""
        tenant = auth.resolve(req)
        name = safe_file_name(req.headers.get("x-file-name", "upload.xlsx"))
        if not req.body:
            raise HttpError(400, "empty file")
        path = upload_path(tenant, name)
        uri = c.blobs.write(c.s.raw_bucket, path, req.body, _XLSX_MIME)
        if c.s.backend != "memory":
            return Response.json({"status": "queued", "uri": uri}, 202)
        doc = doc_from_object(c.s.raw_bucket, path, hashlib.md5(req.body).hexdigest(), scheme="mem")
        outcome = c.pipeline().run(doc)
        return Response.json({"status": outcome.status.value, "doc_id": doc.doc_id, "metrics": outcome.metrics})

    @r.route("GET", "/v1/assets")
    def asset(req: Request) -> Response:
        """Return a cited image, only if it belongs to the caller's tenant."""
        tenant = auth.resolve(req)
        uri = req.query.get("uri", "")
        allowed = (f"gs://{c.s.asset_bucket}/{tenant}/", f"mem://{c.s.asset_bucket}/{tenant}/")
        if not uri.startswith(allowed) or ".." in uri:
            raise HttpError(403, "asset not available")
        ext = uri.rsplit(".", 1)[-1].lower()
        return Response(200, c.blobs.read(uri), f"image/{'jpeg' if ext == 'jpg' else ext}",
                        {"Cache-Control": "private, max-age=3600"})

    return r


def main() -> None:
    """Start the API (PORT is set by Cloud Run)."""
    container = Container()
    if container.s.backend == "memory":
        seed = os.environ.get("LOCAL_SEED_DIR")
        if seed:
            threading.Thread(target=_seed_local, args=(container, Path(seed)), daemon=True).start()
    serve(build_router(container, TenantResolver()), int(os.environ.get("PORT", "8080")),
          max_body_bytes=int(os.environ.get("MAX_UPLOAD_MB", "32")) * 1024 * 1024)


def _seed_local(c: Container, folder: Path) -> None:
    """Ingest every workbook in a folder for the 'demo' tenant (local mode only)."""
    for f in sorted(folder.glob("*.xls[xm]")):
        data = f.read_bytes()
        path = upload_path("demo", f.name)
        c.blobs.write(c.s.raw_bucket, path, data, _XLSX_MIME)
        c.pipeline().run(doc_from_object(c.s.raw_bucket, path, hashlib.md5(data).hexdigest(), scheme="mem"))


if __name__ == "__main__":
    main()
