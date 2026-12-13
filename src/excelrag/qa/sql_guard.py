"""Validates model-written SQL: one read-only SELECT, only this tenant's tables, always LIMITed."""

from __future__ import annotations

import re


class UnsafeSQLError(ValueError):
    """Raised when SQL breaks a safety rule."""


_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|CREATE|ALTER|TRUNCATE|GRANT|REVOKE|EXPORT|LOAD|CALL|EXECUTE|"
    r"DECLARE|SET|BEGIN|COMMIT|ROLLBACK|ATTACH|DETACH|PRAGMA|REPLACE\s+INTO|EXTERNAL_QUERY|VECTOR_SEARCH|"
    r"INFORMATION_SCHEMA|ML\.|AI\.|sqlite_master)\b",
    re.IGNORECASE,
)
_STRINGS = re.compile(r"'(?:[^'\\]|\\.|'')*'")
_TABLE_REFS = re.compile(r"\b(?:FROM|JOIN)\s+(`[^`]+`|\"[^\"]+\"|[A-Za-z_][\w.\-]*)", re.IGNORECASE)
_FROM_IN_FUNCS = re.compile(r"\b(?:EXTRACT|TRIM|SUBSTRING|SUBSTR)\s*\([^()]*\)", re.IGNORECASE)
_CTE_NAMES = re.compile(r"(?:\bWITH|,)\s*([A-Za-z_]\w*)\s+AS\s*\(", re.IGNORECASE)


class SqlGuard:
    """Checks and normalizes one SQL query against an allow-list of tables."""

    def __init__(self, max_rows: int) -> None:
        """Set the row cap appended as LIMIT."""
        self._max_rows = max_rows

    def validate(self, sql: str, allowed_tables: set[str], namespace_marker: str) -> str:
        """Return a safe, LIMITed query or raise UnsafeSQLError."""
        query = sql.strip().rstrip(";").strip()
        if not query:
            raise UnsafeSQLError("empty query")
        no_strings = _STRINGS.sub("''", query)
        if ";" in no_strings:
            raise UnsafeSQLError("multiple statements are not allowed")
        if "--" in no_strings or "/*" in no_strings or "#" in no_strings:
            raise UnsafeSQLError("comments are not allowed")
        if not re.match(r"^\s*(SELECT|WITH)\b", no_strings, re.IGNORECASE):
            raise UnsafeSQLError("only SELECT queries are allowed")
        if _FORBIDDEN.search(no_strings):
            raise UnsafeSQLError("query uses a forbidden keyword")

        allowed_plain = {t.strip('`"') for t in allowed_tables}
        ctes = {n.lower() for n in _CTE_NAMES.findall(no_strings)}
        scan = _FROM_IN_FUNCS.sub("f()", no_strings)   # EXTRACT(YEAR FROM x) is not a table reference
        for ref in _TABLE_REFS.findall(scan):
            name = ref.strip('`"')
            if name in allowed_plain or name.lower() in ctes or name.upper().startswith("UNNEST"):
                continue
            raise UnsafeSQLError(f"table not allowed: {name}")

        leftover = no_strings
        for t in sorted(allowed_tables | allowed_plain, key=len, reverse=True):
            leftover = leftover.replace(t, "")
        if namespace_marker and namespace_marker in leftover:
            raise UnsafeSQLError("reference to a table outside this tenant")

        if not re.search(r"\bLIMIT\s+\d+\s*$", no_strings, re.IGNORECASE):
            query = f"SELECT * FROM ({query}) AS q LIMIT {self._max_rows}"
        return query
