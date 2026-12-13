"""Planet-scale table repository: per-document SQLite snapshots in GCS, merged per tenant and queried in-process.

Why: Excel data per tenant is small (KB-MB), so every API instance can hold hot tenants in memory and run SQL
locally in microseconds-to-milliseconds. There is no central SQL database in the query path, so read capacity
grows linearly with instances. Spanner only stores the catalog and snapshot pointers.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any

from excelrag.adapters.sqlite_tables import build_snapshot, merge_snapshots
from excelrag.common.logging import get_logger, log_event
from excelrag.domain.models import CatalogEntry, DocumentRef, SheetTable
from excelrag.domain.ports import BlobStore, CatalogStore, TableRepository

log = get_logger(__name__)


class QueryTimeout(RuntimeError):
    """A tenant query ran past its time budget."""


class _TenantDB:
    """One tenant's merged in-memory database plus a lock (sqlite connections are not thread-safe)."""

    def __init__(self, conn: sqlite3.Connection, version: str, size: int) -> None:
        """Wrap a connection."""
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.version = version
        self.size = size
        self.lock = threading.Lock()


class SnapshotTableRepository(TableRepository):
    """TableRepository whose data plane is in-process SQLite and whose control plane is a CatalogStore."""

    dialect = "SQLite"

    def __init__(self, blobs: BlobStore, bucket: str, catalog: CatalogStore, max_cache_mb: int = 512,
                 pointer_ttl_s: float = 15.0, query_timeout_s: float = 2.0) -> None:
        """Set storage, cache budget and timeouts."""
        self._blobs = blobs
        self._bucket = bucket
        self._catalog = catalog
        self._max_bytes = max_cache_mb * 1024 * 1024
        self._pointer_ttl = pointer_ttl_s
        self._timeout = query_timeout_s
        self._dbs: OrderedDict[str, _TenantDB] = OrderedDict()
        self._pointers: dict[str, tuple[float, dict[str, str]]] = {}
        self._lock = threading.Lock()
        self._loading: dict[str, threading.Lock] = {}

    # ----- naming: a tenant's DB only contains that tenant, so isolation is structural -----

    def qualified_name(self, tenant_id: str, table_name: str) -> str:
        """Plain quoted table name (the per-tenant DB holds no other tenant's tables)."""
        return f'"{table_name}"'

    def namespace_marker(self) -> str:
        """No cross-tenant names can exist inside a tenant DB."""
        return ""

    # ----- write path (ingestion worker) -----

    def replace_document(self, doc: DocumentRef, tables: list[SheetTable], catalog: list[CatalogEntry]) -> None:
        """Upload a new immutable snapshot, then flip the pointer atomically in the catalog store."""
        data = build_snapshot(tables)
        uri = self._blobs.write(self._bucket, f"snapshots/{doc.tenant_id}/{doc.doc_id}/{uuid.uuid4().hex}.sqlite",
                                data, "application/vnd.sqlite3")
        self._catalog.put_document(doc, catalog, uri)
        log_event(log, "snapshot_published", doc_id=doc.doc_id, bytes=len(data), tables=len(tables))

    # ----- read path (API) -----

    def list_catalog(self, tenant_id: str) -> list[CatalogEntry]:
        """Catalog from the control plane."""
        return self._catalog.list_entries(tenant_id)

    def _snapshot_pointers(self, tenant_id: str) -> dict[str, str]:
        """doc_id -> URI, cached briefly so hot tenants don't hit Spanner on every question."""
        now = time.monotonic()
        cached = self._pointers.get(tenant_id)
        if cached and cached[0] > now:
            return cached[1]
        pointers = self._catalog.snapshots(tenant_id)
        self._pointers[tenant_id] = (now + self._pointer_ttl, pointers)
        return pointers

    def _tenant_db(self, tenant_id: str) -> _TenantDB | None:
        """Get (or load once, single-flight) the tenant's merged DB for the current snapshot version."""
        pointers = self._snapshot_pointers(tenant_id)
        if not pointers:
            return None
        version = hashlib.sha256("|".join(f"{k}={v}" for k, v in sorted(pointers.items())).encode()).hexdigest()
        with self._lock:
            db = self._dbs.get(tenant_id)
            if db and db.version == version:
                self._dbs.move_to_end(tenant_id)
                return db
            gate = self._loading.setdefault(tenant_id, threading.Lock())
        with gate:
            with self._lock:
                db = self._dbs.get(tenant_id)
                if db and db.version == version:
                    return db
            blobs = [self._blobs.read(uri) for _, uri in sorted(pointers.items())]
            db = _TenantDB(merge_snapshots(blobs), version, sum(len(b) for b in blobs))
            with self._lock:
                old = self._dbs.pop(tenant_id, None)
                self._dbs[tenant_id] = db
                self._evict()
            if old:
                old.conn.close()
            log_event(log, "tenant_db_loaded", tenant=tenant_id, docs=len(blobs), bytes=db.size)
            return db

    def _evict(self) -> None:
        """Drop least-recently-used tenants until under the memory budget (caller holds the lock)."""
        while len(self._dbs) > 1 and sum(d.size for d in self._dbs.values()) > self._max_bytes:
            _, victim = self._dbs.popitem(last=False)
            victim.conn.close()

    def run_select(self, tenant_id: str, sql: str, max_rows: int) -> list[dict[str, Any]]:
        """Run a read-only query with a time budget."""
        db = self._tenant_db(tenant_id)
        if db is None:
            return []
        deadline = time.monotonic() + self._timeout
        with db.lock:
            db.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
            try:
                cur = db.conn.execute(sql)
                return [dict(r) for r in cur.fetchmany(max_rows)]
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise QueryTimeout(f"query exceeded {self._timeout}s") from exc
                raise
            finally:
                db.conn.set_progress_handler(None, 0)
