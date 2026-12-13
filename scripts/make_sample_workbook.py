"""Builds sample_data/retail_demo.xlsx with numbers, dates, long text, a merged title and embedded images (stdlib only)."""

from __future__ import annotations

import struct
import sys
import zipfile
import zlib
from pathlib import Path
from xml.sax.saxutils import escape


def png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A solid-colour PNG built with zlib + struct."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        """One PNG chunk with CRC."""
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def col(n: int) -> str:
    """1 -> A."""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def sheet_xml(rows: list[list[object]], merges: list[str], date_cols: set[int], drawing: bool) -> str:
    """Worksheet XML with inline strings, numbers and date-styled serials."""
    out = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, v in enumerate(row, start=1):
            ref = f"{col(c)}{r}"
            if v is None:
                continue
            if isinstance(v, (int, float)):
                style = ' s="1"' if c in date_cols and r > 2 else ""
                cells.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(v))}</t></is></c>')
        out.append(f'<row r="{r}">{"".join(cells)}</row>')
    merge = (f'<mergeCells count="{len(merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in merges)
             + "</mergeCells>") if merges else ""
    draw = '<drawing r:id="rId1"/>' if drawing else ""
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheetData>{"".join(out)}</sheetData>{merge}{draw}</worksheet>')


def drawing_xml(anchors: list[tuple[int, int, str]]) -> str:
    """Drawing part anchoring each image at (row, col) zero-based."""
    pics = []
    for i, (row0, col0, rid) in enumerate(anchors, start=1):
        pics.append(
            f'<xdr:oneCellAnchor><xdr:from><xdr:col>{col0}</xdr:col><xdr:colOff>0</xdr:colOff>'
            f'<xdr:row>{row0}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:ext cx="952500" cy="952500"/>'
            f'<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="{i + 1}" name="Picture {i}"/><xdr:cNvPicPr/></xdr:nvPicPr>'
            f'<xdr:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
            '<xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic><xdr:clientData/>'
            '</xdr:oneCellAnchor>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            + "".join(pics) + "</xdr:wsDr>")


def rels(items: list[tuple[str, str, str]]) -> str:
    """Relationships part."""
    body = "".join(f'<Relationship Id="{i}" Type="{t}" Target="{tg}"/>' for i, t, tg in items)
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{body}</Relationships>')


R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"

SALES = [
    ["Q3 2026 Regional Sales Report", None, None, None, None, None],
    ["Order Date", "Region", "Product", "Units", "Revenue (USD)", "Notes"],
    [46204, "North", "Trail Runner X", 120, 14400.0, "Launch promo week"],
    [46205, "South", "City Walker", 85, 6375.5, "Store remodel in progress"],
    [46210, "North", "City Walker", 60, 4500.0, "Restock delayed by supplier"],
    [46222, "West", "Trail Runner X", 200, 24000.0, "Best week of the quarter"],
    [46235, "South", "Trail Runner X", 40, 4800.0, "Rainy season, low footfall"],
    [46250, "West", "Aqua Sandal", 150, 3750.25, "Beach festival pop-up stall"],
]
PRODUCTS = [
    ["Product", "Category", "Price (USD)", "Description", "Photo"],
    ["Trail Runner X", "Running", 120, "Lightweight trail running shoe with a reinforced toe cap, "
     "4 mm drop and a recycled rubber outsole. Warranty: 12 months against manufacturing defects. "
     "Recommended for rocky and muddy terrain; not intended for road racing.", None],
    ["City Walker", "Lifestyle", 75, "Everyday walking shoe with memory-foam insole and water-resistant "
     "leather upper. Warranty: 6 months. Machine washing is not recommended and voids the warranty.", None],
    ["Aqua Sandal", "Water", 25, "Quick-dry sandal for beach and pool use with anti-slip sole. "
     "Warranty: 3 months. Available in blue and orange.", None],
]


def build(path: Path) -> None:
    """Write the workbook."""
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
            '</Types>'),
        "_rels/.rels": rels([("rId1", R + "officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sales" sheetId="1" r:id="rId1"/><sheet name="Products" sheetId="2" r:id="rId2"/></sheets>'
            '</workbook>'),
        "xl/_rels/workbook.xml.rels": rels([("rId1", R + "worksheet", "worksheets/sheet1.xml"),
                                            ("rId2", R + "worksheet", "worksheets/sheet2.xml"),
                                            ("rId3", R + "styles", "styles.xml")]),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/></cellXfs></styleSheet>'),
        "xl/worksheets/sheet1.xml": sheet_xml(SALES, ["A1:F1"], {1}, drawing=False),
        "xl/worksheets/sheet2.xml": sheet_xml(PRODUCTS, [], set(), drawing=True),
        "xl/worksheets/_rels/sheet2.xml.rels": rels([("rId1", R + "drawing", "../drawings/drawing1.xml")]),
        "xl/drawings/drawing1.xml": drawing_xml([(1, 4, "rId1"), (2, 4, "rId2"), (3, 4, "rId3")]),
        "xl/drawings/_rels/drawing1.xml.rels": rels([("rId1", R + "image", "../media/image1.png"),
                                                     ("rId2", R + "image", "../media/image2.png"),
                                                     ("rId3", R + "image", "../media/image3.png")]),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
        zf.writestr("xl/media/image1.png", png(64, 64, (200, 60, 40)))
        zf.writestr("xl/media/image2.png", png(64, 64, (90, 70, 50)))
        zf.writestr("xl/media/image3.png", png(64, 64, (30, 120, 220)))


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "sample_data" / "retail_demo.xlsx"
    build(out)
    print(f"wrote {out}")
