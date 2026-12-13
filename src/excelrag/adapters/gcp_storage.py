"""Cloud Storage adapter for raw Excel files and extracted images."""

from __future__ import annotations

from google.cloud import storage

from excelrag.common.resilience import retry
from excelrag.domain.ports import BlobStore


def split_gs_uri(uri: str) -> tuple[str, str]:
    """Split gs://bucket/path into (bucket, path)."""
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri}")
    bucket, _, path = uri[5:].partition("/")
    return bucket, path


class GcsBlobStore(BlobStore):
    """BlobStore backed by Google Cloud Storage."""

    def __init__(self, project_id: str) -> None:
        """Create the storage client (one per process, thread-safe)."""
        self._client = storage.Client(project=project_id)

    @retry()
    def read(self, uri: str) -> bytes:
        """Download an object."""
        bucket, path = split_gs_uri(uri)
        return self._client.bucket(bucket).blob(path).download_as_bytes()

    @retry()
    def write(self, bucket: str, path: str, data: bytes, mime_type: str) -> str:
        """Upload an object and return its gs:// URI."""
        self._client.bucket(bucket).blob(path).upload_from_string(data, content_type=mime_type)
        return f"gs://{bucket}/{path}"

    def list_uris(self, prefix_uri: str) -> list[str]:
        """List objects under a gs:// prefix."""
        bucket, prefix = split_gs_uri(prefix_uri)
        return [f"gs://{bucket}/{b.name}" for b in self._client.list_blobs(bucket, prefix=prefix)
                if not b.name.endswith("/")]
