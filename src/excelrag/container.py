"""Composition root (Factory): builds and wires every component once per process, by backend."""

from __future__ import annotations

import json
import os
from functools import cached_property

from excelrag.common.cache import TieredCache, TTLCache
from excelrag.config import Settings, get_settings
from excelrag.domain.models import Answer
from excelrag.domain.ports import (
    LLM,
    BlobStore,
    Cache,
    Embedder,
    ImageDescriber,
    ManifestRepository,
    TableRepository,
    VectorRepository,
)
from excelrag.ingestion.chunker import TextChunker
from excelrag.ingestion.extractors import ImageExtractor, TableExtractor, TextExtractor
from excelrag.ingestion.layout import SheetAnalyzer
from excelrag.ingestion.pipeline import (
    EnrichStage,
    ExtractStage,
    IdempotencyStage,
    IngestionPipeline,
    LoadStage,
    ParseStage,
    ValidateStage,
)
from excelrag.ingestion.xlsx_reader import XlsxReader
from excelrag.qa.composer import Composer
from excelrag.qa.planner import CatalogRenderer, Planner
from excelrag.qa.service import QAService
from excelrag.qa.sql_guard import SqlGuard
from excelrag.qa.tools import ImageSearchTool, SqlTool, TextSearchTool
from excelrag.qa.verifier import CitationVerifier


