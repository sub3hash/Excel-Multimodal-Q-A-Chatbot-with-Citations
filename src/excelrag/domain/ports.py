"""Ports (abstract interfaces). GCP and in-memory adapters implement these, so business logic never imports a cloud SDK."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from excelrag.domain.models import (
    CatalogEntry,
    DocStatus,
    DocumentRef,
    ImageAsset,
    SheetTable,
    TextChunk,
)


class BlobStore(ABC):
    """Object storage for raw Excel files and extracted images."""

    @abstractmethod
    def read(self, uri: str) -> bytes:
        """Return the bytes stored at a URI."""

    @abstractmethod
    def write(self, bucket: str, path: str, data: bytes, mime_type: str) -> str:
        """Store bytes and return their URI."""

    @abstractmethod
    def list_uris(self, prefix_uri: str) -> list[str]:
        """List object URIs under a prefix (used for backfills)."""


class Embedder(ABC):
    """Turns text into vectors."""

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed texts that will be stored and searched."""

    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """Embed a user question."""


class ImageDescriber(ABC):
    """Describes an image (caption + visible text) using a vision model."""

    @abstractmethod
    def describe(self, data: bytes, mime_type: str, context: str) -> tuple[str, str]:
        """Return (caption, ocr_text) for an image."""


class LLM(ABC):
    """Deterministic, JSON-only text generation."""

    @abstractmethod
    def generate_json(self, system: str, prompt: str, schema: dict[str, Any],
                      images: list[tuple[bytes, str]] | None = None) -> dict[str, Any]:
        """Generate a response that matches a JSON schema."""


class ManifestRepository(ABC):
    """Tracks every document's ingestion status (idempotency + audit)."""

    @abstractmethod
    def get_status(self, doc: DocumentRef) -> DocStatus | None:
        """Status of this exact version (same content_hash) of the document, or None."""

    @abstractmethod
    def set_status(self, doc: DocumentRef, status: DocStatus, detail: str = "",
                   metrics: dict[str, Any] | None = None) -> None:
        """Record a status change."""


class TableRepository(ABC):
    """Typed sheet tables + catalog, queried with read-only SQL."""

    dialect: str = "BigQuery GoogleSQL"   # told to the planner so it writes valid SQL

    @abstractmethod
    def replace_document(self, doc: DocumentRef, tables: list[SheetTable],
                         catalog: list[CatalogEntry]) -> None:
        """Atomically replace all tables and catalog rows of one document."""

    @abstractmethod
    def list_catalog(self, tenant_id: str) -> list[CatalogEntry]:
        """All queryable tables of a tenant."""

    @abstractmethod
    def run_select(self, tenant_id: str, sql: str, max_rows: int) -> list[dict[str, Any]]:
        """Run a validated SELECT and return rows."""

    @abstractmethod
    def qualified_name(self, tenant_id: str, table_name: str) -> str:
        """Fully qualified table name used inside SQL."""

    def namespace_marker(self) -> str:
        """Substring present in every stored table name; any leftover after removing allowed names = cross-tenant attempt."""
        return "__"


class CatalogStore(ABC):
    """Low-latency store for table catalogs and per-document SQLite snapshot pointers (planet-scale backend)."""

    @abstractmethod
    def put_document(self, doc: DocumentRef, entries: list[CatalogEntry], snapshot_uri: str) -> None:
        """Atomically replace a document's catalog rows and snapshot pointer."""

    @abstractmethod
    def list_entries(self, tenant_id: str) -> list[CatalogEntry]:
        """All catalog entries of a tenant."""

    @abstractmethod
    def snapshots(self, tenant_id: str) -> dict[str, str]:
        """doc_id -> snapshot URI for a tenant."""


class VectorRepository(ABC):
    """Stores embedded text chunks and images and searches them."""

    @abstractmethod
    def replace_document(self, doc: DocumentRef, chunks: list[TextChunk],
                         images: list[ImageAsset]) -> None:
        """Atomically replace all chunks and images of one document."""

    @abstractmethod
    def search_chunks(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[TextChunk, float]]:
        """Top-k text chunks by cosine similarity."""

    @abstractmethod
    def search_images(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[ImageAsset, float]]:
        """Top-k images by cosine similarity."""


class Cache(ABC):
    """Key-value cache with expiry."""

    @abstractmethod
    def get(self, key: str) -> Any | None:
        """Return a cached value or None."""

    @abstractmethod
    def set(self, key: str, value: Any) -> None:
        """Store a value."""
