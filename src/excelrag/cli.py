"""Operator CLI: bootstrap BigQuery, backfill a bucket prefix, upload a file, ask a question."""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from excelrag.container import Container
from excelrag.ingestion.events import doc_from_object, upload_path

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def cmd_bootstrap(c: Container, _: argparse.Namespace) -> None:
    """Create the BigQuery core tables, or the Spanner schema on the planet-scale backend."""
    if c.s.backend == "scale":
        c._spanner.bootstrap()   # noqa: SLF001 - operator command
    else:
        c._bq.bootstrap()   # noqa: SLF001
    print("bootstrap done")


def cmd_upload(c: Container, a: argparse.Namespace) -> None:
    """Upload a local workbook to the raw bucket (the storage event triggers ingestion)."""
    path = Path(a.file)
    uri = c.blobs.write(c.s.raw_bucket, upload_path(a.tenant, path.name), path.read_bytes(), _XLSX_MIME)
    print(f"uploaded {uri}")


def cmd_backfill(c: Container, a: argparse.Namespace) -> None:
    """Re-run the pipeline for every workbook under a gs:// prefix (idempotent; --force to rebuild)."""
    from google.cloud import storage
    client = storage.Client(project=c.s.project_id)
    bucket, _, prefix = a.prefix[5:].partition("/")
    blobs = [b for b in client.list_blobs(bucket, prefix=prefix) if b.name.lower().endswith((".xlsx", ".xlsm"))]
    pipeline = c.pipeline(force=a.force)

    def run(blob):  # noqa: ANN001, ANN202
        """Ingest one object."""
        h = blob.md5_hash or f"{blob.crc32c}:{blob.generation}"
        return pipeline.run(doc_from_object(bucket, blob.name, h)).status.value

    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        for blob, status in zip(blobs, pool.map(run, blobs)):
            print(f"{status:10} {blob.name}")


def cmd_ask(c: Container, a: argparse.Namespace) -> None:
    """Ask a question and print the cited answer."""
    print(json.dumps(c.qa.ask(a.tenant, a.question).to_dict(), indent=2))


def main(argv: list[str] | None = None) -> None:
    """Parse arguments and run a command."""
    p = argparse.ArgumentParser(prog="excelrag")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bootstrap")
    up = sub.add_parser("upload")
    up.add_argument("file")
    up.add_argument("--tenant", required=True)
    bf = sub.add_parser("backfill")
    bf.add_argument("prefix", help="gs://bucket/tenants/<tenant>/")
    bf.add_argument("--force", action="store_true")
    bf.add_argument("--workers", type=int, default=4)
    ask = sub.add_parser("ask")
    ask.add_argument("question")
    ask.add_argument("--tenant", required=True)
    a = p.parse_args(argv)
    {"bootstrap": cmd_bootstrap, "upload": cmd_upload, "backfill": cmd_backfill, "ask": cmd_ask}[a.cmd](Container(), a)


if __name__ == "__main__":
    main(sys.argv[1:])