class Container:
    """Lazily creates singletons; swap backends with EXCELRAG_BACKEND=gcp|scale|memory."""

    def __init__(self, settings: Settings | None = None) -> None:
        """Use given settings or load from the environment."""
        self.s = settings or get_settings()
        self.offline = os.environ.get("EXCELRAG_OFFLINE") == "1"   # fake models, no cloud calls at all

    # ----- infrastructure -----

    @cached_property
    def _bq(self):  # noqa: ANN202 - GCP type imported lazily
        """Shared BigQuery context."""
        from excelrag.adapters.gcp_bigquery import BigQueryContext
        return BigQueryContext(self.s.project_id, self.s.bq_location, self.s.dataset_prefix, self.s.max_bytes_billed)

    @cached_property
    def _genai(self):  # noqa: ANN202
        """Shared Vertex AI client."""
        from excelrag.adapters.gcp_vertex import make_client
        return make_client(self.s.project_id, self.s.location)

    @cached_property
    def _spanner(self):  # noqa: ANN202
        """Shared Spanner context (planet-scale backend)."""
        from excelrag.adapters.gcp_spanner import SpannerContext
        return SpannerContext(self.s.project_id, self.s.spanner_instance, self.s.spanner_database)

    @cached_property
    def blobs(self) -> BlobStore:
        """Object storage."""
        if self.s.backend == "memory":
            from excelrag.adapters.memory import InMemoryBlobStore
            return InMemoryBlobStore()
        from excelrag.adapters.gcp_storage import GcsBlobStore
        return GcsBlobStore(self.s.project_id)

    @cached_property
    def manifest(self) -> ManifestRepository:
        """Ingestion status log."""
        if self.s.backend == "memory":
            from excelrag.adapters.memory import InMemoryManifest
            return InMemoryManifest()
        if self.s.backend == "scale":
            from excelrag.adapters.gcp_spanner import SpannerManifest
            return SpannerManifest(self._spanner)
        from excelrag.adapters.gcp_bigquery import BigQueryManifest
        return BigQueryManifest(self._bq)

    @cached_property
    def tables(self) -> TableRepository:
        """Sheet tables + catalog."""
        if self.s.backend == "memory":
            from excelrag.adapters.memory import SQLiteTableRepository
            return SQLiteTableRepository()
        if self.s.backend == "scale":
            from excelrag.adapters.gcp_spanner import SpannerCatalogStore
            from excelrag.adapters.snapshot import SnapshotTableRepository
            return SnapshotTableRepository(self.blobs, self.s.snapshot_bucket, SpannerCatalogStore(self._spanner),
                                           self.s.tenant_db_cache_mb)
        from excelrag.adapters.gcp_bigquery import BigQueryTableRepository
        return BigQueryTableRepository(self._bq)

    @cached_property
    def vectors(self) -> VectorRepository:
        """Embedded chunks and images."""
        if self.s.backend == "memory":
            from excelrag.adapters.memory import InMemoryVectorRepository
            return InMemoryVectorRepository()
        if self.s.backend == "scale":
            from excelrag.adapters.gcp_spanner import SpannerVectorMetadata
            from excelrag.adapters.gcp_vector_search import VertexVectorSearchRepository
            return VertexVectorSearchRepository(self.s.project_id, self.s.vs_location, self.s.vs_index,
                                                self.s.vs_endpoint, self.s.vs_deployed_index_id,
                                                SpannerVectorMetadata(self._spanner))
        from excelrag.adapters.gcp_bigquery import BigQueryVectorRepository
        return BigQueryVectorRepository(self._bq)

    # ----- models -----

    @cached_property
    def llm(self) -> LLM:
        """Text + vision model for planning and answering."""
        from excelrag.adapters.gcp_vertex import GeminiLLM
        return GeminiLLM(self._genai, self.s.llm_model, self.s.llm_seed, self.s.llm_thinking_level)

    @cached_property
    def embedder(self) -> Embedder:
        """Embedding model."""
        if self.offline:
            from excelrag.adapters.memory import HashingEmbedder
            return HashingEmbedder()
        from excelrag.adapters.gcp_vertex import VertexEmbedder
        return VertexEmbedder(self._genai, self.s.embedding_model, self.s.embedding_dim,
                              self.s.embed_query_prefix, self.s.embed_doc_prefix)

    @cached_property
    def describer(self) -> ImageDescriber:
        """Image captioner."""
        if self.offline:
            from excelrag.adapters.memory import StaticImageDescriber
            return StaticImageDescriber()
        from excelrag.adapters.gcp_vertex import GeminiImageDescriber, GeminiLLM
        return GeminiImageDescriber(GeminiLLM(self._genai, self.s.vision_model, self.s.llm_seed,
                                              self.s.llm_thinking_level))

    # ----- application services -----

    def pipeline(self, force: bool = False) -> IngestionPipeline:
        """The ingestion pipeline with all stages wired."""
        s = self.s
        extractors = [TableExtractor(), TextExtractor(TextChunker(s.chunk_chars, s.chunk_overlap), s.text_cell_min_chars),
                      ImageExtractor()]
        stages = [
            ValidateStage(),
            IdempotencyStage(self.manifest, force=force),
            ParseStage(self.blobs, XlsxReader(), s.max_file_mb),
            ExtractStage(SheetAnalyzer(), extractors),
            EnrichStage(self.blobs, s.asset_bucket, self.describer, self.embedder, s.embed_batch_size, s.enrich_workers),
            LoadStage(self.tables, self.vectors),
        ]
        return IngestionPipeline(stages, self.manifest)

    @cached_property
    def qa(self) -> QAService:
        """The Q&A facade."""
        s = self.s
        planner = Planner(self.llm, self.tables, CatalogRenderer(self.tables))
        min_score = float(os.environ.get("MIN_RETRIEVAL_SCORE", "0.35" if not self.offline else "0.05"))
        tools = [
            SqlTool(self.tables, SqlGuard(s.max_sql_rows), planner, s.max_sql_rows),
            TextSearchTool(self.embedder, self.vectors, s.top_k, min_score),
            ImageSearchTool(self.embedder, self.vectors, max(2, s.top_k // 2), min_score),
        ]
        return QAService(self.tables, planner, tools, Composer(self.llm, self.blobs), CitationVerifier(),
                         self.answer_cache, TTLCache(60, 10_000))

    @cached_property
    def answer_cache(self) -> Cache:
        """Per-instance cache; on the planet-scale backend it is backed by a shared Spanner tier."""
        l1 = TTLCache(self.s.cache_ttl_seconds, self.s.cache_max_items)
        if self.s.backend != "scale":
            return l1
        from excelrag.adapters.gcp_spanner import SpannerCache
        return TieredCache(l1, SpannerCache(self._spanner, self.s.cache_ttl_seconds),
                           encode=lambda a: json.dumps(a.to_dict()), decode=lambda raw: Answer.from_dict(json.loads(raw)))
