"""Uploads 720p micro-proxies and posters: grant -> PUT to storage -> complete.

Only verified proxies within the contract's size and dimension caps can be uploaded; the
full-resolution master never leaves the workstation (Invariant 10).
"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any, Dict, Optional, Type

import httpx
from pydantic import BaseModel, Field

from ytc_protocol.job_spec import StepSpec
from ytc_protocol.worker_protocol import (
    CLIP_ID_PATTERN,
    IDEMPOTENCY_HEADER,
    WORKER_TOKEN_HEADER,
    PreviewCompleteRequest,
    PreviewGrantRequest,
    PreviewGrantResponse,
    PreviewKind,
)

from ..backend_api import Backend, ProbeResult, StepContext, StepResult
from ..files import sha256_file
from ..media import probe_media, verify_video


class PreviewInputs(BaseModel):
    clip_id: str = Field(pattern=CLIP_ID_PATTERN)
    proxy_path: str
    poster_path: Optional[str] = None


class PreviewUploadBackend(Backend):
    """Capability ``preview.upload``. Registered by the daemon, which owns the device credential."""

    name = "preview_upload"

    def __init__(self, api_url: str, worker_token: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._api = api_url.rstrip("/") + "/api/v1/worker"
        self._token = worker_token
        self._transport = transport

    def probe(self) -> ProbeResult:
        return ProbeResult(self.name, True, ["preview.upload"])

    def input_model(self, capability: str) -> Type[BaseModel]:
        return PreviewInputs

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = PreviewInputs.model_validate(step.inputs)
        proxy = ctx.resolve_input(inputs.proxy_path)
        outputs: Dict[str, Any] = {}
        try:
            async with httpx.AsyncClient(timeout=120.0, transport=self._transport, trust_env=False) as client:
                info = await asyncio.to_thread(verify_video, proxy)
                outputs["video_preview_id"] = await self._upload(client, ctx, inputs.clip_id, PreviewKind.VIDEO, proxy,
                                                                 "video/mp4", info.width, info.height, info.duration_s)
                if inputs.poster_path:
                    poster = ctx.resolve_input(inputs.poster_path)
                    size = await asyncio.to_thread(probe_media, poster)
                    outputs["poster_preview_id"] = await self._upload(client, ctx, inputs.clip_id, PreviewKind.POSTER, poster,
                                                                      "image/webp", size.width, size.height, None)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            return StepResult(step.id, "failed", error=f"preview upload refused (HTTP {status})",
                              error_code="PREVIEW_UPLOAD_FAILED", retryable=status >= 500 or status == 429)
        except httpx.HTTPError as exc:
            return StepResult(step.id, "failed", error=f"preview upload failed: {type(exc).__name__}",
                              error_code="PREVIEW_UPLOAD_FAILED")
        return StepResult(step.id, "completed", outputs)

    async def _upload(self, client: httpx.AsyncClient, ctx: StepContext, clip_id: str, kind: PreviewKind, path: Path,
                      content_type: Any, width: int, height: int, duration: Optional[float]) -> str:
        sha = await asyncio.to_thread(sha256_file, path)
        content = await asyncio.to_thread(path.read_bytes)
        request = PreviewGrantRequest(job_id=ctx.job_id, fence=ctx.fence, clip_id=clip_id, kind=kind,
                                      content_type=content_type, byte_size=len(content), width=width, height=height,
                                      duration_s=duration, sha256=sha)
        auth = {WORKER_TOKEN_HEADER: self._token}
        resp = await client.post(f"{self._api}/preview-grant", json=request.model_dump(mode="json"),
                                 headers={**auth, IDEMPOTENCY_HEADER: f"prev-{secrets.token_hex(16)}"})
        resp.raise_for_status()
        grant = PreviewGrantResponse.model_validate(resp.json())
        # The device token is for our API only; the signed URL carries its own authorisation.
        (await client.put(grant.upload_url, content=content, headers=grant.upload_headers)).raise_for_status()
        done = PreviewCompleteRequest(job_id=ctx.job_id, fence=ctx.fence, clip_id=clip_id, kind=kind, sha256=sha,
                                      byte_size=len(content), preview_id=grant.preview_id)
        (await client.post(f"{self._api}/preview-complete", json=done.model_dump(mode="json"), headers=auth)).raise_for_status()
        return str(grant.preview_id)
