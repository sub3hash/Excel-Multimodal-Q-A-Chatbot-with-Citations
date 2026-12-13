"""Sheet layout analysis: fill merged cells, find the header row, name and type columns."""

from __future__ import annotations

import re
from dataclasses import dataclass

from excelrag.domain.models import Cell, Column, Sheet, col_letter, col_number

_RANGE = re.compile(r"([A-Z]+)(\d+):([A-Z]+)(\d+)")


@dataclass
class SheetLayout:
    """Result of analysing one sheet."""

    header_row: int                 # 0 when the sheet has no header row
    columns: dict[int, Column]      # Excel column number -> Column
    data_rows: dict[int, dict[int, Cell]]


class SheetAnalyzer:
    """Turns a raw sheet into a header + typed columns + data rows."""

    def __init__(self, scan_rows: int = 30) -> None:
        """Set how many top rows to scan for a header."""
        self._scan_rows = scan_rows

    def analyze(self, sheet: Sheet) -> SheetLayout:
        """Analyse one sheet."""
        self._fill_merged(sheet)
        rows = sheet.rows()
        header_row = self._find_header(rows)
        header = rows.get(header_row, {}) if header_row else {}
        data_rows = {r: cells for r, cells in rows.items() if r > header_row}
        all_cols = sorted({c for cells in data_rows.values() for c in cells} | set(header))
        columns: dict[int, Column] = {}
        used: set[str] = set()
        for col in all_cols:
            title = str(header[col].value) if col in header else ""
            name = self._unique(self._sanitize(title) or f"col_{col_letter(col).lower()}", used)
            values = [cells[col].value for cells in data_rows.values() if col in cells]
            columns[col] = Column(name=name, header=title or col_letter(col),
                                  letter=col_letter(col), dtype=self._infer_type(values))
        return SheetLayout(header_row=header_row, columns=columns, data_rows=data_rows)

    def _fill_merged(self, sheet: Sheet) -> None:
        """Copy each merged range's top-left value into every covered cell."""
        for ref in sheet.merged_ranges:
            m = _RANGE.fullmatch(ref)
            if not m:
                continue
            c1, r1, c2, r2 = col_number(m.group(1)), int(m.group(2)), col_number(m.group(3)), int(m.group(4))
            top_left = sheet.cells.get((r1, c1))
            if top_left is None or (r2 - r1 + 1) * (c2 - c1 + 1) > 10_000:
                continue
            for r in range(r1, r2 + 1):
                for c in range(c1, c2 + 1):
                    sheet.cells.setdefault((r, c), Cell(row=r, col=c, value=top_left.value))

    def _find_header(self, rows: dict[int, dict[int, Cell]]) -> int:
        """First row (in the top N) that is mostly text and is followed by data."""
        ordered = sorted(rows)[: self._scan_rows]
        widest = max((len(rows[r]) for r in ordered), default=0)
        for r in ordered:
            cells = list(rows[r].values())
            texts = sum(isinstance(c.value, str) and not _is_numeric_text(c.value) for c in cells)
            distinct = len({str(c.value).strip().lower() for c in cells}) / max(len(cells), 1)
            if len(cells) >= max(2, widest // 2) and texts / len(cells) >= 0.6 and distinct >= 0.8:
                if any(nr > r for nr in rows):
                    return r
        return 0

    @staticmethod
    def _infer_type(values: list[object]) -> str:
        """FLOAT64 if all numeric, BOOL if all boolean, else STRING."""
        present = [v for v in values if v is not None and v != ""]
        if present and all(isinstance(v, bool) for v in present):
            return "BOOL"
        if present and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present):
            return "FLOAT64"
        return "STRING"

    @staticmethod
    def _sanitize(title: str) -> str:
        """Header text -> safe lower_snake SQL identifier."""
        name = re.sub(r"[^a-z0-9]+", "_", title.strip().lower()).strip("_")[:60]
        return f"c_{name}" if name and name[0].isdigit() else name

    @staticmethod
    def _unique(name: str, used: set[str]) -> str:
        """Append a suffix until the name is unused."""
        base, i = name, 2
        while name in used:
            name = f"{base}_{i}"
            i += 1
        used.add(name)
        return name


def _is_numeric_text(text: str) -> bool:
    """True when a string is really a number like '1,200.50'."""
    return bool(re.fullmatch(r"[-+]?[\d,]*\.?\d+%?", text.strip()))


def coerce(value: object, dtype: str) -> object:
    """Convert a cell value to the column's type (None if impossible)."""
    if value is None:
        return None
    if dtype == "FLOAT64":
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    if dtype == "BOOL":
        return bool(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)
