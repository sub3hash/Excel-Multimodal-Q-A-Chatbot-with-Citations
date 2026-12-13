"""Shared test fixtures: sample workbook bytes and an offline in-memory container."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ["EXCELRAG_OFFLINE"] = "1"

from excelrag.config import get_settings  # noqa: E402
from excelrag.container import Container  # noqa: E402
from excelrag.ingestion.events import doc_from_object, upload_path  # noqa: E402
import make_sample_workbook  # noqa: E402


def sample_bytes() -> bytes:
    """Bytes of a freshly generated sample workbook."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "retail_demo.xlsx"
        make_sample_workbook.build(path)
        return path.read_bytes()


def memory_container() -> Container:
    """Container on the in-memory backend with offline models."""
    settings = dataclasses.replace(get_settings(), backend="memory")
    return Container(settings)


def ingest_sample(c: Container, tenant: str = "demo"):  # noqa: ANN201
    """Upload + ingest the sample workbook; returns (doc, outcome)."""
    data = sample_bytes()
    path = upload_path(tenant, "retail_demo.xlsx")
    c.blobs.write(c.s.raw_bucket, path, data, "application/octet-stream")
    doc = doc_from_object(c.s.raw_bucket, path, hashlib.md5(data).hexdigest(), scheme="mem")
    return doc, c.pipeline().run(doc)
