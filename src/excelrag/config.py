"""Typed, immutable application settings loaded once from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _env(name: str, default: str) -> str:
    """Read one environment variable with a default."""
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    """All runtime configuration in one place (12-factor style)."""

    backend: str                  # "gcp" (BigQuery), "scale" (Spanner + Vector Search + SQLite snapshots), "memory"
    project_id: str
    location: str                 # Vertex AI endpoint: "global" (Gemini 4 + gemini-embedding-2), or "us"/"eu"
    bq_location: str              # BigQuery dataset location
    dataset_prefix: str           # per-tenant dataset = f"{prefix}_{tenant}"
    raw_bucket: str               # GCS bucket where Excel files land
    asset_bucket: str             # GCS bucket for extracted images
    llm_model: str
    vision_model: str
    llm_thinking_level: str       # Gemini 4: LOW | MEDIUM | HIGH | XHIGH (thinking tokens bill as output)
    embedding_model: str
    embedding_dim: int
    embed_query_prefix: str       # gemini-embedding-2 uses task instructions in the text, not task_type
    embed_doc_prefix: str
    llm_seed: int
    top_k: int
    max_sql_rows: int
    max_bytes_billed: int         # hard cap per SQL query
    text_cell_min_chars: int      # cells longer than this are chunked as free text
    chunk_chars: int
    chunk_overlap: int
    embed_batch_size: int
    enrich_workers: int
    cache_ttl_seconds: int
    cache_max_items: int
    max_file_mb: int
    # ---- planet-scale backend ----
    spanner_instance: str
    spanner_database: str
    snapshot_bucket: str          # per-document SQLite snapshots
    tenant_db_cache_mb: int       # memory budget for hot tenant DBs per instance
    vs_location: str              # Vector Search is regional
    vs_index: str                 # projects/.../indexes/...
    vs_endpoint: str              # projects/.../indexEndpoints/...
    vs_deployed_index_id: str
    cell_id: str                  # which cell (independent stack) this instance belongs to


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Build settings once per process (cached singleton)."""
    return Settings(
        backend=_env("EXCELRAG_BACKEND", "gcp"),
        project_id=_env("GOOGLE_CLOUD_PROJECT", "local-project"),
        location=_env("GOOGLE_CLOUD_LOCATION", "global"),
        bq_location=_env("BQ_LOCATION", "US"),
        dataset_prefix=_env("BQ_DATASET_PREFIX", "excelrag"),
        raw_bucket=_env("RAW_BUCKET", "excelrag-raw"),
        asset_bucket=_env("ASSET_BUCKET", "excelrag-assets"),
        llm_model=_env("LLM_MODEL", "gemini-4-hydrogen"),
        vision_model=_env("VISION_MODEL", "gemini-4-hydrogen"),
        llm_thinking_level=_env("LLM_THINKING_LEVEL", "LOW"),
        embedding_model=_env("EMBEDDING_MODEL", "gemini-embedding-2"),
        embedding_dim=int(_env("EMBEDDING_DIM", "768")),
        embed_query_prefix=_env("EMBED_QUERY_PREFIX", "task: search result | query: "),
        embed_doc_prefix=_env("EMBED_DOC_PREFIX", "title: none | text: "),
        llm_seed=int(_env("LLM_SEED", "42")),
        top_k=int(_env("TOP_K", "8")),
        max_sql_rows=int(_env("MAX_SQL_ROWS", "200")),
        max_bytes_billed=int(_env("MAX_BYTES_BILLED", str(2 * 1024**3))),
        text_cell_min_chars=int(_env("TEXT_CELL_MIN_CHARS", "200")),
        chunk_chars=int(_env("CHUNK_CHARS", "1500")),
        chunk_overlap=int(_env("CHUNK_OVERLAP", "200")),
        embed_batch_size=int(_env("EMBED_BATCH_SIZE", "100")),
        enrich_workers=int(_env("ENRICH_WORKERS", "8")),
        cache_ttl_seconds=int(_env("CACHE_TTL_SECONDS", "600")),
        cache_max_items=int(_env("CACHE_MAX_ITEMS", "5000")),
        max_file_mb=int(_env("MAX_FILE_MB", "200")),
        spanner_instance=_env("SPANNER_INSTANCE", "excelrag"),
        spanner_database=_env("SPANNER_DATABASE", "excelrag"),
        snapshot_bucket=_env("SNAPSHOT_BUCKET", _env("ASSET_BUCKET", "excelrag-assets")),
        tenant_db_cache_mb=int(_env("TENANT_DB_CACHE_MB", "1024")),
        vs_location=_env("VECTOR_SEARCH_LOCATION", "us-central1"),
        vs_index=_env("VECTOR_SEARCH_INDEX", ""),
        vs_endpoint=_env("VECTOR_SEARCH_ENDPOINT", ""),
        vs_deployed_index_id=_env("VECTOR_SEARCH_DEPLOYED_INDEX_ID", "excelrag_deployed"),
        cell_id=_env("CELL_ID", "cell-0"),
    )
