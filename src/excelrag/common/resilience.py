"""Retry with exponential backoff + jitter, for transient cloud/API errors."""

from __future__ import annotations

import functools
import random
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")

_TRANSIENT_MARKERS = ("429", "500", "502", "503", "504", "deadline", "unavailable",
                      "resource exhausted", "rate limit", "timeout", "temporarily")


def is_transient(exc: Exception) -> bool:
    """Guess whether an error is worth retrying."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(m in text for m in _TRANSIENT_MARKERS) or isinstance(exc, (TimeoutError, ConnectionError))


def retry(attempts: int = 5, base_delay: float = 0.5, max_delay: float = 20.0,
          should_retry: Callable[[Exception], bool] = is_transient) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator: retry a function on transient errors with full-jitter backoff."""

    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        """Wrap the function."""

        @functools.wraps(fn)
        def wrapper(*args: object, **kwargs: object) -> T:
            """Call the function, retrying on transient failure."""
            for attempt in range(1, attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001 - re-raised below
                    if attempt == attempts or not should_retry(exc):
                        raise
                    time.sleep(random.uniform(0, min(max_delay, base_delay * 2 ** attempt)))
            raise RuntimeError("unreachable")

        return wrapper

    return decorator
