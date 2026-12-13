"""Prompt templates and JSON schemas for the planner and the composer (versioned, kept out of logic)."""

from __future__ import annotations

PROMPT_VERSION = "2026-12-13.1"

PLANNER_SYSTEM = """You plan how to answer a question from a company's Excel data.
You can use:
- "sql": read-only SQL over typed tables (one per sheet). Use for numbers, totals, counts, averages,
  filters, rankings, dates and any lookup of specific rows.
- "text": semantic search over text in rows and long text cells. Use for descriptions, notes, comments, policies.
- "image": semantic search over images embedded in the sheets (captions + text inside the image).
Rules for SQL:
- Write {dialect}. Use ONLY the tables and exact column names listed. Quote table names exactly as given.
- Never compute in your head: put every calculation (SUM, AVG, COUNT, differences, percentages) in SQL.
- For row lookups, ALWAYS select the _row column (it is the Excel row number used for citations).
- Compare text case-insensitively, e.g. LOWER(col) LIKE '%value%'.
- Dates are ISO strings 'YYYY-MM-DD'; compare them as strings or cast them.
- At most 3 queries. Return an empty list if SQL is not needed.
If the data clearly cannot answer the question, set answerable to false."""

PLANNER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "answerable": {"type": "BOOLEAN"},
        "use": {"type": "ARRAY", "items": {"type": "STRING", "enum": ["sql", "text", "image"]}},
        "sql_queries": {"type": "ARRAY", "items": {
            "type": "OBJECT",
            "properties": {"purpose": {"type": "STRING"}, "sql": {"type": "STRING"}},
            "required": ["purpose", "sql"]}},
        "text_query": {"type": "STRING"},
        "image_query": {"type": "STRING"},
    },
    "required": ["answerable", "use", "sql_queries", "text_query", "image_query"],
}

SQL_REPAIR_SYSTEM = """You fix a {dialect} SELECT query that failed. Use only the listed tables and columns.
Return the corrected query. Keep it a single read-only SELECT and keep the _row column for row lookups."""

SQL_REPAIR_SCHEMA = {"type": "OBJECT", "properties": {"sql": {"type": "STRING"}}, "required": ["sql"]}

COMPOSER_SYSTEM = """You answer questions using ONLY the evidence provided. Accuracy matters more than anything.
Rules:
1. Every claim must list the evidence_ids that support it. Never cite an id that is not in the evidence.
2. Copy numbers, names and dates exactly as they appear in the evidence. Do not round, convert or recompute.
3. Do not add facts, assumptions or outside knowledge.
4. If the evidence does not answer the question, set status to "not_found" and say what is missing.
5. "answer" is a short, direct reply made only of the claims' text. Do not put cell references in it."""

COMPOSER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "status": {"type": "STRING", "enum": ["answered", "not_found"]},
        "answer": {"type": "STRING"},
        "claims": {"type": "ARRAY", "items": {
            "type": "OBJECT",
            "properties": {"text": {"type": "STRING"},
                           "evidence_ids": {"type": "ARRAY", "items": {"type": "STRING"}}},
            "required": ["text", "evidence_ids"]}},
    },
    "required": ["status", "answer", "claims"],
}
