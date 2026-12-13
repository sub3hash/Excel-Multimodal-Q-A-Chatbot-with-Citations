"""Domain entities shared by the ingestion pipeline and the Q&A service."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

CellValue = str | float | int | bool | None


def col_letter(col: int) -> str:
    """Convert a 1-based column number to Excel letters (1 -> A, 28 -> AB)."""
    letters = ""
    while col > 0:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def col_number(letters: str) -> int:
    """Convert Excel column letters to a 1-based number (AB -> 28)."""
    num = 0
    for ch in letters.upper():
        num = num * 26 + (ord(ch) - 64)
    return num


def stable_id(*parts: Any) -> str:
    """Deterministic short id from parts, so re-ingesting yields the same ids."""
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ---------- parsed workbook (output of the reader) ----------

@dataclass
class Cell:
    """One non-empty cell with its 1-based position."""

    row: int
    col: int
    value: CellValue

    @property
    def ref(self) -> str:
        """A1-style reference of this cell."""
        return f"{col_letter(self.col)}{self.row}"


@dataclass
class SheetImage:
    """An image embedded in a sheet, with the cell it is anchored to."""

    name: str
    data: bytes
    mime_type: str
    anchor_row: int
    anchor_col: int

    @property
    def ref(self) -> str:
        """A1-style reference of the anchor cell."""
        return f"{col_letter(self.anchor_col)}{self.anchor_row}"


@dataclass
class Sheet:
    """A parsed worksheet: sparse cells, merged ranges and images."""

    name: str
    index: int
    cells: dict[tuple[int, int], Cell] = field(default_factory=dict)
    merged_ranges: list[str] = field(default_factory=list)
    images: list[SheetImage] = field(default_factory=list)

    def rows(self) -> dict[int, dict[int, Cell]]:
        """Group cells by row number, in order."""
        grouped: dict[int, dict[int, Cell]] = {}
        for (r, c), cell in sorted(self.cells.items()):
            grouped.setdefault(r, {})[c] = cell
        return grouped


@dataclass
class Workbook:
    """A parsed .xlsx file."""

    file_name: str
    sheets: list[Sheet]


# ---------- ingestion context and extracted artifacts ----------

class DocStatus(str, Enum):
    """Lifecycle of a document in the pipeline manifest."""

    PROCESSING = "PROCESSING"
    READY = "READY"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


@dataclass
class DocumentRef:
    """Identity of one uploaded file for one tenant."""

    tenant_id: str
    file_name: str
    source_uri: str
    content_hash: str

    @property
    def object_path(self) -> str:
        """Path of the file inside its bucket (scheme and bucket removed)."""
        return self.source_uri.split("/", 3)[-1]

    @property
    def doc_id(self) -> str:
        """Stable id per tenant + file path, so a re-uploaded (changed) file replaces its old version."""
        return stable_id(self.tenant_id, self.object_path)


@dataclass
class Column:
    """A typed column of an extracted sheet table."""

    name: str            # sanitized SQL column name
    header: str          # original header text
    letter: str          # Excel column letter
    dtype: str           # STRING | FLOAT64 | BOOL


@dataclass
class SheetTable:
    """A sheet converted into a typed, queryable table."""

    table_name: str
    sheet: str
    header_row: int
    columns: list[Column]
    rows: list[dict[str, Any]]   # each row also has _row (Excel row number)

    def last_row(self) -> int:
        """Last Excel row number with data."""
        return max((r["_row"] for r in self.rows), default=self.header_row)


@dataclass
class TextChunk:
    """A piece of text with its exact cell location, ready to embed."""

    chunk_id: str
    doc_id: str
    file_name: str
    sheet: str
    cell_range: str
    text: str
    embedding: list[float] | None = None


@dataclass
class ImageAsset:
    """An extracted image plus its caption, OCR text and anchor cell."""

    image_id: str
    doc_id: str
    file_name: str
    sheet: str
    cell: str
    mime_type: str
    data: bytes = b""
    gcs_uri: str = ""
    caption: str = ""
    ocr_text: str = ""
    row_context: str = ""
    embedding: list[float] | None = None

    def search_text(self) -> str:
        """Text used to embed and search this image."""
        return f"{self.caption}\nText in image: {self.ocr_text}\nRow context: {self.row_context}".strip()


@dataclass
class CatalogEntry:
    """Describes one sheet table so the planner can write SQL against it."""

    tenant_id: str
    doc_id: str
    file_name: str
    sheet: str
    table_name: str
    columns: list[Column]
    row_count: int
    header_row: int
    sample_rows: list[dict[str, Any]]
    first_row: int = 0
    last_row: int = 0
    doc_version: str = ""         # content hash of the file version these tables came from

    def column_letters(self, sql: str) -> list[str]:
        """Excel letters of the columns a SQL query mentions."""
        return [c.letter for c in self.columns if re.search(rf"\b{re.escape(c.name)}\b", sql)]


@dataclass
class ExtractionResult:
    """Everything one document produces, passed between pipeline stages."""

    doc: DocumentRef
    workbook: Workbook | None = None
    tables: list[SheetTable] = field(default_factory=list)
    chunks: list[TextChunk] = field(default_factory=list)
    images: list[ImageAsset] = field(default_factory=list)
    catalog: list[CatalogEntry] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


# ---------- Q&A ----------

class EvidenceKind(str, Enum):
    """Where a piece of evidence came from."""

    TABLE = "table"
    TEXT = "text"
    IMAGE = "image"


@dataclass
class Citation:
    """Points to the exact source: file, sheet and cell(s)."""

    file_name: str
    sheet: str
    ref: str                      # e.g. "D14", "A2:F2", "column D rows 2-501"
    detail: str = ""              # e.g. the SQL that produced a number
    asset_uri: str = ""           # image location, if any

    def label(self) -> str:
        """Human-readable citation string."""
        return f"{self.file_name} › {self.sheet} › {self.ref}"


@dataclass
class Evidence:
    """One retrieved fact the answer may cite."""

    evidence_id: str
    kind: EvidenceKind
    citation: Citation
    content: str                  # what the model sees
    values: list[str] = field(default_factory=list)   # literal values for the verifier
    score: float = 0.0


@dataclass
class Claim:
    """One sentence of the answer and the evidence that supports it."""

    text: str
    evidence_ids: list[str]


class AnswerStatus(str, Enum):
    """Outcome of answering a question."""

    ANSWERED = "answered"
    NOT_FOUND = "not_found"
    UNVERIFIED = "unverified"


@dataclass
class Answer:
    """Final, verified answer returned to the user."""

    question: str
    status: AnswerStatus
    answer: str
    claims: list[Claim]
    citations: dict[str, Citation]
    verification_notes: list[str] = field(default_factory=list)
    latency_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable view for the API."""
        return {
            "question": self.question,
            "status": self.status.value,
            "answer": self.answer,
            "claims": [{"text": c.text, "evidence_ids": c.evidence_ids} for c in self.claims],
            "citations": {
                k: {"label": v.label(), "file": v.file_name, "sheet": v.sheet,
                    "ref": v.ref, "detail": v.detail, "asset_uri": v.asset_uri}
                for k, v in self.citations.items()
            },
            "verification_notes": self.verification_notes,
            "latency_ms": self.latency_ms,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Answer:
        """Rebuild an Answer from to_dict() output (used by the shared cache)."""
        return cls(
            question=d["question"], status=AnswerStatus(d["status"]), answer=d["answer"],
            claims=[Claim(c["text"], list(c["evidence_ids"])) for c in d["claims"]],
            citations={k: Citation(v["file"], v["sheet"], v["ref"], v.get("detail", ""), v.get("asset_uri", ""))
                       for k, v in d["citations"].items()},
            verification_notes=list(d.get("verification_notes", [])), latency_ms=int(d.get("latency_ms", 0)),
        )
