"""Shared SQLite helpers: create typed sheet tables, serialize/merge per-document snapshots (stdlib sqlite3)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Callable

from excelrag.domain.models import SheetTable

_TYPES = {"FLOAT64": "REAL", "BOOL": "INTEGER", "STRING": "TEXT"}


def create_tables(conn: sqlite3.Connection, tables: list[SheetTable], name: Callable[[str], str]) -> list[str]:
    """Create and fill one SQLite table per sheet; returns the created names."""
    created = []
    for t in tables:
        table = name(t.table_name)
        cols = ", ".join([f'"{c.name}" {_TYPES[c.dtype]}' for c in t.columns] + ['"_row" INTEGER'])
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
        conn.execute(f'CREATE TABLE "{table}" ({cols})')
        keys = [c.name for c in t.columns] + ["_row"]
        conn.executemany(f'INSERT INTO "{table}" ({", ".join(chr(34) + k + chr(34) for k in keys)}) '
                         f'VALUES ({", ".join("?" for _ in keys)})',
                         [[r.get(k) for k in keys] for r in t.rows])
        created.append(table)
    conn.commit()
    return created


def build_snapshot(tables: list[SheetTable]) -> bytes:
    """One document's tables as a compact SQLite file (bytes)."""
    conn = sqlite3.connect(":memory:")
    try:
        create_tables(conn, tables, lambda n: n)
        conn.execute("VACUUM")
        return conn.serialize()
    finally:
        conn.close()


def merge_snapshots(snapshots: list[bytes]) -> sqlite3.Connection:
    """Merge per-document snapshots into one read-only in-memory DB for a tenant."""
    target = sqlite3.connect(":memory:", check_same_thread=False)
    for i, data in enumerate(snapshots):
        fd, path = tempfile.mkstemp(suffix=".sqlite")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            target.execute(f"ATTACH DATABASE ? AS s{i}", (path,))
            for name, ddl in target.execute(f"SELECT name, sql FROM s{i}.sqlite_master WHERE type='table'").fetchall():
                target.execute(ddl)
                target.execute(f'INSERT INTO main."{name}" SELECT * FROM s{i}."{name}"')
            target.commit()
            target.execute(f"DETACH DATABASE s{i}")
        finally:
            os.unlink(path)
    target.execute("PRAGMA query_only = ON")
    return target
