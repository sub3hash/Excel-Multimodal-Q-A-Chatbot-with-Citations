"""Resolves the caller's tenant: API key, API Gateway JWT claims, or a dev header."""

from __future__ import annotations

import base64
import hmac
import json
import os

from excelrag.ingestion.events import TENANT_RE
from excelrag.web.http import HttpError, Request


class TenantResolver:
    """Strategy chosen by AUTH_MODE: api_key | gateway | none (local only)."""

    def __init__(self, mode: str | None = None, api_keys: str | None = None) -> None:
        """Load mode and the optional 'key:tenant,...' map."""
        self.mode = mode or os.environ.get("AUTH_MODE", "gateway")
        raw = api_keys if api_keys is not None else os.environ.get("API_KEYS", "")
        self._keys = dict(p.split(":", 1) for p in raw.split(",") if ":" in p)

    def resolve(self, req: Request) -> str:
        """Return a validated tenant id or raise 401/403."""
        if self.mode == "api_key":
            token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            tenant = next((t for k, t in self._keys.items() if hmac.compare_digest(k, token)), None)
            if not tenant:
                raise HttpError(401, "invalid API key")
        elif self.mode == "gateway":
            info = req.headers.get("x-apigateway-api-userinfo", "")
            if not info:
                raise HttpError(401, "missing gateway identity")
            claims = json.loads(base64.urlsafe_b64decode(info + "=" * (-len(info) % 4)))
            tenant = str(claims.get("tenant_id", ""))
        else:
            tenant = req.headers.get("x-tenant-id", "demo")
        if not TENANT_RE.match(tenant):
            raise HttpError(403, "invalid tenant")
        return tenant
