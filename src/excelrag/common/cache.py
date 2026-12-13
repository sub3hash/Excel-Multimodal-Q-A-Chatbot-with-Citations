"""Thread-safe in-process LRU cache with TTL (per Cloud Run instance)."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from excelrag.domain.ports import Cache


class TTLCache(Cache):
    """Bounded LRU cache whose entries expire after a TTL."""

    def __init__(self, ttl_seconds: int, max_items: int) -> None:
        """Create an empty cache."""
        self._ttl = ttl_seconds
        self._max = max_items
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        """Return a live value or None."""
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires, value = item
            if expires < time.monotonic():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: str, value: Any) -> None:
        """Insert a value, evicting the least recently used if full."""
        with self._lock:
            self._data[key] = (time.monotonic() + self._ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)


class TieredCache(Cache):
    """L1 in-process cache in front of a shared L2 (e.g. Spanner); L2 failures never break a request."""

    def __init__(self, l1: Cache, l2: Cache, encode: Callable[[Any], str], decode: Callable[[str], Any]) -> None:
        """Set both tiers and the codec used for L2."""
        self._l1 = l1
        self._l2 = l2
        self._encode = encode
        self._decode = decode

    def get(self, key: str) -> Any | None:
        """L1, then L2 (promoting hits into L1)."""
        value = self._l1.get(key)
        if value is not None:
            return value
        try:
            raw = self._l2.get(key)
        except Exception:  # noqa: BLE001 - the shared cache is an optimisation only
            return None
        if raw is None:
            return None
        value = self._decode(raw)
        self._l1.set(key, value)
        return value

    def set(self, key: str, value: Any) -> None:
        """Write both tiers (L2 best-effort)."""
        self._l1.set(key, value)
        try:
            self._l2.set(key, self._encode(value))
        except Exception:  # noqa: BLE001
            pass
