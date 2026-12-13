"""Pure-stdlib .xlsx/.xlsm reader: cells (with dates), merged ranges and anchored images."""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from datetime import datetime, timedelta
from xml.etree import ElementTree as ET

from excelrag.domain.models import Cell, CellValue, Sheet, SheetImage, Workbook, col_number

NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
_R_ID = f"{{{NS['r']}}}id"
_R_EMBED = f"{{{NS['r']}}}embed"
_BUILTIN_DATE_FMTS = {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
         ".bmp": "image/bmp", ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff"}
_CELL_REF = re.compile(r"([A-Z]+)(\d+)")


class XlsxSecurityError(ValueError):
    """Raised when a file looks malicious (zip bomb, DTD, path tricks)."""


class XlsxReader:
    """Reads an .xlsx file from bytes into the Workbook domain model."""

    def __init__(self, max_uncompressed_bytes: int = 2 * 1024**3, max_ratio: int = 200) -> None:
        """Set zip-bomb limits."""
        self._max_bytes = max_uncompressed_bytes
        self._max_ratio = max_ratio

    # ---------- public ----------

    def read(self, data: bytes, file_name: str) -> Workbook:
        """Parse the whole workbook."""
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self._check_zip(zf)
            names = set(zf.namelist())
            shared = self._shared_strings(zf, names)
            date_styles = self._date_style_ids(zf, names)
            date1904 = self._is_1904(zf)
            sheets = []
            for index, (sheet_name, path) in enumerate(self._sheet_paths(zf)):
                sheet = Sheet(name=sheet_name, index=index)
                self._stream_sheet(zf, path, sheet, shared, date_styles, date1904)
                sheet.images = self._read_images(zf, names, path)
                sheets.append(sheet)
        return Workbook(file_name=file_name, sheets=sheets)

    # ---------- safety ----------

    def _check_zip(self, zf: zipfile.ZipFile) -> None:
        """Reject zip bombs and path traversal."""
        total = 0
        for info in zf.infolist():
            if info.filename.startswith("/") or ".." in info.filename.split("/"):
                raise XlsxSecurityError(f"unsafe path in archive: {info.filename}")
            total += info.file_size
            if info.compress_size and info.file_size / info.compress_size > self._max_ratio:
                raise XlsxSecurityError("suspicious compression ratio")
        if total > self._max_bytes:
            raise XlsxSecurityError("archive too large when uncompressed")
        if "xl/workbook.xml" not in zf.namelist():
            raise XlsxSecurityError("not an .xlsx workbook")

    def _xml(self, zf: zipfile.ZipFile, path: str) -> ET.Element:
        """Parse one small XML part, refusing DTDs (blocks entity-expansion attacks)."""
        raw = zf.read(path)
        if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw:
            raise XlsxSecurityError(f"DTD not allowed in {path}")
        return ET.fromstring(raw)

    def _check_no_dtd(self, zf: zipfile.ZipFile, path: str) -> None:
        """Refuse a large part whose prolog declares a DTD."""
        with zf.open(path) as fh:
            if b"<!DOCTYPE" in fh.read(4096):
                raise XlsxSecurityError(f"DTD not allowed in {path}")

    # ---------- workbook-level parts ----------

    def _rels(self, zf: zipfile.ZipFile, names: set[str], part: str) -> dict[str, str]:
        """Map relationship id -> absolute part path for a given part."""
        base, fname = posixpath.split(part)
        rels_path = posixpath.join(base, "_rels", fname + ".rels")
        if rels_path not in names:
            return {}
        out = {}
        for rel in self._xml(zf, rels_path).iterfind("rel:Relationship", NS):
            target = rel.get("Target", "")
            if rel.get("TargetMode") == "External":
                continue
            path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(base, target))
            out[rel.get("Id", "")] = path
        return out

    def _sheet_paths(self, zf: zipfile.ZipFile) -> list[tuple[str, str]]:
        """Ordered (sheet name, part path) pairs."""
        rels = self._rels(zf, set(zf.namelist()), "xl/workbook.xml")
        root = self._xml(zf, "xl/workbook.xml")
        return [(s.get("name", f"Sheet{i + 1}"), rels[s.get(_R_ID, "")])
                for i, s in enumerate(root.iterfind(".//m:sheets/m:sheet", NS)) if s.get(_R_ID, "") in rels]

    def _is_1904(self, zf: zipfile.ZipFile) -> bool:
        """Whether the workbook uses the 1904 date system."""
        pr = self._xml(zf, "xl/workbook.xml").find("m:workbookPr", NS)
        return pr is not None and pr.get("date1904") in ("1", "true")

    def _shared_strings(self, zf: zipfile.ZipFile, names: set[str]) -> list[str]:
        """Shared string table (rich text runs joined)."""
        if "xl/sharedStrings.xml" not in names:
            return []
        return ["".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t"))
                for si in self._xml(zf, "xl/sharedStrings.xml").iterfind("m:si", NS)]

    def _date_style_ids(self, zf: zipfile.ZipFile, names: set[str]) -> set[int]:
        """Indexes of cell styles that format numbers as dates."""
        if "xl/styles.xml" not in names:
            return set()
        root = self._xml(zf, "xl/styles.xml")
        custom = {int(f.get("numFmtId", "0")) for f in root.iterfind(".//m:numFmts/m:numFmt", NS)
                  if _looks_like_date(f.get("formatCode", ""))}
        date_fmts = _BUILTIN_DATE_FMTS | custom
        return {i for i, xf in enumerate(root.iterfind(".//m:cellXfs/m:xf", NS))
                if int(xf.get("numFmtId", "0")) in date_fmts}

    # ---------- sheet-level parts ----------

    def _stream_sheet(self, zf: zipfile.ZipFile, path: str, sheet: Sheet, shared: list[str],
                      date_styles: set[int], date1904: bool) -> None:
        """Stream a sheet with iterparse (constant memory per row); formulas use cached values."""
        self._check_no_dtd(zf, path)
        c_tag, row_tag, merge_tag = (f"{{{NS['m']}}}c", f"{{{NS['m']}}}row", f"{{{NS['m']}}}mergeCell")
        with zf.open(path) as fh:
            for _, el in ET.iterparse(fh, events=("end",)):
                if el.tag == c_tag:
                    match = _CELL_REF.fullmatch(el.get("r", ""))
                    value = self._cell_value(el, shared, date_styles, date1904) if match else None
                    if match and value is not None and value != "":
                        row, col = int(match.group(2)), col_number(match.group(1))
                        sheet.cells[(row, col)] = Cell(row=row, col=col, value=value)
                elif el.tag == row_tag:
                    el.clear()
                elif el.tag == merge_tag:
                    sheet.merged_ranges.append(el.get("ref", ""))

    def _cell_value(self, c: ET.Element, shared: list[str], date_styles: set[int], date1904: bool) -> CellValue:
        """Decode one <c> element into a Python value."""
        kind = c.get("t", "n")
        v = c.find("m:v", NS)
        text = v.text if v is not None else None
        if kind == "inlineStr":
            return "".join(t.text or "" for t in c.iter(f"{{{NS['m']}}}t")).strip()
        if text is None:
            return None
        if kind == "s":
            return shared[int(text)].strip()
        if kind in ("str", "e"):
            return text.strip()
        if kind == "b":
            return text == "1"
        num = float(text)
        if int(c.get("s", "0")) in date_styles:
            return _excel_date(num, date1904)
        return int(num) if num.is_integer() and abs(num) < 2**53 else num

    def _read_images(self, zf: zipfile.ZipFile, names: set[str], sheet_path: str) -> list[SheetImage]:
        """Images in the sheet's drawing, each with its top-left anchor cell."""
        images = []
        for drawing_path in self._rels(zf, names, sheet_path).values():
            if "/drawings/" not in drawing_path or drawing_path not in names:
                continue
            media = self._rels(zf, names, drawing_path)
            root = self._xml(zf, drawing_path)
            for anchor in list(root.iterfind("xdr:twoCellAnchor", NS)) + list(root.iterfind("xdr:oneCellAnchor", NS)):
                frm = anchor.find("xdr:from", NS)
                blip = anchor.find(".//xdr:pic/xdr:blipFill/a:blip", NS)
                if frm is None or blip is None:
                    continue
                target = media.get(blip.get(_R_EMBED, ""))
                if not target or target not in names:
                    continue
                ext = posixpath.splitext(target)[1].lower()
                images.append(SheetImage(
                    name=posixpath.basename(target), data=zf.read(target),
                    mime_type=_MIME.get(ext, "application/octet-stream"),
                    anchor_row=int(frm.findtext("xdr:row", "0", NS)) + 1,
                    anchor_col=int(frm.findtext("xdr:col", "0", NS)) + 1,
                ))
        return images


def _looks_like_date(fmt: str) -> bool:
    """Heuristic: a number format containing day/month/year tokens is a date."""
    cleaned = re.sub(r'"[^"]*"|\[[^\]]*\]', "", fmt.lower())
    return bool(re.search(r"[dmy]", cleaned)) and "0" not in cleaned.replace("00", "")


def _excel_date(serial: float, date1904: bool) -> str:
    """Convert an Excel serial date to ISO-8601 text."""
    epoch = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
    dt = epoch + timedelta(days=serial)
    return dt.date().isoformat() if dt.time() == datetime.min.time() else dt.isoformat(timespec="seconds")
