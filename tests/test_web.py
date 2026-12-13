"""Tests for events parsing, auth and API routes (called directly, no network)."""

from __future__ import annotations

import base64
import json
import unittest

from helpers import memory_container, sample_bytes

from excelrag.ingestion.events import InvalidEvent, doc_from_pubsub
from excelrag.web.api import build_router
from excelrag.web.auth import TenantResolver
from excelrag.web.http import HttpError, Request


def req(method: str, path: str, headers: dict | None = None, body: bytes = b"", query: dict | None = None) -> Request:
    """Build a Request."""
    return Request(method, path, query or {}, {k.lower(): v for k, v in (headers or {}).items()}, body, "rid")


class EventTests(unittest.TestCase):
    """Pub/Sub envelope parsing."""

    def test_parses_gcs_notification(self) -> None:
        """Tenant and hash come from the object path and metadata."""
        data = base64.b64encode(json.dumps({"md5Hash": "abc", "name": "tenants/acme/uploads/a.xlsx"}).encode())
        doc = doc_from_pubsub({"message": {"attributes": {"bucketId": "raw", "objectId": "tenants/acme/uploads/a.xlsx",
                                                         "eventType": "OBJECT_FINALIZE"}, "data": data.decode()}})
        self.assertEqual((doc.tenant_id, doc.file_name, doc.source_uri), ("acme", "a.xlsx", "gs://raw/tenants/acme/uploads/a.xlsx"))

    def test_rejects_paths_outside_tenants(self) -> None:
        """Objects not under tenants/<id>/ are ignored."""
        with self.assertRaises(InvalidEvent):
            doc_from_pubsub({"message": {"attributes": {"bucketId": "raw", "objectId": "x.xlsx"}}})


class AuthTests(unittest.TestCase):
    """TenantResolver strategies."""

    def test_api_key(self) -> None:
        """A valid key maps to its tenant; a bad key is refused."""
        auth = TenantResolver("api_key", "k1:acme")
        self.assertEqual(auth.resolve(req("GET", "/", {"Authorization": "Bearer k1"})), "acme")
        with self.assertRaises(HttpError):
            auth.resolve(req("GET", "/", {"Authorization": "Bearer nope"}))

    def test_gateway_claims(self) -> None:
        """The tenant comes from API Gateway's forwarded JWT claims."""
        info = base64.urlsafe_b64encode(json.dumps({"tenant_id": "acme"}).encode()).decode().rstrip("=")
        self.assertEqual(TenantResolver("gateway").resolve(req("GET", "/", {"X-Apigateway-Api-Userinfo": info})), "acme")

    def test_wrong_cell_is_rejected(self) -> None:
        """A tenant routed to another cell gets 421 so the client retries on its own cell."""
        info = base64.urlsafe_b64encode(json.dumps({"tenant_id": "acme", "cell": "cell-7"}).encode()).decode()
        with self.assertRaises(HttpError) as ctx:
            TenantResolver("gateway", cell_id="cell-0").resolve(req("GET", "/", {"X-Apigateway-Api-Userinfo": info}))
        self.assertEqual(ctx.exception.status, 421)

    def test_jwt_mode_requires_valid_token(self) -> None:
        """A garbage bearer token is refused (signature checked by google-auth)."""
        try:
            import google.auth  # noqa: F401
        except ImportError:
            self.skipTest("google-auth not installed")
        auth = TenantResolver("jwt")
        auth._certs.get = lambda: {}  # noqa: SLF001 - no network in tests
        with self.assertRaises(HttpError):
            auth.resolve(req("GET", "/", {"Authorization": "Bearer not.a.jwt"}))


class ApiTests(unittest.TestCase):
    """API routes on the in-memory backend."""

    def setUp(self) -> None:
        """Router with dev auth."""
        self.c = memory_container()
        self.r = build_router(self.c, TenantResolver("none"))

    def test_upload_ingests_locally(self) -> None:
        """Uploading in memory mode runs the pipeline inline."""
        resp = self.r.dispatch(req("POST", "/v1/documents", {"X-File-Name": "retail_demo.xlsx"}, sample_bytes()))
        self.assertEqual(json.loads(resp.body)["status"], "READY")

    def test_upload_rejects_other_types(self) -> None:
        """Non-Excel files are refused."""
        with self.assertRaises(HttpError):
            self.r.dispatch(req("POST", "/v1/documents", {"X-File-Name": "x.csv"}, b"a,b"))

    def test_asset_of_other_tenant_is_forbidden(self) -> None:
        """You cannot fetch another tenant's image."""
        with self.assertRaises(HttpError):
            self.r.dispatch(req("GET", "/v1/assets", {"X-Tenant-Id": "demo"},
                                query={"uri": f"gs://{self.c.s.asset_bucket}/other/x.png"}))


if __name__ == "__main__":
    unittest.main()
