"""Tests for the planet-scale pieces: SQLite snapshots, tiered cache, file versioning, answer serialization."""

from __future__ import annotations

import hashlib
import io
import unittest
import zipfile

from helpers import memory_container, sample_bytes

from excelrag.adapters.memory import InMemoryCatalogStore, ScriptedLLM
from excelrag.adapters.snapshot import QueryTimeout, SnapshotTableRepository
from excelrag.common.cache import TieredCache, TTLCache
from excelrag.domain.models import Answer, AnswerStatus, DocStatus
from excelrag.domain.ports import Cache
from excelrag.ingestion.events import doc_from_object, upload_path


def edited_sample(old: bytes = b"24000", new: bytes = b"25000") -> bytes:
    """Sample workbook with one revenue value changed."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(sample_bytes())) as src, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(old, new)
            dst.writestr(item, data)
    return buf.getvalue()


def scale_container():  # noqa: ANN201
    """In-memory container whose table repository is the snapshot repository."""
    c = memory_container()
    c.__dict__["tables"] = SnapshotTableRepository(c.blobs, "snapshots", InMemoryCatalogStore(), pointer_ttl_s=0)
    return c


def ingest(c, data: bytes, tenant: str = "demo"):  # noqa: ANN001, ANN201
    """Upload + ingest bytes as retail_demo.xlsx."""
    path = upload_path(tenant, "retail_demo.xlsx")
    c.blobs.write(c.s.raw_bucket, path, data, "application/octet-stream")
    return c.pipeline().run(doc_from_object(c.s.raw_bucket, path, hashlib.md5(data).hexdigest(), scheme="mem"))


def total_revenue(c, tenant: str = "demo") -> float:  # noqa: ANN001
    """SUM of the Sales revenue column through the repository."""
    sales = next(e for e in c.tables.list_catalog(tenant) if e.sheet == "Sales")
    rows = c.tables.run_select(tenant, f"SELECT SUM(revenue_usd) AS t FROM {c.tables.qualified_name(tenant, sales.table_name)}", 5)
    return rows[0]["t"]


class SnapshotRepositoryTests(unittest.TestCase):
    """SnapshotTableRepository behaviour."""

    def test_query_runs_on_merged_snapshot(self) -> None:
        """Ingested tables are queryable from the in-process tenant DB."""
        c = scale_container()
        self.assertEqual(ingest(c, sample_bytes()).status, DocStatus.READY)
        self.assertAlmostEqual(total_revenue(c), 57825.75)

    def test_changed_file_replaces_old_version(self) -> None:
        """Same file name, new bytes: one document, new numbers, and the instance reloads the new snapshot."""
        c = scale_container()
        ingest(c, sample_bytes())
        self.assertAlmostEqual(total_revenue(c), 57825.75)
        self.assertEqual(ingest(c, edited_sample()).status, DocStatus.READY)
        self.assertEqual(len({e.doc_id for e in c.tables.list_catalog("demo")}), 1)
        self.assertAlmostEqual(total_revenue(c), 58825.75)

    def test_other_tenant_sees_nothing(self) -> None:
        """A tenant without snapshots gets no rows."""
        c = scale_container()
        ingest(c, sample_bytes(), "acme")
        self.assertEqual(c.tables.run_select("other", "SELECT 1 AS x", 5), [])

    def test_runaway_query_is_stopped(self) -> None:
        """An endless query hits the time budget."""
        c = scale_container()
        ingest(c, sample_bytes())
        c.tables._timeout = 0.2  # noqa: SLF001 - test hook
        with self.assertRaises(QueryTimeout):
            c.tables.run_select("demo", "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) "
                                        "SELECT MAX(n) FROM r", 5)

    def test_full_qa_on_snapshot_backend(self) -> None:
        """Planner SQL in SQLite dialect runs on the snapshot and the answer cites the exact row."""
        c = scale_container()
        ingest(c, sample_bytes())
        sales = next(e for e in c.tables.list_catalog("demo") if e.sheet == "Sales")
        table = c.tables.qualified_name("demo", sales.table_name)
        c.__dict__["llm"] = ScriptedLLM([
            {"answerable": True, "use": ["sql"], "text_query": "", "image_query": "",
             "sql_queries": [{"purpose": "top", "sql": f"SELECT product, revenue_usd, _row FROM {table} "
                                                      "WHERE region='West' ORDER BY revenue_usd DESC LIMIT 1"}]},
            {"status": "answered", "answer": "",
             "claims": [{"text": "Trail Runner X brought in 24000.", "evidence_ids": ["T1.1"]}]}])
        ans = c.qa.ask("demo", "Top West order?")
        self.assertEqual(ans.status, AnswerStatus.ANSWERED)
        self.assertEqual(ans.citations["T1.1"].label(), "retail_demo.xlsx › Sales › B6:E6")


class _BrokenCache(Cache):
    """L2 that always fails."""

    def get(self, key: str) -> None:
        """Fail."""
        raise ConnectionError("down")

    def set(self, key: str, value: object) -> None:
        """Fail."""
        raise ConnectionError("down")


class TieredCacheTests(unittest.TestCase):
    """TieredCache behaviour."""

    def test_l2_hit_is_decoded_and_promoted(self) -> None:
        """A value set through one instance is readable through another sharing L2."""
        shared = TTLCache(60, 10)
        a = TieredCache(TTLCache(60, 10), shared, encode=str, decode=int)
        b = TieredCache(TTLCache(60, 10), shared, encode=str, decode=int)
        a.set("k", 7)
        self.assertEqual(b.get("k"), 7)

    def test_l2_outage_does_not_break_requests(self) -> None:
        """Errors in the shared tier are swallowed."""
        cache = TieredCache(TTLCache(60, 10), _BrokenCache(), encode=str, decode=int)
        cache.set("k", 1)
        self.assertEqual(cache.get("k"), 1)
        self.assertIsNone(cache.get("missing"))


class AnswerCodecTests(unittest.TestCase):
    """Answer serialization used by the shared cache."""

    def test_round_trip(self) -> None:
        """to_dict -> from_dict keeps every field."""
        c = scale_container()
        ingest(c, sample_bytes())
        c.__dict__["llm"] = ScriptedLLM([{"answerable": False, "use": [], "sql_queries": [], "text_query": "",
                                          "image_query": ""}])
        ans = c.qa.ask("demo", "Unknown?")
        self.assertEqual(Answer.from_dict(ans.to_dict()).to_dict(), ans.to_dict())


if __name__ == "__main__":
    unittest.main()
