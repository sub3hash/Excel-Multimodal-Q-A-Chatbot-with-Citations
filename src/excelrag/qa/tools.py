"""Retrieval tools (Strategy/Command): SQL, text search and image search, each returning cited Evidence."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from excelrag.common.logging import get_logger, log_event
from excelrag.domain.models import CatalogEntry, Citation, Evidence, EvidenceKind
from excelrag.domain.ports import Embedder, TableRepository, VectorRepository
from excelrag.qa.planner import Plan, Planner
from excelrag.qa.sql_guard import SqlGuard, UnsafeSQLError

log = get_logger(__name__)
_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def literal_values(value: object) -> list[str]:
    """All literal strings + numbers inside a value, for the verifier."""
    text = str(value)
    return [text] + [m.replace(",", "") for m in _NUM.findall(text)]


def compact_rows(rows: list[int]) -> str:
    """[2,3,4,9] -> '2-4, 9'."""
    rows = sorted(set(rows))
    out, start = [], None
    for i, r in enumerate(rows):
        if start is None:
            start = r
        if i == len(rows) - 1 or rows[i + 1] != r + 1:
            out.append(f"{start}-{r}" if r != start else f"{r}")
            start = None
    return ", ".join(out)


@dataclass
class ToolContext:
    """Everything a tool needs for one question."""

    tenant_id: str
    question: str
    plan: Plan
    catalog: list[CatalogEntry]


class RetrievalTool(ABC):
    """One way of finding evidence."""

    name: str = "tool"

    @abstractmethod
    def applies(self, ctx: ToolContext) -> bool:
        """Whether the plan asks for this tool."""

    @abstractmethod
    def run(self, ctx: ToolContext) -> list[Evidence]:
        """Return evidence with citations."""


class SqlTool(RetrievalTool):
    """Runs guarded SQL and cites exact rows (row lookups) or column ranges (aggregates)."""

    name = "sql"

    def __init__(self, tables: TableRepository, guard: SqlGuard, planner: Planner,
                 max_rows: int, per_row_evidence_limit: int = 25) -> None:
        """Set dependencies."""
        self._tables = tables
        self._guard = guard
        self._planner = planner
        self._max_rows = max_rows
        self._per_row_limit = per_row_evidence_limit

    def applies(self, ctx: ToolContext) -> bool:
        """Run when SQL was planned."""
        return "sql" in ctx.plan.use and bool(ctx.plan.sql_queries)

    def run(self, ctx: ToolContext) -> list[Evidence]:
        """Execute each planned query (one repair attempt on failure)."""
        allowed = {self._tables.qualified_name(ctx.tenant_id, e.table_name): e for e in ctx.catalog}
        evidence: list[Evidence] = []
        for qi, req in enumerate(ctx.plan.sql_queries, start=1):
            sql, rows = req.sql, None
            for attempt in range(2):
                try:
                    safe = self._guard.validate(sql, set(allowed), self._tables.namespace_marker())
                    rows = self._tables.run_select(ctx.tenant_id, safe, self._max_rows)
                    break
                except UnsafeSQLError as exc:
                    log_event(log, "sql_rejected", error=str(exc))
                    break
                except Exception as exc:  # noqa: BLE001 - SQL errors are fed back to the model once
                    log_event(log, "sql_failed", attempt=attempt, error=str(exc)[:500])
                    if attempt == 0:
                        sql = self._planner.repair_sql(ctx.tenant_id, sql, str(exc), ctx.catalog)
            if rows is None:
                continue
            used = [e for q, e in allowed.items() if q.strip('`"') in sql or q in sql]
            evidence.extend(self._to_evidence(qi, req.purpose, sql, rows, used))
        return evidence

    def _to_evidence(self, qi: int, purpose: str, sql: str, rows: list[dict], used: list[CatalogEntry]) -> list[Evidence]:
        """Turn result rows into cited evidence."""
        if not used:
            return []
        src = used[0]
        letters = src.column_letters(sql) or [c.letter for c in src.columns]
        span = f"{letters[0]}" if len(letters) == 1 else f"{letters[0]}:{letters[-1]}"
        has_rows = rows and all("_row" in r and r["_row"] is not None for r in rows)
        if has_rows and len(rows) <= self._per_row_limit:
            out = []
            for ri, r in enumerate(rows, start=1):
                row_no = int(r["_row"])
                ref = f"{letters[0]}{row_no}" if len(letters) == 1 else f"{letters[0]}{row_no}:{letters[-1]}{row_no}"
                data = {k: v for k, v in r.items() if k != "_row"}
                out.append(Evidence(
                    evidence_id=f"T{qi}.{ri}", kind=EvidenceKind.TABLE,
                    citation=Citation(src.file_name, src.sheet, ref, detail=sql),
                    content=f"Row {row_no} of '{src.sheet}' ({purpose}): {json.dumps(data, default=str)}",
                    values=[v for x in data.values() for v in literal_values(x)]))
            return out
        if has_rows:
            ref = f"columns {span}, rows {compact_rows([int(r['_row']) for r in rows])}"
        else:
            ref = f"columns {span}, rows {src.first_row}-{src.last_row}"
        others = "; ".join(f"{e.file_name} › {e.sheet}" for e in used[1:])
        return [Evidence(
            evidence_id=f"T{qi}", kind=EvidenceKind.TABLE,
            citation=Citation(src.file_name, src.sheet, ref, detail=sql + (f"  [also: {others}]" if others else "")),
            content=f"Result of SQL ({purpose}) on '{src.sheet}': {json.dumps(rows[:50], default=str)}",
            values=[v for r in rows for x in r.values() for v in literal_values(x)])]


class TextSearchTool(RetrievalTool):
    """Vector search over text chunks."""

    name = "text"

    def __init__(self, embedder: Embedder, vectors: VectorRepository, k: int, min_score: float) -> None:
        """Set dependencies and thresholds."""
        self._embedder = embedder
        self._vectors = vectors
        self._k = k
        self._min = min_score

    def applies(self, ctx: ToolContext) -> bool:
        """Run when text search was planned."""
        return "text" in ctx.plan.use

    def run(self, ctx: ToolContext) -> list[Evidence]:
        """Return top chunks above the score threshold."""
        hits = self._vectors.search_chunks(ctx.tenant_id, self._embedder.embed_query(ctx.plan.text_query), self._k)
        return [Evidence(evidence_id=f"X{i}", kind=EvidenceKind.TEXT,
                         citation=Citation(c.file_name, c.sheet, c.cell_range),
                         content=c.text, values=literal_values(c.text), score=s)
                for i, (c, s) in enumerate(hits, start=1) if s >= self._min]


class ImageSearchTool(RetrievalTool):
    """Vector search over image captions/OCR."""

    name = "image"

    def __init__(self, embedder: Embedder, vectors: VectorRepository, k: int, min_score: float) -> None:
        """Set dependencies and thresholds."""
        self._embedder = embedder
        self._vectors = vectors
        self._k = k
        self._min = min_score

    def applies(self, ctx: ToolContext) -> bool:
        """Run when image search was planned."""
        return "image" in ctx.plan.use

    def run(self, ctx: ToolContext) -> list[Evidence]:
        """Return top images above the score threshold."""
        hits = self._vectors.search_images(ctx.tenant_id, self._embedder.embed_query(ctx.plan.image_query), self._k)
        out = []
        for i, (img, s) in enumerate(hits, start=1):
            if s < self._min:
                continue
            text = img.search_text()
            out.append(Evidence(evidence_id=f"I{i}", kind=EvidenceKind.IMAGE,
                                citation=Citation(img.file_name, img.sheet, img.cell, asset_uri=img.gcs_uri),
                                content=f"Image at {img.sheet}!{img.cell}: {text}",
                                values=literal_values(text), score=s))
        return out
