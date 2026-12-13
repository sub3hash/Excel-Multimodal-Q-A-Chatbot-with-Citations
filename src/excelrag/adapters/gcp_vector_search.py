"""Vertex AI Vector Search adapter: ANN search with tenant restricts; content is fetched from Spanner by id."""

from __future__ import annotations

from google.cloud import aiplatform
from google.cloud.aiplatform.matching_engine.matching_engine_index_endpoint import Namespace
from google.cloud.aiplatform_v1.types import IndexDatapoint

from excelrag.adapters.gcp_spanner import SpannerVectorMetadata
from excelrag.common.resilience import retry
from excelrag.domain.models import DocumentRef, ImageAsset, TextChunk
from excelrag.domain.ports import VectorRepository


def datapoint_id(kind: str, doc_id: str, item_id: str) -> str:
    """Vector Search id that encodes how to find the row in Spanner: '<c|i>|<doc>|<id>'."""
    return f"{kind}|{doc_id}|{item_id}"


def parse_datapoint_id(dp_id: str) -> tuple[str, str, str]:
    """Inverse of datapoint_id."""
    kind, doc_id, item_id = dp_id.split("|", 2)
    return kind, doc_id, item_id


class VertexVectorSearchRepository(VectorRepository):
    """One streaming-update index (DOT_PRODUCT on normalized vectors = cosine) shared by all tenants.

    Tenant isolation: every datapoint carries a 'tenant_id' restrict and every query filters on it.
    """

    def __init__(self, project_id: str, location: str, index_name: str, endpoint_name: str,
                 deployed_index_id: str, metadata: SpannerVectorMetadata, upsert_batch: int = 500) -> None:
        """Connect to the index and endpoint."""
        aiplatform.init(project=project_id, location=location)
        self._index = aiplatform.MatchingEngineIndex(index_name=index_name)
        self._endpoint = aiplatform.MatchingEngineIndexEndpoint(index_endpoint_name=endpoint_name)
        self._deployed = deployed_index_id
        self._meta = metadata
        self._batch = upsert_batch

    @staticmethod
    def _point(dp_id: str, vector: list[float], tenant_id: str, kind: str) -> IndexDatapoint:
        """Build one datapoint with tenant/kind restricts."""
        return IndexDatapoint(datapoint_id=dp_id, feature_vector=vector, restricts=[
            IndexDatapoint.Restriction(namespace="tenant_id", allow_list=[tenant_id]),
            IndexDatapoint.Restriction(namespace="kind", allow_list=[kind])])

    @retry()
    def _upsert(self, points: list[IndexDatapoint]) -> None:
        """Upsert one batch."""
        self._index.upsert_datapoints(datapoints=points)

    @retry()
    def _remove(self, ids: list[str]) -> None:
        """Remove one batch."""
        self._index.remove_datapoints(datapoint_ids=ids)

    def replace_document(self, doc: DocumentRef, chunks: list[TextChunk], images: list[ImageAsset]) -> None:
        """Write metadata first, then vectors, then delete stale ones (never a window with dangling ids)."""
        old_chunks, old_images = self._meta.existing_ids(doc)
        self._meta.write(doc, chunks, images)
        points = [self._point(datapoint_id("c", c.doc_id, c.chunk_id), c.embedding or [], doc.tenant_id, "chunk")
                  for c in chunks if c.embedding]
        points += [self._point(datapoint_id("i", i.doc_id, i.image_id), i.embedding or [], doc.tenant_id, "image")
                   for i in images if i.embedding]
        for k in range(0, len(points), self._batch):
            self._upsert(points[k:k + self._batch])
        stale_c = old_chunks - {c.chunk_id for c in chunks}
        stale_i = old_images - {i.image_id for i in images}
        stale = [datapoint_id("c", doc.doc_id, x) for x in stale_c] + [datapoint_id("i", doc.doc_id, x) for x in stale_i]
        for k in range(0, len(stale), self._batch):
            self._remove(stale[k:k + self._batch])
        self._meta.delete(doc, stale_c, stale_i)

    @retry()
    def _neighbors(self, tenant_id: str, vector: list[float], k: int, kind: str) -> list[tuple[str, float]]:
        """ANN query filtered to one tenant and kind; returns (datapoint id, similarity)."""
        result = self._endpoint.find_neighbors(
            deployed_index_id=self._deployed, queries=[vector], num_neighbors=k,
            filter=[Namespace("tenant_id", [tenant_id]), Namespace("kind", [kind])])
        return [(n.id, float(n.distance)) for n in (result[0] if result else [])]

    def search_chunks(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[TextChunk, float]]:
        """Top-k chunks with their text from Spanner."""
        hits = [(parse_datapoint_id(i), s) for i, s in self._neighbors(tenant_id, vector, k, "chunk")]
        rows = self._meta.get_chunks(tenant_id, [(d, c) for (_, d, c), _ in hits])
        return [(rows[(d, c)], s) for (_, d, c), s in hits if (d, c) in rows]

    def search_images(self, tenant_id: str, vector: list[float], k: int) -> list[tuple[ImageAsset, float]]:
        """Top-k images with metadata from Spanner."""
        hits = [(parse_datapoint_id(i), s) for i, s in self._neighbors(tenant_id, vector, k, "image")]
        rows = self._meta.get_images(tenant_id, [(d, i) for (_, d, i), _ in hits])
        return [(rows[(d, i)], s) for (_, d, i), s in hits if (d, i) in rows]
