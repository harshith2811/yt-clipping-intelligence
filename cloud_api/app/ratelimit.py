"""Layer-1 in-memory token buckets (coarse admission control; durable quotas live in Postgres)."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    """Per-key token bucket. Bounded memory: least-recently-used keys are evicted."""

    def __init__(
        self,
        capacity: float,
        refill_per_second: float,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity <= 0 or refill_per_second <= 0:
            raise ValueError("capacity and refill rate must be positive")
        self.capacity = float(capacity)
        self.refill = float(refill_per_second)
        self.max_keys = max_keys
        self._clock = clock
        self._buckets: "OrderedDict[str, _Bucket]" = OrderedDict()

    def retry_after(self, key: str, cost: float = 1.0) -> float:
        """Seconds until ``cost`` would be available for ``key`` (0 = available now). Consumes nothing."""
        bucket = self._buckets.get(key)
        if bucket is None:
            return 0.0
        tokens = min(self.capacity, bucket.tokens + (self._clock() - bucket.updated) * self.refill)
        return 0.0 if tokens >= cost else (cost - tokens) / self.refill

    def try_acquire(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
        """Return ``(allowed, retry_after_seconds)``."""
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _Bucket(tokens=self.capacity, updated=now)
            self._buckets[key] = bucket
            if len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
        else:
            self._buckets.move_to_end(key)
            bucket.tokens = min(self.capacity, bucket.tokens + (now - bucket.updated) * self.refill)
            bucket.updated = now
        if bucket.tokens >= cost:
            bucket.tokens -= cost
            return True, 0.0
        return False, (cost - bucket.tokens) / self.refill


@dataclass
class Limiters:
    """Policy table from 08_SECURITY_QUOTAS_AND_CIRCUIT_BREAKERS.md §3."""

    unauthenticated_ip: TokenBucketLimiter
    failed_auth_ip: TokenBucketLimiter
    join_ip: TokenBucketLimiter
    pairing_ip: TokenBucketLimiter
    user: TokenBucketLimiter
    device_sync: TokenBucketLimiter
    device_preview: TokenBucketLimiter

    @classmethod
    def default(cls) -> "Limiters":
        return cls(
            unauthenticated_ip=TokenBucketLimiter(30, 30 / 60),
            # Consumed only by *failed* device logins, so a fleet behind one NAT is never throttled.
            failed_auth_ip=TokenBucketLimiter(30, 30 / 60),
            join_ip=TokenBucketLimiter(10, 10 / 60),
            pairing_ip=TokenBucketLimiter(5, 5 / 600),
            user=TokenBucketLimiter(60, 60 / 60),
            device_sync=TokenBucketLimiter(5, 12 / 60),
            device_preview=TokenBucketLimiter(10, 10 / 60),
        )
