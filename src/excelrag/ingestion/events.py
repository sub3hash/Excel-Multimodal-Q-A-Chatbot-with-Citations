"""Turns storage events (GCS notifications via Pub/Sub) into DocumentRefs; tenant comes from the object path."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

from excelrag.domain.models import DocumentRef

TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
_PATH_RE = re.compile(r"^tenants/([^/]+)/(.+)$")


class InvalidEvent(ValueError):
    """The event is not something we should ingest."""


def upload_path(tenant_id: str, file_name: str) -> str:
    """Object path for an uploaded file: tenants/<tenant>/uploads/<file>."""
    return f"tenants/{tenant_id}/uploads/{file_name}"


def doc_from_object(bucket: str, name: str, content_hash: str, scheme: str = "gs") -> DocumentRef:
    """Build a DocumentRef from an object location."""
    m = _PATH_RE.match(name)
    if not m or not TENANT_RE.match(m.group(1)):
        raise InvalidEvent(f"object is not under tenants/<tenant>/: {name}")
    return DocumentRef(tenant_id=m.group(1), file_name=m.group(2).rsplit("/", 1)[-1],
                       source_uri=f"{scheme}://{bucket}/{name}", content_hash=content_hash)


def doc_from_pubsub(envelope: dict[str, Any]) -> DocumentRef:
    """Parse a Pub/Sub push envelope carrying a GCS OBJECT_FINALIZE notification."""
    msg = envelope.get("message") or {}
    attrs = msg.get("attributes") or {}
    if attrs.get("eventType") not in (None, "OBJECT_FINALIZE"):
        raise InvalidEvent(f"ignored event type {attrs.get('eventType')}")
    meta = json.loads(base64.b64decode(msg.get("data") or b"e30=") or b"{}")
    bucket = attrs.get("bucketId") or meta.get("bucket")
    name = attrs.get("objectId") or meta.get("name")
    if not bucket or not name:
        raise InvalidEvent("missing bucket/object in event")
    content_hash = meta.get("md5Hash") or f"{meta.get('crc32c', '')}:{meta.get('generation', '')}"
    return doc_from_object(bucket, name, content_hash)
