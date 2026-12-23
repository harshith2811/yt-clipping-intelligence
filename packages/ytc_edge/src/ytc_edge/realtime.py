"""Supabase Realtime client (Phoenix channels, JSON serializer 1.0.0).

Strictly a wake-up hint: payloads are never acted on; claiming always goes through
POST /api/v1/worker/sync. ``connected`` is true only after the server has accepted
the channel join, so the cloud never relaxes polling for a dead socket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import websockets

from ytc_protocol.worker_protocol import RealtimeGrant

logger = logging.getLogger("ytc.edge.realtime")

HEARTBEAT_SECONDS = 25.0
JOIN_TIMEOUT_SECONDS = 15.0


class RealtimeClient:
    """Phoenix protocol client for Supabase Realtime channels."""

    def __init__(self, on_job_wake: Callable[[], None], grant: Optional[RealtimeGrant] = None) -> None:
        self.on_job_wake = on_job_wake
        self.grant = grant
        self.connected = False
        self._ref = 0
        self._running = False
        self._ws: Any = None
        self._have_grant = asyncio.Event()
        if grant:
            self._have_grant.set()

    def update_grant(self, grant: RealtimeGrant) -> None:
        """Adopt a fresh credential; an open channel is re-authorised in place before the old one expires."""
        changed = self.grant is None or grant.access_token != self.grant.access_token
        self.grant = grant
        self._have_grant.set()
        if changed and self.connected and self._ws is not None:
            asyncio.ensure_future(self._push_token(self._ws, grant))

    async def _push_token(self, ws: Any, grant: RealtimeGrant) -> None:
        try:
            await self._send(ws, grant.topic, "access_token", {"access_token": grant.access_token})
        except Exception as exc:  # noqa: BLE001 - the read loop notices and reconnects
            logger.debug("token refresh failed: %s", type(exc).__name__)

    def _next_ref(self) -> str:
        self._ref += 1
        return str(self._ref)

    async def _send(self, ws: Any, topic: str, event: str, payload: dict[str, Any]) -> str:
        ref = self._next_ref()
        await ws.send(json.dumps({"topic": topic, "event": event, "payload": payload, "ref": ref}))
        return ref

    async def run(self) -> None:
        """Main connection loop with automatic reconnect and jittered backoff."""
        self._running = True
        failures = 0
        while self._running:
            await self._have_grant.wait()
            if not self._running:
                break
            try:
                await self._session()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                failures += 1
                logger.info("realtime disconnected (%s); polling continues", type(exc).__name__)
            finally:
                self.connected = False
                self._ws = None
            if self._running:
                await asyncio.sleep(min(2.0 * 2 ** min(failures, 5), 60.0) * random.uniform(0.8, 1.2))

    async def _session(self) -> None:
        grant = self.grant
        assert grant is not None
        url = f"{grant.url}?{urlencode({'apikey': grant.apikey, 'vsn': '1.0.0'})}"
        async with websockets.connect(url, ping_interval=20, ping_timeout=10, open_timeout=15) as ws:
            self._ws = ws
            join_ref = await self._send(ws, grant.topic, "phx_join", {
                "config": {
                    "broadcast": {"ack": False, "self": False},
                    "presence": {"key": ""},
                    "postgres_changes": [
                        {"event": "*", "schema": "public", "table": "jobs", "filter": grant.filter}
                    ],
                },
                "access_token": grant.access_token,
            })
            await asyncio.wait_for(self._await_join(ws, join_ref), JOIN_TIMEOUT_SECONDS)
            self.connected = True
            logger.info("realtime channel joined")
            self.on_job_wake()  # anything inserted while disconnected
            heartbeat = asyncio.ensure_future(self._heartbeat_loop(ws))
            try:
                async for raw in ws:
                    self._handle(json.loads(raw), grant.topic)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

    async def _await_join(self, ws: Any, join_ref: str) -> None:
        while True:
            message = json.loads(await ws.recv())
            if message.get("event") == "phx_reply" and message.get("ref") == join_ref:
                if message.get("payload", {}).get("status") != "ok":
                    raise ConnectionError("realtime join was refused")
                return

    def _handle(self, message: dict[str, Any], topic: str) -> None:
        event = message.get("event")
        if event == "postgres_changes":
            self.on_job_wake()
        elif event in ("phx_error", "phx_close") and message.get("topic") == topic:
            raise ConnectionError(f"realtime channel closed by server ({event})")
        elif event == "system" and message.get("payload", {}).get("status") == "error":
            raise ConnectionError("realtime subscription was refused")

    async def _heartbeat_loop(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            await self._send(ws, "phoenix", "heartbeat", {})

    def stop(self) -> None:
        self._running = False
        self._have_grant.set()
        if self._ws is not None:
            asyncio.ensure_future(self._ws.close())
