"""Pipeline pattern: ordered, single-purpose stages (Template Method) with observers for logs/metrics."""

from __future__ import annotations

import posixpath
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol

from excelrag.common.logging import get_logger, log_event
from excelrag.domain.models import DocStatus, DocumentRef, ExtractionResult
from excelrag.domain.ports import (
    BlobStore,
    Embedder,
    ImageDescriber,
    ManifestRepository,
    TableRepository,
    VectorRepository,
)
from excelrag.ingestion.extractors import Extractor
from excelrag.ingestion.layout import SheetAnalyzer
from excelrag.ingestion.xlsx_reader import XlsxReader

log = get_logger(__name__)


class SkipDocument(Exception):
    """Raised by a stage to stop the pipeline without failing (e.g. already ingested)."""


class PipelineListener(Protocol):
    """Observer notified about stage progress."""

    def on_stage(self, stage: str, doc: DocumentRef, seconds: float, result: ExtractionResult) -> None:
        """Called after a stage succeeds."""

    def on_error(self, stage: str, doc: DocumentRef, error: Exception) -> None:
        """Called when a stage fails."""


class LoggingListener:
    """Writes one structured log line per stage (feeds Cloud Logging metrics)."""

    def on_stage(self, stage: str, doc: DocumentRef, seconds: float, result: ExtractionResult) -> None:
        """Log stage success with counts."""
        log_event(log, "stage_done", stage=stage, doc_id=doc.doc_id, file=doc.file_name,
                  seconds=round(seconds, 3), tables=len(result.tables), chunks=len(result.chunks),
                  images=len(result.images))

    def on_error(self, stage: str, doc: DocumentRef, error: Exception) -> None:
        """Log stage failure."""
        log.error("stage_failed", extra={"fields": {"stage": stage, "doc_id": doc.doc_id, "error": str(error)}})


class Stage(ABC):
    """One step of the pipeline; subclasses implement process()."""

    name: str = "stage"

    @abstractmethod
    def process(self, result: ExtractionResult) -> None:
        """Do this stage's work, mutating the shared result."""


@dataclass
class PipelineOutcome:
    """What happened to one document."""

    doc: DocumentRef
    status: DocStatus
    metrics: dict[str, float]
    error: str = ""


class IngestionPipeline:
    """Runs stages in order, records manifest status, notifies observers."""

    def __init__(self, stages: list[Stage], manifest: ManifestRepository,
                 listeners: list[PipelineListener] | None = None) -> None:
        """Wire stages, manifest and observers."""
        self._stages = stages
        self._manifest = manifest
        self._listeners = listeners or [LoggingListener()]

    def run(self, doc: DocumentRef) -> PipelineOutcome:
        """Process one document end to end."""
        result = ExtractionResult(doc=doc)
        for stage in self._stages:
            start = time.perf_counter()
            try:
                stage.process(result)
            except SkipDocument as skip:
                return PipelineOutcome(doc, DocStatus.SKIPPED, result.metrics, str(skip))
            except Exception as exc:
                for listener in self._listeners:
                    listener.on_error(stage.name, doc, exc)
                self._manifest.set_status(doc, DocStatus.FAILED, f"{stage.name}: {exc}", result.metrics)
                raise
            elapsed = time.perf_counter() - start
            result.metrics[f"{stage.name}_seconds"] = round(elapsed, 3)
            for listener in self._listeners:
                listener.on_stage(stage.name, doc, elapsed, result)
        self._manifest.set_status(doc, DocStatus.READY, "", result.metrics)
        return PipelineOutcome(doc, DocStatus.READY, result.metrics)


# ---------------- concrete stages ----------------

class ValidateStage(Stage):
    """Rejects unsupported or oversized files before any work."""

    name = "validate"

    def process(self, result: ExtractionResult) -> None:
        """Check the extension (size is checked after download in ParseStage)."""
        ext = posixpath.splitext(result.doc.file_name.lower())[1]
        if ext not in (".xlsx", ".xlsm"):
            raise SkipDocument(f"unsupported file type {ext}")


