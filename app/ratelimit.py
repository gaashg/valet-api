# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Per-address rate limits (design 6.2): every route, and stricter for the guest page.

Counts live in this process only. The API runs on Vercel, where each instance keeps its
own counts and loses them when it stops, so this slows a guesser down but is no hard
cap. A 128-bit token is the real protection; see docs/open-issues.md, issue 9.
"""

import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import Request

from app.config import get_settings
from app.errors import ApiError

MAX_KEYS = 10_000  # forget the oldest addresses past this, so memory stays bounded


class RateLimiter:
    def __init__(
        self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic
    ):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        hits = self._hits.pop(key, None) or deque()
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        self._hits[key] = hits  # most recent last, for the trim below
        if len(self._hits) > MAX_KEYS:
            del self._hits[next(iter(self._hits))]
        return hits

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, self.clock())) >= self.limit

    def hit(self, key: str) -> bool:
        """Counts one hit. False if the key was already at its limit."""
        with self._lock:
            now = self.clock()
            hits = self._recent(key, now)
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def client_address(request: Request) -> str:
    """The caller's address: from the header the platform sets (CLIENT_IP_HEADER), else
    the socket's. Never from a header a client controls (CR-20)."""
    header = get_settings().address_header
    if header and (value := request.headers.get(header)):
        return value.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# Every route but the internal ones (app/middleware.py). Generous: neighbours may share an
# address, and the app checks for news every 30 seconds.
ALL_REQUESTS = RateLimiter(limit=3000, window_seconds=300)

# The guest page: any request, and lookups of a link that doesn't work.
PASS_REQUESTS = RateLimiter(limit=120, window_seconds=600)
PASS_FAILURES = RateLimiter(limit=20, window_seconds=600)


def limit_pass_requests(request: Request) -> None:
    address = client_address(request)
    if PASS_FAILURES.blocked(address) or not PASS_REQUESTS.hit(address):
        raise ApiError(429, "RATE_LIMITED", headers={"Retry-After": "600"})


def count_pass_failure(request: Request) -> None:
    PASS_FAILURES.hit(client_address(request))
