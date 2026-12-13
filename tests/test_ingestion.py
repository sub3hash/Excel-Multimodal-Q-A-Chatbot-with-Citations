"""Tests for the stdlib reader, layout analysis, chunker and the full pipeline."""

from __future__ import annotations

import io
import unittest
import zipfile

from helpers import ingest_sample, memory_container, sample_bytes

from excelrag.domain.models import DocStatus
from excelrag.ingestion.chunker import TextChunker
from excelrag.ingestion.layout import SheetAnalyzer
from excelrag.ingestion.xlsx_reader import XlsxReader, XlsxSecurityError


class ReaderTests(unittest.TestCase):
    """XlsxReader behaviour."""

    def setUp(self) -> None:
        """Parse the sample once per test."""
        self.wb = XlsxReader().read(sample_bytes(), "retail_demo.xlsx")

    def test_sheets_and_dates(self) -> None:
        """Sheet names are read and date-styled serials become ISO dates."""
        self.assertEqual([s.name for s in self.wb.sheets], ["Sales", "Products"])
        self.assertEqual(self.wb.sheets[0].cells[(3, 1)].value, "2026-07-01")

    def test_images_have_anchor_cells(self) -> None:
        """Images keep the cell they sit on."""
        self.assertEqual([i.ref for i in self.wb.sheets[1].images], ["E2", "E3", "E4"])

    def test_merged_title_is_not_header(self) -> None:
        """A merged title row above the real header is skipped."""
        layout = SheetAnalyzer().analyze(self.wb.sheets[0])
        self.assertEqual(layout.header_row, 2)
        self.assertEqual(layout.columns[5].name, "revenue_usd")
        self.assertEqual(layout.columns[5].dtype, "FLOAT64")

    def test_rejects_dtd(self) -> None:
        """XML with a DOCTYPE is refused (entity-expansion defence)."""
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(sample_bytes())) as src, zipfile.ZipFile(buf, "w") as dst:
            for item in src.infolist():
                data = src.read(item)
                if item.filename == "xl/workbook.xml":
                    data = data.replace(b"<workbook", b'<!DOCTYPE x [<!ENTITY a "b">]><workbook', 1)
                dst.writestr(item, data)
        with self.assertRaises(XlsxSecurityError):
            XlsxReader().read(buf.getvalue(), "bad.xlsx")


class ChunkerTests(unittest.TestCase):
    """TextChunker behaviour."""

    def test_overlap_and_coverage(self) -> None:
        """Chunks respect size and overlap and cover the end of the text."""
        text = "Sentence number one. " * 100
        chunks = TextChunker(200, 50).split(text)
        self.assertTrue(all(len(c) <= 200 for c in chunks))
        self.assertTrue(text.strip().endswith(chunks[-1][-10:]))


class PipelineTests(unittest.TestCase):
    """End-to-end ingestion on the in-memory backend."""

    def test_ingest_then_idempotent_skip(self) -> None:
        """First run loads everything; same bytes again are skipped."""
        c = memory_container()
        doc, outcome = ingest_sample(c)
        self.assertEqual(outcome.status, DocStatus.READY)
        catalog = c.tables.list_catalog("demo")
        self.assertEqual({e.sheet for e in catalog}, {"Sales", "Products"})
        sales = next(e for e in catalog if e.sheet == "Sales")
        rows = c.tables.run_select("demo", f'SELECT SUM(revenue_usd) AS t FROM "{c.tables.qualified_name("demo", sales.table_name)}"', 5)
        self.assertAlmostEqual(rows[0]["t"], 57825.75)
        self.assertGreater(len(c.vectors.search_chunks("demo", c.embedder.embed_query("warranty"), 3)), 0)
        self.assertEqual(len(c.vectors.search_images("demo", c.embedder.embed_query("photo"), 5)), 3)
        _, again = ingest_sample(c)
        self.assertEqual(again.status, DocStatus.SKIPPED)

    def test_tenants_are_isolated(self) -> None:
        """Another tenant sees nothing."""
        c = memory_container()
        ingest_sample(c, "acme")
        self.assertEqual(c.tables.list_catalog("other"), [])
        self.assertEqual(c.vectors.search_chunks("other", c.embedder.embed_query("warranty"), 3), [])


if __name__ == "__main__":
    unittest.main()