class IdempotencyStage(Stage):
    """Skips documents already ingested (same tenant + same bytes) and marks new ones PROCESSING."""

    name = "idempotency"

    def __init__(self, manifest: ManifestRepository, force: bool = False) -> None:
        """Set the manifest and whether to force re-ingestion."""
        self._manifest = manifest
        self._force = force

    def process(self, result: ExtractionResult) -> None:
        """Short-circuit if READY, else mark PROCESSING."""
        if not self._force and self._manifest.get_status(result.doc) == DocStatus.READY:
            raise SkipDocument("already ingested")
        self._manifest.set_status(result.doc, DocStatus.PROCESSING)


class ParseStage(Stage):
    """Downloads the file and parses it with the stdlib reader."""

    name = "parse"

    def __init__(self, blobs: BlobStore, reader: XlsxReader, max_mb: int) -> None:
        """Set the blob store, reader and size limit."""
        self._blobs = blobs
        self._reader = reader
        self._max_bytes = max_mb * 1024 * 1024

    def process(self, result: ExtractionResult) -> None:
        """Read bytes and build the Workbook."""
        data = self._blobs.read(result.doc.source_uri)
        if len(data) > self._max_bytes:
            raise ValueError(f"file is {len(data)} bytes, limit is {self._max_bytes}")
        result.workbook = self._reader.read(data, result.doc.file_name)
        result.metrics["sheets"] = len(result.workbook.sheets)


class ExtractStage(Stage):
    """Analyses every sheet and runs every extractor strategy on it."""

    name = "extract"

    def __init__(self, analyzer: SheetAnalyzer, extractors: list[Extractor]) -> None:
        """Set the analyzer and extractors."""
        self._analyzer = analyzer
        self._extractors = extractors

    def process(self, result: ExtractionResult) -> None:
        """Run all extractors over all sheets."""
        assert result.workbook is not None
        for sheet in result.workbook.sheets:
            layout = self._analyzer.analyze(sheet)
            for extractor in self._extractors:
                extractor.extract(sheet, layout, result)
        result.workbook = None   # free memory before enrichment


class EnrichStage(Stage):
    """Uploads + captions images and embeds all text, concurrently and in batches."""

    name = "enrich"

    def __init__(self, blobs: BlobStore, asset_bucket: str, describer: ImageDescriber,
                 embedder: Embedder, batch_size: int, workers: int) -> None:
        """Set dependencies and concurrency."""
        self._blobs = blobs
        self._bucket = asset_bucket
        self._describer = describer
        self._embedder = embedder
        self._batch = batch_size
        self._workers = workers

    def process(self, result: ExtractionResult) -> None:
        """Enrich images, then embed chunks and image descriptions."""
        doc = result.doc
        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            def enrich_image(img):  # noqa: ANN001, ANN202 - local helper
                """Upload and caption one image."""
                ext = img.mime_type.split("/")[-1]
                img.gcs_uri = self._blobs.write(self._bucket, f"{doc.tenant_id}/{doc.doc_id}/{img.image_id}.{ext}",
                                                img.data, img.mime_type)
                img.caption, img.ocr_text = self._describer.describe(img.data, img.mime_type, img.row_context)
                img.data = b""
                return img

            list(pool.map(enrich_image, result.images))

            texts = [c.text for c in result.chunks] + [i.search_text() for i in result.images]
            batches = [texts[i:i + self._batch] for i in range(0, len(texts), self._batch)]
            vectors = [v for batch in pool.map(self._embedder.embed_documents, batches) for v in batch]
        for chunk, vec in zip(result.chunks, vectors):
            chunk.embedding = vec
        for img, vec in zip(result.images, vectors[len(result.chunks):]):
            img.embedding = vec


class LoadStage(Stage):
    """Writes tables, catalog, chunks and images (replace-by-document, so reruns are safe)."""

    name = "load"

    def __init__(self, tables: TableRepository, vectors: VectorRepository) -> None:
        """Set repositories."""
        self._tables = tables
        self._vectors = vectors

    def process(self, result: ExtractionResult) -> None:
        """Persist everything for this document."""
        self._tables.replace_document(result.doc, result.tables, result.catalog)
        self._vectors.replace_document(result.doc, result.chunks, result.images)
