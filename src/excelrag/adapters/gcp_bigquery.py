"""BigQuery adapters: manifest, typed sheet tables + catalog, and vector search over chunks/images."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from decimal import Decimal
from typing import Any

from google.cloud import bigquery

from excelrag.common.resilience import retry
from excelrag.domain.models import (
    CatalogEntry,
    Column,
    DocStatus,
    DocumentRef,
    ImageAsset,
    SheetTable,
    TextChunk,
)
from excelrag.domain.ports import ManifestRepository, TableRepository, VectorRepository

_STAGING_TTL = dt.timedelta(hours=6)


def _safe(text: str) -> str:
    """Identifier-safe version of a string."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", text)[:900]


def _now() -> str:
    """Current UTC time as ISO text for TIMESTAMP columns."""
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _jsonable(value: Any) -> Any:
    """Convert BigQuery result values into JSON-friendly Python values."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    return value


class BigQueryContext:
    """Shared client + naming rules (one per process)."""

    CORE_DDL = [
        """CREATE TABLE IF NOT EXISTS `{core}.manifest` (
             tenant_id STRING NOT NULL, doc_id STRING NOT NULL, file_name STRING, source_uri STRING,
             content_hash STRING, status STRING, detail STRING, metrics STRING, updated_at TIMESTAMP)
           PARTITION BY DATE(updated_at) CLUSTER BY tenant_id, doc_id""",
        """CREATE TABLE IF NOT EXISTS `{core}.catalog` (
             tenant_id STRING NOT NULL, doc_id STRING NOT NULL, file_name STRING, sheet STRING,
             table_name STRING, columns STRING, row_count INT64, header_row INT64, sample_rows STRING,
             first_row INT64, last_row INT64, doc_version STRING, updated_at TIMESTAMP)
           CLUSTER BY tenant_id, doc_id""",
        """CREATE TABLE IF NOT EXISTS `{core}.chunks` (
             tenant_id STRING NOT NULL, doc_id STRING NOT NULL, chunk_id STRING NOT NULL, file_name STRING,
             sheet STRING, cell_range STRING, text STRING, embedding ARRAY<FLOAT64>)
           CLUSTER BY tenant_id, doc_id""",
        """CREATE TABLE IF NOT EXISTS `{core}.images` (
             tenant_id STRING NOT NULL, doc_id STRING NOT NULL, image_id STRING NOT NULL, file_name STRING,
             sheet STRING, cell STRING, mime_type STRING, gcs_uri STRING, caption STRING, ocr_text STRING,
             row_context STRING, embedding ARRAY<FLOAT64>)
           CLUSTER BY tenant_id, doc_id""",
    ]

    def __init__(self, project_id: str, location: str, prefix: str, max_bytes_billed: int) -> None:
        """Create the client and remember naming settings."""
        self.client = bigquery.Client(project=project_id, location=location)
        self.project = project_id
        self.location = location
        self.prefix = prefix
        self.max_bytes_billed = max_bytes_billed

    @property
    def core(self) -> str:
        """Fully qualified core dataset (shared, tenant-clustered tables)."""
        return f"{self.project}.{self.prefix}_core"

    def tenant_dataset(self, tenant_id: str) -> str:
        """Fully qualified per-tenant dataset holding that tenant's sheet tables."""
        return f"{self.project}.{self.prefix}_t_{_safe(tenant_id).lower()}"

    def bootstrap(self) -> None:
        """Create the core dataset and tables if missing (idempotent)."""
        ds = bigquery.Dataset(self.core)
        ds.location = self.location
        self.client.create_dataset(ds, exists_ok=True)
        for ddl in self.CORE_DDL:
            self.client.query(ddl.format(core=self.core)).result()

    def ensure_tenant_dataset(self, tenant_id: str) -> str:
        """Create the tenant dataset if missing and return its name."""
        ds = bigquery.Dataset(self.tenant_dataset(tenant_id))
        ds.location = self.location
        ds.labels = {"tenant": _safe(tenant_id).lower()[:63]}
        self.client.create_dataset(ds, exists_ok=True)
        return ds.dataset_id

    @retry()
    def query(self, sql: str, params: list[Any] | None = None, labels: dict[str, str] | None = None,
              max_bytes: int | None = None) -> bigquery.table.RowIterator:
        """Run a query with cost cap, labels and parameters."""
        cfg = bigquery.QueryJobConfig(query_parameters=params or [], labels=labels or {},
                                      maximum_bytes_billed=max_bytes or self.max_bytes_billed)
        return self.client.query(sql, job_config=cfg).result()

    @retry()
    def load_json(self, table: str, rows: list[dict[str, Any]], schema: list[bigquery.SchemaField],
                  truncate: bool, expires: dt.timedelta | None = None) -> None:
        """Batch-load rows with a load job (free, no streaming buffer)."""
        cfg = bigquery.LoadJobConfig(
            schema=schema,
            write_disposition="WRITE_TRUNCATE" if truncate else "WRITE_APPEND",
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        )
        self.client.load_table_from_json(rows, table, job_config=cfg).result()
        if expires:
            t = self.client.get_table(table)
            t.expires = dt.datetime.now(dt.timezone.utc) + expires
            self.client.update_table(t, ["expires"])

    def replace_rows(self, target: str, tenant_id: str, doc_id: str, rows: list[dict[str, Any]],
                     schema: list[bigquery.SchemaField]) -> None:
        """Atomically swap one document's rows in a shared table (stage -> transaction -> drop stage)."""
        staging = f"{self.core}._stg_{target.split('.')[-1]}_{uuid.uuid4().hex[:12]}"
        cols = ", ".join(f.name for f in schema)
        p = [bigquery.ScalarQueryParameter("t", "STRING", tenant_id),
             bigquery.ScalarQueryParameter("d", "STRING", doc_id)]
        if rows:
            self.load_json(staging, rows, schema, truncate=True, expires=_STAGING_TTL)
            insert = f"INSERT INTO `{target}` ({cols}) SELECT {cols} FROM `{staging}`;"
        else:
            insert = ""
        try:
            self.query(f"""BEGIN TRANSACTION;
                DELETE FROM `{target}` WHERE tenant_id = @t AND doc_id = @d;
                {insert}
                COMMIT TRANSACTION;""", p)
        finally:
            if rows:
                self.client.delete_table(staging, not_found_ok=True)


