"""Resolves the caller's tenant: API key, API Gateway claims, a verified JWT, or a dev header."""

from __future__ import annotations

import base64
import hmac
import json
import os
import threading
import time
import urllib.request

from excelrag.ingestion.events import TENANT_RE
from excelrag.web.http import HttpError, Request

_DEFAULT_CERTS = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"


class _CertCache:
    """Fetches the issuer's public signing certs once per TTL (not per request)."""

    def __init__(self, url: str, ttl_s: int = 3600) -> None:
        """Set the certs URL and refresh interval."""
        self._url = url
        self._ttl = ttl_s
        self._certs: dict[str, str] = {}
        self._expires = 0.0
        self._lock = threading.Lock()

    def get(self) -> dict[str, str]:
        """Current certs (refreshed when stale)."""
        with self._lock:
            if time.monotonic() > self._expires:
                with urllib.request.urlopen(self._url, timeout=5) as resp:   # noqa: S310 - fixed https URL
                    self._certs = json.loads(resp.read())
                self._expires = time.monotonic() + self._ttl
            return self._certs


class TenantResolver:
    """Strategy chosen by AUTH_MODE: jwt | gateway | api_key | none (local only)."""

    def __init__(self, mode: str | None = None, api_keys: str | None = None, cell_id: str | None = None) -> None:
        """Load the mode, optional API keys, JWT settings and this instance's cell."""
        self.mode = mode or os.environ.get("AUTH_MODE", "gateway")
        raw = api_keys if api_keys is not None else os.environ.get("API_KEYS", "")
        self._keys = dict(p.split(":", 1) for p in raw.split(",") if ":" in p)
        self._cell = cell_id if cell_id is not None else os.environ.get("CELL_ID", "")
        self._audience = os.environ.get("JWT_AUDIENCE", "")
        self._issuer = os.environ.get("JWT_ISSUER", "")
        self._certs = _CertCache(os.environ.get("JWT_CERTS_URL", _DEFAULT_CERTS)) if self.mode == "jwt" else None

    def _verified_claims(self, req: Request) -> dict:
        """Verify an RS256 bearer token's signature, audience, issuer and expiry with google-auth."""
        from google.auth import jwt   # Google library; imported lazily so other modes need nothing extra

        token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not token:
            raise HttpError(401, "missing bearer token")
        try:
            claims = jwt.decode(token, certs=self._certs.get(), audience=self._audience or None)
        except ValueError as exc:
            raise HttpError(401, f"invalid token: {exc}") from exc
        if self._issuer and claims.get("iss") != self._issuer:
            raise HttpError(401, "wrong token issuer")
        return claims

    def resolve(self, req: Request) -> str:
        """Return a validated tenant id or raise 401/403/421."""
        claims: dict = {}
        if self.mode == "api_key":
            token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            tenant = next((t for k, t in self._keys.items() if hmac.compare_digest(k, token)), None)
            if not tenant:
                raise HttpError(401, "invalid API key")
        elif self.mode == "jwt":
            claims = self._verified_claims(req)
            tenant = str(claims.get("tenant_id", ""))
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
        if self._cell and claims.get("cell") and claims["cell"] != self._cell:
            raise HttpError(421, f"tenant belongs to cell {claims['cell']}")   # misrouted: client must use its cell URL
        return tenant
