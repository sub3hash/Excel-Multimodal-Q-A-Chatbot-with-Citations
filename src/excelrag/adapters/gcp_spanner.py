"""Cloud Spanner control plane: manifest, catalog + snapshot pointers, vector metadata, shared answer cache."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from google.cloud import spanner

from excelrag.common.resilience import retry
from excelrag.domain.models import (
    CatalogEntry,
    Column,
    DocStatus,
    DocumentRef,
    ImageAsset,
    TextChunk,
)
from excelrag.domain.ports import Cache, CatalogStore, ManifestRepository

_BATCH_ROWS = 2000   # keeps each commit well under Spanner's 80k-mutation limit

DDL = [
    """CREATE TABLE Manifest (
         TenantId STRING(64) NOT NULL, DocId STRING(64) NOT NULL, FileName STRING(MAX), SourceUri STRING(MAX),
         ContentHash STRING(256), Status STRING(16), Detail STRING(MAX), Metrics STRING(MAX),
         UpdatedAt TIMESTAMP OPTIONS (allow_commit_timestamp=true)
       ) PRIMARY KEY (TenantId, DocId)""",
    """CREATE TABLE Snapshots (
         TenantId STRING(64) NOT NULL, DocId STRING(64) NOT NULL, SnapshotUri STRING(MAX) NOT NULL,
         UpdatedAt TIMESTAMP OPTIONS (allow_commit_timestamp=true)
       ) PRIMARY KEY (TenantId, DocId)""",
    """CREATE TABLE Catalog (
         TenantId STRING(64) NOT NULL, DocId STRING(64) NOT NULL, TableName STRING(128) NOT NULL,
         FileName STRING(MAX), Sheet STRING(MAX), Columns STRING(MAX), RowCount INT64, HeaderRow INT64,
         FirstRow INT64, LastRow INT64, SampleRows STRING(MAX), DocVersion STRING(256)
       ) PRIMARY KEY (TenantId, DocId, TableName)""",
    """CREATE TABLE Chunks (
         TenantId STRING(64) NOT NULL, DocId STRING(64) NOT NULL, ChunkId STRING(64) NOT NULL,
         FileName STRING(MAX), Sheet STRING(MAX), CellRange STRING(64), Text STRING(MAX)
       ) PRIMARY KEY (TenantId, DocId, ChunkId)""",
    """CREATE TABLE Images (
         TenantId STRING(64) NOT NULL, DocId STRING(64) NOT NULL, ImageId STRING(64) NOT NULL,
         FileName STRING(MAX), Sheet STRING(MAX), Cell STRING(16), MimeType STRING(64), GcsUri STRING(MAX),
         Caption STRING(MAX), OcrText STRING(MAX), RowContext STRING(MAX)
       ) PRIMARY KEY (TenantId, DocId, ImageId)""",
    """CREATE TABLE AnswerCache (
         CacheKey STRING(64) NOT NULL, Payload STRING(MAX) NOT NULL, ExpiresAt TIMESTAMP NOT NULL
       ) PRIMARY KEY (CacheKey), ROW DELETION POLICY (OLDER_THAN(ExpiresAt, INTERVAL 0 DAY))""",
]


def _prefix(tenant_id: str, doc_id: str) -> spanner.KeySet:
    """KeySet covering every row of one document."""
    return spanner.KeySet(ranges=[spanner.KeyRange(start_closed=[tenant_id, doc_id], end_closed=[tenant_id, doc_id])])


class SpannerContext:
    """Shared Spanner database handle (session pool is thread-safe)."""

    def __init__(self, project_id: str, instance_id: str, database_id: str) -> None:
        """Open the database."""
        self.db = spanner.Client(project=project_id).instance(instance_id).database(database_id)

    def bootstrap(self) -> None:
        """Create missing tables (idempotent)."""
        with self.db.snapshot() as snap:
            existing = {r[0] for r in snap.execute_sql(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = ''")}
        missing = [d for d in DDL if d.split("(")[0].split()[-1] not in existing]
        if missing:
            self.db.update_ddl(missing).result(timeout=900)

    def write_batches(self, table: str, columns: tuple[str, ...], rows: list[list[Any]]) -> None:
        """insert_or_update rows in commit-sized batches."""
        for i in range(0, len(rows), _BATCH_ROWS):
            with self.db.batch() as batch:
                batch.insert_or_update(table, columns, rows[i:i + _BATCH_ROWS])


class SpannerManifest(ManifestRepository):
    """One row per document (latest version wins); single-digit-ms point reads at any scale."""

    def __init__(self, ctx: SpannerContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    @retry()
    def get_status(self, doc: DocumentRef) -> DocStatus | None:
        """Status if the stored version matches this file's hash."""
        with self._ctx.db.snapshot() as snap:
            rows = list(snap.read("Manifest", ("Status", "ContentHash"),
                                  spanner.KeySet(keys=[[doc.tenant_id, doc.doc_id]])))
        if not rows or rows[0][1] != doc.content_hash:
            return None
        return DocStatus(rows[0][0])

    @retry()
    def set_status(self, doc: DocumentRef, status: DocStatus, detail: str = "",
                   metrics: dict[str, Any] | None = None) -> None:
        """Upsert the document's status."""
        with self._ctx.db.batch() as b:
            b.insert_or_update("Manifest", ("TenantId", "DocId", "FileName", "SourceUri", "ContentHash", "Status",
                                            "Detail", "Metrics", "UpdatedAt"),
                               [[doc.tenant_id, doc.doc_id, doc.file_name, doc.source_uri, doc.content_hash,
                                 status.value, detail[:5000], json.dumps(metrics or {}), spanner.COMMIT_TIMESTAMP]])


