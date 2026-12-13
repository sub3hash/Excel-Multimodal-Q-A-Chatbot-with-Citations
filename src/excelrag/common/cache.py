"""Thread-safe in-process LRU cache with TTL (per Cloud Run instance)."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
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
