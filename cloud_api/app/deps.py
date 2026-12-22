"""Request-scoped helpers shared by the routers."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TypeVar

import asyncpg
from pydantic import BaseModel, ValidationError
from starlette.requests import Request

from .config import Settings
from .errors import rate_limited, validation_error
from .ratelimit import Limiters, TokenBucketLimiter
from .storage import SupabaseStorage

logger = logging.getLogger("ytc.cloud")

M = TypeVar("M", bound=BaseModel)


def settings_of(request: Request) -> Settings:
    return request.app.state.settings


def pool_of(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


def limiters_of(request: Request) -> Limiters:
    return request.app.state.limiters


def client_ip(request: Request) -> str:
    """Client address, honouring exactly ``TRUSTED_PROXY_HOPS`` reverse proxies (Render = 1)."""
    hops = settings_of(request).trusted_proxy_hops
    if hops > 0:
        forwarded = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(forwarded) >= hops:
            return forwarded[-hops]
    return request.client.host if request.client else "unknown"


def enforce(limiter: TokenBucketLimiter, key: str) -> None:
    allowed, retry_after = limiter.try_acquire(key)
    if not allowed:
        raise rate_limited(retry_after)


def parse_body(model: type[M], body: bytes) -> M:
    try:
        return model.model_validate_json(body)
    except ValidationError as exc:
        raise validation_error(exc) from None


class Housekeeper:
    """Runs ``ytc_housekeeping()`` at most once per interval, piggybacking on traffic.

    Render Free instances sleep when idle, so a timer thread would be unreliable;
    work that arrives is the natural trigger.
    """

    def __init__(self, interval_seconds: int) -> None:
        self.interval = interval_seconds
        self._last = float("-inf")
        self._task: asyncio.Task[None] | None = None

    def maybe_run(self, pool: asyncpg.Pool, storage: "SupabaseStorage | None" = None, bucket: str = "previews") -> None:
        now = time.monotonic()
        if now - self._last < self.interval or (self._task is not None and not self._task.done()):
            return
        self._last = now
        self._task = asyncio.get_running_loop().create_task(self._run(pool, storage, bucket))

    async def _run(self, pool: asyncpg.Pool, storage: "SupabaseStorage | None", bucket: str) -> None:
        from .services.previews import prune_expired

        try:
            row = await pool.fetchrow("SELECT * FROM public.ytc_housekeeping()")
            logger.info("housekeeping: %s", dict(row) if row else {})
            if storage is not None:
                while pruned := await prune_expired(pool, storage, bucket):
                    logger.info("pruned %d expired preview objects", pruned)
        except Exception:  # noqa: BLE001 - housekeeping must never break request handling
            logger.exception("housekeeping failed")

    async def drain(self) -> None:
        if self._task is not None and not self._task.done():
            await asyncio.wait({self._task}, timeout=5)
