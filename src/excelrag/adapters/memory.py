"""In-memory/SQLite adapters for local development and tests (no cloud needed)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from typing import Any

from excelrag.adapters.sqlite_tables import create_tables
from excelrag.common.vectors import cosine
from excelrag.domain.models import (
    CatalogEntry,
    DocStatus,
    DocumentRef,
    ImageAsset,
    SheetTable,
    TextChunk,
)
from excelrag.domain.ports import (
    LLM,
    BlobStore,
    CatalogStore,
    Embedder,
    ImageDescriber,
    ManifestRepository,
    TableRepository,
    VectorRepository,
)


class InMemoryBlobStore(BlobStore):
    """Dict-backed object store using mem://bucket/path URIs."""

    def __init__(self) -> None:
        """Create an empty store."""
        self.objects: dict[str, bytes] = {}

    def read(self, uri: str) -> bytes:
        """Return stored bytes."""
        return self.objects[uri]

    def write(self, bucket: str, path: str, data: bytes, mime_type: str) -> str:
        """Store bytes and return a mem:// URI."""
        uri = f"mem://{bucket}/{path}"
        self.objects[uri] = data
        return uri

    def list_uris(self, prefix_uri: str) -> list[str]:
        """List stored URIs under a prefix."""
        return sorted(u for u in self.objects if u.startswith(prefix_uri))


class InMemoryManifest(ManifestRepository):
    """Dict-backed manifest."""

    def __init__(self) -> None:
        """Create an empty manifest."""
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    def get_status(self, doc: DocumentRef) -> DocStatus | None:
        """Return the stored status if it is for the same file version."""
        row = self.rows.get((doc.tenant_id, doc.doc_id))
        return row["status"] if row and row["hash"] == doc.content_hash else None

    def set_status(self, doc: DocumentRef, status: DocStatus, detail: str = "",
                   metrics: dict[str, Any] | None = None) -> None:
        """Store a status."""
        self.rows[(doc.tenant_id, doc.doc_id)] = {"status": status, "detail": detail, "hash": doc.content_hash,
                                                  "metrics": metrics or {}, "file": doc.file_name}


class SQLiteTableRepository(TableRepository):
    """Stores sheet tables in an in-memory SQLite database (stdlib)."""

    dialect = "SQLite"

    def __init__(self) -> None:
        """Open an in-memory database."""
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._catalog: dict[str, dict[str, list[CatalogEntry]]] = {}   # tenant -> doc -> entries
        self._tables: dict[str, dict[str, list[str]]] = {}              # tenant -> doc -> table names

    def qualified_name(self, tenant_id: str, table_name: str) -> str:
        """SQLite table name, namespaced by tenant."""
        return f"{_safe(tenant_id)}__{table_name}"

    def replace_document(self, doc: DocumentRef, tables: list[SheetTable],
                         catalog: list[CatalogEntry]) -> None:
        """Drop the document's old tables and create the new ones."""
        with self._lock:
            for old in self._tables.get(doc.tenant_id, {}).get(doc.doc_id, []):
                self._conn.execute(f'DROP TABLE IF EXISTS "{old}"')
            names = create_tables(self._conn, tables, lambda n: self.qualified_name(doc.tenant_id, n))
            self._tables.setdefault(doc.tenant_id, {})[doc.doc_id] = names
            self._catalog.setdefault(doc.tenant_id, {})[doc.doc_id] = catalog

    def list_catalog(self, tenant_id: str) -> list[CatalogEntry]:
        """All catalog entries of a tenant."""
        return [e for entries in self._catalog.get(tenant_id, {}).values() for e in entries]

    def run_select(self, tenant_id: str, sql: str, max_rows: int) -> list[dict[str, Any]]:
        """Execute a SELECT and return up to max_rows rows."""
        with self._lock:
            cur = self._conn.execute(sql)
            return [dict(r) for r in cur.fetchmany(max_rows)]


class InMemoryVectorRepository(VectorRepository):
    """Brute-force cosine search over in-memory lists."""

    def __init__(self) -> None:
        """Create empty indexes."""
        self._chunks: dict[str, dict[str, list[TextChunk]]] = {}
        self._images: dict[str, dict[str, list[ImageAsset]]] = {}

    def replace_document(self, doc: DocumentRef, chunks: list[TextChunk],
                         images: list[ImageAsset]) -> None:
        """Replace a document's chunks and images."""
        self._chunks.setdefault(doc.tenant_id, {})[doc.doc_id] = chunks
        self._images.setdefault(doc.tenant_id, {})[doc.doc_id] = images

    def search_chunks(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[TextChunk, float]]:
        """Top-k chunks."""
        pool = [c for cs in self._chunks.get(tenant_id, {}).values() for c in cs if c.embedding]
        return sorted(((c, cosine(vector, c.embedding or [])) for c in pool), key=lambda x: -x[1])[:k]

    def search_images(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[ImageAsset, float]]:
        """Top-k images."""
        pool = [i for imgs in self._images.get(tenant_id, {}).values() for i in imgs if i.embedding]
        return sorted(((i, cosine(vector, i.embedding or [])) for i in pool), key=lambda x: -x[1])[:k]


class HashingEmbedder(Embedder):
    """Deterministic bag-of-words hashing embedder (tests/offline only, not semantic)."""

    def __init__(self, dim: int = 256) -> None:
        """Set the vector size."""
        self.dim = dim

    def _vec(self, text: str) -> list[float]:
        """Hash each token into a bucket and L2-normalize."""
        v = [0.0] * self.dim
        for tok in re.findall(r"[a-z0-9]+", text.lower()):
            v[int(hashlib.md5(tok.encode()).hexdigest(), 16) % self.dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed many texts."""
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        """Embed one query."""
        return self._vec(text)


class StaticImageDescriber(ImageDescriber):
    """Returns a caption built from the image's row context (tests/offline only)."""

    def describe(self, data: bytes, mime_type: str, context: str) -> tuple[str, str]:
        """Return a placeholder caption and empty OCR."""
        return f"Image ({mime_type}, {len(data)} bytes) near: {context}", ""


class ScriptedLLM(LLM):
    """Returns queued JSON responses in order (tests only)."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        """Queue responses."""
        self.responses = list(responses)
        self.prompts: list[str] = []

    def generate_json(self, system: str, prompt: str, schema: dict[str, Any],
                      images: list[tuple[bytes, str]] | None = None) -> dict[str, Any]:
        """Pop the next queued response."""
        self.prompts.append(prompt)
        return json.loads(json.dumps(self.responses.pop(0)))


def _safe(text: str) -> str:
    """Make a string safe for identifiers."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", text)


class InMemoryCatalogStore(CatalogStore):
    """Dict-backed catalog + snapshot pointers (tests/local for the planet-scale backend)."""

    def __init__(self) -> None:
        """Create empty maps."""
        self._entries: dict[str, dict[str, list[CatalogEntry]]] = {}
        self._snaps: dict[str, dict[str, str]] = {}

    def put_document(self, doc: DocumentRef, entries: list[CatalogEntry], snapshot_uri: str) -> None:
        """Replace one document's entries and pointer."""
        self._entries.setdefault(doc.tenant_id, {})[doc.doc_id] = entries
        self._snaps.setdefault(doc.tenant_id, {})[doc.doc_id] = snapshot_uri

    def list_entries(self, tenant_id: str) -> list[CatalogEntry]:
        """All entries of a tenant."""
        return [e for es in self._entries.get(tenant_id, {}).values() for e in es]

    def snapshots(self, tenant_id: str) -> dict[str, str]:
        """doc_id -> snapshot URI."""
        return dict(self._snaps.get(tenant_id, {}))
