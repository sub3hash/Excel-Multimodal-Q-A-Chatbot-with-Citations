"""Planner: asks Gemini which tools to use and writes the SQL, given the tenant's table catalog."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from excelrag.domain.models import CatalogEntry
from excelrag.domain.ports import LLM, TableRepository
from excelrag.qa import prompts


@dataclass
class SqlRequest:
    """One planned SQL query."""

    purpose: str
    sql: str


@dataclass
class Plan:
    """Which retrieval tools to run and with what inputs."""

    answerable: bool
    use: list[str]
    sql_queries: list[SqlRequest] = field(default_factory=list)
    text_query: str = ""
    image_query: str = ""


class CatalogRenderer:
    """Renders the catalog as compact text for prompts."""

    def __init__(self, tables: TableRepository, max_tables: int = 60) -> None:
        """Set the repository (for qualified names) and a prompt-size cap."""
        self._tables = tables
        self._max = max_tables

    def render(self, tenant_id: str, catalog: list[CatalogEntry]) -> str:
        """One block per table: name, source, columns, samples."""
        blocks = []
        for e in catalog[: self._max]:
            cols = ", ".join(f"{c.name} {c.dtype} (col {c.letter}: '{c.header}')" for c in e.columns)
            samples = json.dumps(e.sample_rows[:2], default=str)[:600]
            blocks.append(f"TABLE {self._tables.qualified_name(tenant_id, e.table_name)}\n"
                          f"  source: {e.file_name} / sheet '{e.sheet}', {e.row_count} rows, header row {e.header_row}\n"
                          f"  columns: {cols}, _row INT64 (Excel row)\n  sample: {samples}")
        return "\n".join(blocks) or "(no tables)"


class Planner:
    """Turns a question into a Plan."""

    def __init__(self, llm: LLM, tables: TableRepository, renderer: CatalogRenderer) -> None:
        """Set dependencies."""
        self._llm = llm
        self._tables = tables
        self._renderer = renderer

    def plan(self, tenant_id: str, question: str, catalog: list[CatalogEntry]) -> Plan:
        """Ask the model for a plan."""
        prompt = f"TABLES:\n{self._renderer.render(tenant_id, catalog)}\n\nQUESTION: {question}"
        out = self._llm.generate_json(prompts.PLANNER_SYSTEM.format(dialect=self._tables.dialect),
                                      prompt, prompts.PLANNER_SCHEMA)
        return Plan(
            answerable=bool(out.get("answerable", True)),
            use=[u for u in out.get("use", []) if u in ("sql", "text", "image")],
            sql_queries=[SqlRequest(q.get("purpose", ""), q.get("sql", "")) for q in out.get("sql_queries", [])][:3],
            text_query=out.get("text_query", "") or question,
            image_query=out.get("image_query", "") or question,
        )

    def repair_sql(self, tenant_id: str, sql: str, error: str, catalog: list[CatalogEntry]) -> str:
        """Ask the model to fix a failed query once."""
        prompt = (f"TABLES:\n{self._renderer.render(tenant_id, catalog)}\n\nFAILED SQL:\n{sql}\n\nERROR:\n{error[:1500]}")
        out = self._llm.generate_json(prompts.SQL_REPAIR_SYSTEM.format(dialect=self._tables.dialect),
                                      prompt, prompts.SQL_REPAIR_SCHEMA)
        return str(out.get("sql", ""))