class BigQueryManifest(ManifestRepository):
    """Append-only status log; latest row per document wins."""

    def __init__(self, ctx: BigQueryContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    def get_status(self, doc: DocumentRef) -> DocStatus | None:
        """Latest status of a document."""
        rows = list(self._ctx.query(
            f"SELECT status, content_hash FROM `{self._ctx.core}.manifest` WHERE tenant_id=@t AND doc_id=@d "
            "ORDER BY updated_at DESC LIMIT 1",
            [bigquery.ScalarQueryParameter("t", "STRING", doc.tenant_id),
             bigquery.ScalarQueryParameter("d", "STRING", doc.doc_id)]))
        if not rows or rows[0]["content_hash"] != doc.content_hash:
            return None
        return DocStatus(rows[0]["status"])

    def set_status(self, doc: DocumentRef, status: DocStatus, detail: str = "",
                   metrics: dict[str, Any] | None = None) -> None:
        """Append a status row."""
        row = {"tenant_id": doc.tenant_id, "doc_id": doc.doc_id, "file_name": doc.file_name,
               "source_uri": doc.source_uri, "content_hash": doc.content_hash, "status": status.value,
               "detail": detail[:5000], "metrics": json.dumps(metrics or {}), "updated_at": _now()}
        errors = self._ctx.client.insert_rows_json(f"{self._ctx.core}.manifest", [row])
        if errors:
            raise RuntimeError(f"manifest insert failed: {errors}")


class BigQueryTableRepository(TableRepository):
    """One typed BigQuery table per sheet in a per-tenant dataset; catalog in the core dataset."""

    dialect = "BigQuery GoogleSQL"
    _CATALOG_SCHEMA = [bigquery.SchemaField(n, t) for n, t in [
        ("tenant_id", "STRING"), ("doc_id", "STRING"), ("file_name", "STRING"), ("sheet", "STRING"),
        ("table_name", "STRING"), ("columns", "STRING"), ("row_count", "INT64"), ("header_row", "INT64"),
        ("sample_rows", "STRING"), ("first_row", "INT64"), ("last_row", "INT64"), ("doc_version", "STRING"),
        ("updated_at", "TIMESTAMP")]]

    def __init__(self, ctx: BigQueryContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    def qualified_name(self, tenant_id: str, table_name: str) -> str:
        """`project.dataset.table` for SQL."""
        return f"`{self._ctx.tenant_dataset(tenant_id)}.{table_name}`"

    def namespace_marker(self) -> str:
        """Every dataset of this app starts with the prefix."""
        return f"{self._ctx.prefix}_"

    def replace_document(self, doc: DocumentRef, tables: list[SheetTable],
                         catalog: list[CatalogEntry]) -> None:
        """Load sheet tables, drop stale ones, then swap catalog rows (catalog swap = visibility switch)."""
        self._ctx.ensure_tenant_dataset(doc.tenant_id)
        dataset = self._ctx.tenant_dataset(doc.tenant_id)
        for t in tables:
            schema = [bigquery.SchemaField(c.name, c.dtype, description=c.header[:1024]) for c in t.columns]
            schema.append(bigquery.SchemaField("_row", "INT64", description="Excel row number"))
            self._ctx.load_json(f"{dataset}.{t.table_name}", t.rows, schema, truncate=True)
        old = {e.table_name for e in self._catalog_rows(doc.tenant_id, doc.doc_id)}
        rows = [{"tenant_id": e.tenant_id, "doc_id": e.doc_id, "file_name": e.file_name, "sheet": e.sheet,
                 "table_name": e.table_name, "columns": json.dumps([c.__dict__ for c in e.columns]),
                 "row_count": e.row_count, "header_row": e.header_row,
                 "sample_rows": json.dumps(e.sample_rows, default=str), "first_row": e.first_row,
                 "last_row": e.last_row, "doc_version": e.doc_version, "updated_at": _now()} for e in catalog]
        self._ctx.replace_rows(f"{self._ctx.core}.catalog", doc.tenant_id, doc.doc_id, rows, self._CATALOG_SCHEMA)
        for stale in old - {t.table_name for t in tables}:
            self._ctx.client.delete_table(f"{dataset}.{stale}", not_found_ok=True)

    def _catalog_rows(self, tenant_id: str, doc_id: str | None = None) -> list[CatalogEntry]:
        """Read catalog rows for a tenant (optionally one document)."""
        params = [bigquery.ScalarQueryParameter("t", "STRING", tenant_id)]
        where = "tenant_id=@t"
        if doc_id:
            where += " AND doc_id=@d"
            params.append(bigquery.ScalarQueryParameter("d", "STRING", doc_id))
        out = []
        for r in self._ctx.query(f"SELECT * FROM `{self._ctx.core}.catalog` WHERE {where}", params):
            out.append(CatalogEntry(
                tenant_id=r["tenant_id"], doc_id=r["doc_id"], file_name=r["file_name"], sheet=r["sheet"],
                table_name=r["table_name"], columns=[Column(**c) for c in json.loads(r["columns"])],
                row_count=r["row_count"], header_row=r["header_row"], sample_rows=json.loads(r["sample_rows"]),
                first_row=r["first_row"] or 0, last_row=r["last_row"] or 0, doc_version=r["doc_version"] or ""))
        return out

    def list_catalog(self, tenant_id: str) -> list[CatalogEntry]:
        """All tables of a tenant."""
        return self._catalog_rows(tenant_id)

    def run_select(self, tenant_id: str, sql: str, max_rows: int) -> list[dict[str, Any]]:
        """Run a guarded SELECT with a bytes cap and tenant label."""
        it = self._ctx.query(sql, labels={"tenant": _safe(tenant_id).lower()[:63], "app": "excelrag"})
        out = []
        for i, row in enumerate(it):
            if i >= max_rows:
                break
            out.append({k: _jsonable(v) for k, v in row.items()})
        return out


class BigQueryVectorRepository(VectorRepository):
    """Chunks and images with embeddings in tenant-clustered core tables; searched with VECTOR_SEARCH."""

    _CHUNK_SCHEMA = [bigquery.SchemaField(n, t) for n, t in [
        ("tenant_id", "STRING"), ("doc_id", "STRING"), ("chunk_id", "STRING"), ("file_name", "STRING"),
        ("sheet", "STRING"), ("cell_range", "STRING"), ("text", "STRING")]] + [
        bigquery.SchemaField("embedding", "FLOAT64", mode="REPEATED")]
    _IMAGE_SCHEMA = [bigquery.SchemaField(n, t) for n, t in [
        ("tenant_id", "STRING"), ("doc_id", "STRING"), ("image_id", "STRING"), ("file_name", "STRING"),
        ("sheet", "STRING"), ("cell", "STRING"), ("mime_type", "STRING"), ("gcs_uri", "STRING"),
        ("caption", "STRING"), ("ocr_text", "STRING"), ("row_context", "STRING")]] + [
        bigquery.SchemaField("embedding", "FLOAT64", mode="REPEATED")]

    def __init__(self, ctx: BigQueryContext) -> None:
        """Use the shared context."""
        self._ctx = ctx

    def replace_document(self, doc: DocumentRef, chunks: list[TextChunk], images: list[ImageAsset]) -> None:
        """Swap one document's chunks and images."""
        crow = [{"tenant_id": doc.tenant_id, "doc_id": c.doc_id, "chunk_id": c.chunk_id, "file_name": c.file_name,
                 "sheet": c.sheet, "cell_range": c.cell_range, "text": c.text, "embedding": c.embedding or []}
                for c in chunks]
        irow = [{"tenant_id": doc.tenant_id, "doc_id": i.doc_id, "image_id": i.image_id, "file_name": i.file_name,
                 "sheet": i.sheet, "cell": i.cell, "mime_type": i.mime_type, "gcs_uri": i.gcs_uri,
                 "caption": i.caption, "ocr_text": i.ocr_text, "row_context": i.row_context,
                 "embedding": i.embedding or []} for i in images]
        self._ctx.replace_rows(f"{self._ctx.core}.chunks", doc.tenant_id, doc.doc_id, crow, self._CHUNK_SCHEMA)
        self._ctx.replace_rows(f"{self._ctx.core}.images", doc.tenant_id, doc.doc_id, irow, self._IMAGE_SCHEMA)

    def _search(self, table: str, tenant_id: str, vector: list[float], k: int) -> list[dict[str, Any]]:
        """Tenant-filtered cosine VECTOR_SEARCH."""
        sql = f"""SELECT base.*, distance FROM VECTOR_SEARCH(
                    (SELECT * EXCEPT(tenant_id) FROM `{self._ctx.core}.{table}` WHERE tenant_id = @t),
                    'embedding', (SELECT @q AS embedding),
                    top_k => {int(k)}, distance_type => 'COSINE')
                  ORDER BY distance"""
        params = [bigquery.ScalarQueryParameter("t", "STRING", tenant_id),
                  bigquery.ArrayQueryParameter("q", "FLOAT64", vector)]
        return [dict(r.items()) for r in self._ctx.query(sql, params, labels={"app": "excelrag"})]

    def search_chunks(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[TextChunk, float]]:
        """Top-k chunks with similarity = 1 - cosine distance."""
        return [(TextChunk(chunk_id=r["chunk_id"], doc_id=r["doc_id"], file_name=r["file_name"], sheet=r["sheet"],
                           cell_range=r["cell_range"], text=r["text"]), 1 - float(r["distance"]))
                for r in self._search("chunks", tenant_id, vector, k)]

    def search_images(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[ImageAsset, float]]:
        """Top-k images."""
        return [(ImageAsset(image_id=r["image_id"], doc_id=r["doc_id"], file_name=r["file_name"], sheet=r["sheet"],
                            cell=r["cell"], mime_type=r["mime_type"], gcs_uri=r["gcs_uri"], caption=r["caption"],
                            ocr_text=r["ocr_text"], row_context=r["row_context"]), 1 - float(r["distance"]))
                for r in self._search("images", tenant_id, vector, k)]
