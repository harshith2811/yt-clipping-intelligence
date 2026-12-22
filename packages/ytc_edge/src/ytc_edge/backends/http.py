"""Zero-code Remote HTTP Backend Plugin (Architecture V3.1, §5.4).

Delegates a step to a compute service the *operator* configured (self-hosted GPU box,
RunPod, ComfyUI). Endpoint, credentials and LAN access are local settings; a cloud job
supplies only the request payload.

    [backends.http.comfy]
    capabilities = ["diffusion.flux"]
    url = "http://192.168.1.200:8188/api/render"
    allow_private = true                      # required for LAN addresses
    auth_secret = "comfy_token"               # optional: name in the OS keychain
    poll_url = "http://192.168.1.200:8188/api/status/{id}"
    result_field = "output_url"               # optional: downloaded and stored as an artifact
    output = "clip.mp4"
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Type
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel

from ytc_protocol.job_spec import HttpInputs, StepSpec

from ..backend_api import Backend, ProbeResult, StepContext, StepResult
from ..files import validate_safe_name
from ..ssrf import create_safe_client

logger = logging.getLogger("ytc.edge.backends.http")

_DONE = ("completed", "done", "success", "succeeded", "finished")
_FAILED = ("failed", "error", "cancelled", "canceled")
MAX_RESULT_BYTES = 4 * 1024**3


def _origin(url: str) -> tuple[str, Optional[str], Optional[int]]:
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.hostname, parts.port or (443 if parts.scheme.lower() == "https" else 80)


class HttpBackend(Backend):
    """Submit, poll and download against one operator-configured origin."""

    def __init__(
        self,
        name: str,
        capabilities: List[str],
        base_url: str,
        *,
        allow_private: bool = False,
        auth_secret: Optional[str] = None,
        poll_url: Optional[str] = None,
        id_field: str = "id",
        status_field: str = "status",
        result_field: Optional[str] = None,
        output: Optional[str] = None,
        poll_interval_s: float = 2.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        if urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError(f"http backend '{name}' needs an http(s) url")
        if not capabilities:
            raise ValueError(f"http backend '{name}' declares no capabilities")
        if poll_url and _origin(poll_url) != _origin(base_url):
            raise ValueError(f"http backend '{name}': poll_url must be on the same origin as url")
        self.name = name
        self._capabilities = list(capabilities)
        self._url = base_url
        self._allow_private = allow_private
        self._auth_secret = auth_secret
        self._poll_url = poll_url
        self._id_field, self._status_field, self._result_field = id_field, status_field, result_field
        self._output = validate_safe_name(output) if output else None
        self._poll_interval = max(0.2, poll_interval_s)
        self._transport = transport

    def probe(self) -> ProbeResult:
        return ProbeResult(self.name, True, self._capabilities)

    def input_model(self, capability: str) -> Type[BaseModel]:
        return HttpInputs

    def _client(self) -> httpx.AsyncClient:
        if self._transport is not None or self._allow_private:
            # Trusted local configuration: fixed origin, no redirects, no environment proxies.
            return httpx.AsyncClient(transport=self._transport, follow_redirects=False, trust_env=False, timeout=60.0)
        return create_safe_client(timeout=60.0)

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = HttpInputs.model_validate(step.inputs)
        headers: Dict[str, str] = {}
        if self._auth_secret:
            token = ctx.secrets.get(self._auth_secret)
            if not token:
                return StepResult(step.id, "failed", error=f"secret '{self._auth_secret}' is not set on this workstation",
                                  error_code="MISSING_SECRET", retryable=False)
            headers["Authorization"] = f"Bearer {token}"
        cancelled = asyncio.ensure_future(ctx.cancelled.wait())
        work = asyncio.ensure_future(self._work(step, ctx, inputs, headers))
        try:
            await asyncio.wait({cancelled, work}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                return StepResult(step.id, "cancelled", error="cancelled", error_code="CANCELLED")
            return work.result()
        except (httpx.HTTPError, ConnectionError) as exc:
            return StepResult(step.id, "failed", error=f"{self.name}: {type(exc).__name__}", error_code="REMOTE_UNAVAILABLE")
        finally:
            for task in (cancelled, work):
                task.cancel()
            await asyncio.gather(cancelled, work, return_exceptions=True)

    async def _work(self, step: StepSpec, ctx: StepContext, inputs: HttpInputs, headers: Dict[str, str]) -> StepResult:
        async with self._client() as client:
            ctx.progress(10, f"Submitting to {self.name}")
            data = await self._json(await client.post(self._url, json=inputs.payload, headers=headers))
            if self._poll_url:
                job = str(data.get(self._id_field, ""))
                if not job:
                    return StepResult(step.id, "failed", error=f"{self.name} returned no '{self._id_field}'")
                url = self._poll_url.replace("{id}", quote(job, safe=""))
                while True:
                    await asyncio.sleep(self._poll_interval)
                    data = await self._json(await client.get(url, headers=headers))
                    status = str(data.get(self._status_field, "")).lower()
                    if status in _DONE:
                        break
                    if status in _FAILED:
                        return StepResult(step.id, "failed", error=f"{self.name} reported '{status}'")
            outputs: Dict[str, Any] = {"response": data}
            if self._result_field:
                info = await self._download(client, str(data.get(self._result_field) or ""), ctx, headers)
                outputs.update({"output_0": str(info.path), "sha256_0": info.sha256})
            ctx.progress(100, f"{self.name} finished")
            return StepResult(step.id, "completed", outputs)

    @staticmethod
    async def _json(resp: httpx.Response) -> Dict[str, Any]:
        if resp.status_code >= 400:
            raise ConnectionError(f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ConnectionError("expected a JSON object")
        return data

    async def _download(self, client: httpx.AsyncClient, url: str, ctx: StepContext, headers: Dict[str, str]) -> Any:
        if not self._output:
            raise ValueError(f"http backend '{self.name}' has result_field but no output name")
        if self._allow_private and _origin(url) != _origin(self._url):
            raise ValueError("result URL is not on the configured origin")
        same = _origin(url) == _origin(self._url)
        part, received = ctx.artifacts.open_part(self._output), 0
        async with client.stream("GET", url, headers=headers if same else {}) as resp:
            if resp.status_code != 200:
                raise ConnectionError(f"HTTP {resp.status_code}")
            with open(part, "wb") as fh:
                async for chunk in resp.aiter_bytes(1024 * 1024):
                    received += len(chunk)
                    if received > MAX_RESULT_BYTES:
                        raise ValueError("remote result is too large")
                    await asyncio.to_thread(fh.write, chunk)
        return await ctx.promote(self._output, "ffprobe" if self._output.endswith(".mp4") else "sha256")