class SpannerCatalogStore(CatalogStore):
    """Catalog rows + snapshot pointer, swapped in one transaction (readers never see a half-updated document)."""

    _COLS = ("TenantId", "DocId", "TableName", "FileName", "Sheet", "Columns", "RowCount", "HeaderRow",
             "FirstRow", "LastRow", "SampleRows", "DocVersion")

    def __init__(self, ctx: SpannerContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    @retry()
    def put_document(self, doc: DocumentRef, entries: list[CatalogEntry], snapshot_uri: str) -> None:
        """Atomic swap of catalog rows and pointer."""
        rows = [[e.tenant_id, e.doc_id, e.table_name, e.file_name, e.sheet,
                 json.dumps([c.__dict__ for c in e.columns]), e.row_count, e.header_row, e.first_row, e.last_row,
                 json.dumps(e.sample_rows, default=str), e.doc_version] for e in entries]

        def txn(t):  # noqa: ANN001, ANN202 - Spanner transaction callback
            """Delete old rows, insert new rows, move the pointer."""
            t.delete("Catalog", _prefix(doc.tenant_id, doc.doc_id))
            if rows:
                t.insert("Catalog", self._COLS, rows)
            t.insert_or_update("Snapshots", ("TenantId", "DocId", "SnapshotUri", "UpdatedAt"),
                               [[doc.tenant_id, doc.doc_id, snapshot_uri, spanner.COMMIT_TIMESTAMP]])

        self._ctx.db.run_in_transaction(txn)

    @retry()
    def list_entries(self, tenant_id: str) -> list[CatalogEntry]:
        """All catalog rows of a tenant (prefix scan on the primary key)."""
        with self._ctx.db.snapshot() as snap:
            rows = snap.read("Catalog", self._COLS, spanner.KeySet(
                ranges=[spanner.KeyRange(start_closed=[tenant_id], end_closed=[tenant_id])]))
            return [CatalogEntry(tenant_id=r[0], doc_id=r[1], table_name=r[2], file_name=r[3], sheet=r[4],
                                 columns=[Column(**c) for c in json.loads(r[5])], row_count=r[6], header_row=r[7],
                                 first_row=r[8] or 0, last_row=r[9] or 0, sample_rows=json.loads(r[10]),
                                 doc_version=r[11] or "")
                    for r in rows]

    @retry()
    def snapshots(self, tenant_id: str) -> dict[str, str]:
        """doc_id -> snapshot URI."""
        with self._ctx.db.snapshot() as snap:
            rows = snap.read("Snapshots", ("DocId", "SnapshotUri"), spanner.KeySet(
                ranges=[spanner.KeyRange(start_closed=[tenant_id], end_closed=[tenant_id])]))
            return {r[0]: r[1] for r in rows}


class SpannerVectorMetadata:
    """Text and image metadata keyed by (tenant, doc, id); Vector Search returns ids, this returns the content."""

    _CHUNK = ("TenantId", "DocId", "ChunkId", "FileName", "Sheet", "CellRange", "Text")
    _IMAGE = ("TenantId", "DocId", "ImageId", "FileName", "Sheet", "Cell", "MimeType", "GcsUri", "Caption",
              "OcrText", "RowContext")

    def __init__(self, ctx: SpannerContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    def existing_ids(self, doc: DocumentRef) -> tuple[set[str], set[str]]:
        """Chunk ids and image ids currently stored for a document."""
        with self._ctx.db.snapshot(multi_use=True) as snap:
            chunks = {r[0] for r in snap.read("Chunks", ("ChunkId",), _prefix(doc.tenant_id, doc.doc_id))}
            images = {r[0] for r in snap.read("Images", ("ImageId",), _prefix(doc.tenant_id, doc.doc_id))}
        return chunks, images

    def write(self, doc: DocumentRef, chunks: list[TextChunk], images: list[ImageAsset]) -> None:
        """Upsert all rows of a document."""
        self._ctx.write_batches("Chunks", self._CHUNK, [
            [doc.tenant_id, c.doc_id, c.chunk_id, c.file_name, c.sheet, c.cell_range, c.text] for c in chunks])
        self._ctx.write_batches("Images", self._IMAGE, [
            [doc.tenant_id, i.doc_id, i.image_id, i.file_name, i.sheet, i.cell, i.mime_type, i.gcs_uri, i.caption,
             i.ocr_text, i.row_context] for i in images])

    def delete(self, doc: DocumentRef, chunk_ids: set[str], image_ids: set[str]) -> None:
        """Remove stale rows."""
        keys_c = [[doc.tenant_id, doc.doc_id, i] for i in chunk_ids]
        keys_i = [[doc.tenant_id, doc.doc_id, i] for i in image_ids]
        for table, keys in (("Chunks", keys_c), ("Images", keys_i)):
            for i in range(0, len(keys), _BATCH_ROWS):
                with self._ctx.db.batch() as b:
                    b.delete(table, spanner.KeySet(keys=keys[i:i + _BATCH_ROWS]))

    @retry()
    def get_chunks(self, tenant_id: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], TextChunk]:
        """Batch point-read chunks by (doc_id, chunk_id)."""
        if not keys:
            return {}
        with self._ctx.db.snapshot() as snap:
            rows = snap.read("Chunks", self._CHUNK, spanner.KeySet(keys=[[tenant_id, d, c] for d, c in keys]))
            return {(r[1], r[2]): TextChunk(chunk_id=r[2], doc_id=r[1], file_name=r[3], sheet=r[4],
                                            cell_range=r[5], text=r[6]) for r in rows}

    @retry()
    def get_images(self, tenant_id: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], ImageAsset]:
        """Batch point-read images by (doc_id, image_id)."""
        if not keys:
            return {}
        with self._ctx.db.snapshot() as snap:
            rows = snap.read("Images", self._IMAGE, spanner.KeySet(keys=[[tenant_id, d, i] for d, i in keys]))
            return {(r[1], r[2]): ImageAsset(image_id=r[2], doc_id=r[1], file_name=r[3], sheet=r[4], cell=r[5],
                                             mime_type=r[6], gcs_uri=r[7], caption=r[8], ocr_text=r[9],
                                             row_context=r[10]) for r in rows}


class SpannerCache(Cache):
    """Shared answer cache across all instances and regions; expired rows are removed by a TTL policy."""

    def __init__(self, ctx: SpannerContext, ttl_seconds: int) -> None:
        """Set context and TTL."""
        self._ctx = ctx
        self._ttl = dt.timedelta(seconds=ttl_seconds)

    def get(self, key: str) -> str | None:
        """Return a live payload or None (stale reads are fine for a cache)."""
        with self._ctx.db.snapshot(exact_staleness=dt.timedelta(seconds=5)) as snap:
            rows = list(snap.read("AnswerCache", ("Payload", "ExpiresAt"), spanner.KeySet(keys=[[key]])))
        if not rows or rows[0][1] < dt.datetime.now(dt.timezone.utc):
            return None
        return rows[0][0]

    def set(self, key: str, value: str) -> None:
        """Upsert a payload with its expiry."""
        with self._ctx.db.batch() as b:
            b.insert_or_update("AnswerCache", ("CacheKey", "Payload", "ExpiresAt"),
                               [[key, value, dt.datetime.now(dt.timezone.utc) + self._ttl]])

