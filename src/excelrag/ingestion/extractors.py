"""Strategy pattern: one extractor per modality (tables, text, images), all sharing one interface."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

from excelrag.domain.models import (
    CatalogEntry,
    ExtractionResult,
    ImageAsset,
    Sheet,
    SheetTable,
    TextChunk,
    col_letter,
    stable_id,
)
from excelrag.ingestion.chunker import TextChunker
from excelrag.ingestion.layout import SheetLayout, coerce


def table_name_for(doc_id: str, sheet: str) -> str:
    """Deterministic SQL table name for one sheet of one document."""
    slug = re.sub(r"[^a-z0-9]+", "_", sheet.lower()).strip("_")[:40] or "sheet"
    return f"s_{doc_id[:12]}_{slug}"


def row_text(layout: SheetLayout, row: int) -> str:
    """Render one row as 'Header: value; ...' text."""
    cells = layout.data_rows.get(row, {})
    parts = [f"{layout.columns[c].header}: {cells[c].value}" for c in sorted(cells) if c in layout.columns]
    return "; ".join(parts)


class Extractor(ABC):
    """Extracts one modality from a sheet into the shared ExtractionResult."""

    @abstractmethod
    def extract(self, sheet: Sheet, layout: SheetLayout, result: ExtractionResult) -> None:
        """Add extracted artifacts to the result."""


class TableExtractor(Extractor):
    """Converts a sheet into a typed SQL table and a catalog entry."""

    def __init__(self, sample_rows: int = 3) -> None:
        """Set how many sample rows go into the catalog."""
        self._samples = sample_rows

    def extract(self, sheet: Sheet, layout: SheetLayout, result: ExtractionResult) -> None:
        """Build the SheetTable + CatalogEntry."""
        if not layout.columns or not layout.data_rows:
            return
        cols = [layout.columns[c] for c in sorted(layout.columns)]
        rows = []
        for r, cells in sorted(layout.data_rows.items()):
            row = {layout.columns[c].name: coerce(cells[c].value, layout.columns[c].dtype)
                   for c in cells if c in layout.columns}
            row["_row"] = r
            rows.append(row)
        name = table_name_for(result.doc.doc_id, sheet.name)
        result.tables.append(SheetTable(table_name=name, sheet=sheet.name, header_row=layout.header_row,
                                        columns=cols, rows=rows))
        result.catalog.append(CatalogEntry(
            tenant_id=result.doc.tenant_id, doc_id=result.doc.doc_id, file_name=result.doc.file_name,
            sheet=sheet.name, table_name=name, columns=cols, row_count=len(rows),
            header_row=layout.header_row, sample_rows=rows[: self._samples],
            first_row=rows[0]["_row"], last_row=rows[-1]["_row"], doc_version=result.doc.content_hash,
        ))


class TextExtractor(Extractor):
    """Makes searchable chunks from text rows and from long free-text cells."""

    def __init__(self, chunker: TextChunker, long_cell_chars: int) -> None:
        """Set the chunker and the 'long text cell' threshold."""
        self._chunker = chunker
        self._long = long_cell_chars

    def extract(self, sheet: Sheet, layout: SheetLayout, result: ExtractionResult) -> None:
        """Add one chunk per text-bearing row, plus chunks of long cells."""
        doc = result.doc
        for r, cells in sorted(layout.data_rows.items()):
            has_text = any(isinstance(c.value, str) and len(c.value) > 2 for c in cells.values())
            if not has_text:
                continue
            first, last = min(cells), max(cells)
            text = f"[{sheet.name} row {r}] {row_text(layout, r)}"
            for i, piece in enumerate(self._chunker.split(text)):
                result.chunks.append(TextChunk(
                    chunk_id=stable_id(doc.doc_id, sheet.name, "row", r, i), doc_id=doc.doc_id,
                    file_name=doc.file_name, sheet=sheet.name,
                    cell_range=f"{col_letter(first)}{r}:{col_letter(last)}{r}", text=piece))
            for c, cell in cells.items():
                if isinstance(cell.value, str) and len(cell.value) >= self._long:
                    header = layout.columns[c].header if c in layout.columns else ""
                    for i, piece in enumerate(self._chunker.split(cell.value)):
                        result.chunks.append(TextChunk(
                            chunk_id=stable_id(doc.doc_id, sheet.name, cell.ref, i), doc_id=doc.doc_id,
                            file_name=doc.file_name, sheet=sheet.name, cell_range=cell.ref,
                            text=f"[{sheet.name} {cell.ref} {header}] {piece}"))


class ImageExtractor(Extractor):
    """Collects embedded images with the text of the row they sit on."""

    def extract(self, sheet: Sheet, layout: SheetLayout, result: ExtractionResult) -> None:
        """Add one ImageAsset per embedded image."""
        doc = result.doc
        for i, img in enumerate(sheet.images):
            result.images.append(ImageAsset(
                image_id=stable_id(doc.doc_id, sheet.name, img.ref, i), doc_id=doc.doc_id,
                file_name=doc.file_name, sheet=sheet.name, cell=img.ref, mime_type=img.mime_type,
                data=img.data, row_context=row_text(layout, img.anchor_row)))
