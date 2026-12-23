"""
Render worker: the server side of ``RemoteComputeProvider``.

Run it on the machine that should do the rendering:

    yt-clip compute-worker --root D:/shared/clips --port 8765

and point the planning machine at it with ``COMPUTE_REMOTE_URL`` and ``COMPUTE_REMOTE_KEY``.

Both machines must see the plan's source file and output folder at the same path (shared
storage). The worker refuses any plan whose paths fall outside the ``--root`` folders, so a
key holder cannot read or write elsewhere on the worker. One render runs at a time; a second
request while one is running gets HTTP 503 and the caller may retry.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading

import anyio
from typing import Callable, Iterable, List, Optional, Sequence

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..job_plan import JobPlan
from .base import ComputeProvider
from .local import LocalComputeProvider

logger = logging.getLogger(__name__)

KEY_ENV = "COMPUTE_WORKER_KEY"
ROOTS_ENV = "COMPUTE_WORKER_ROOTS"
# A plan carries its transcript and candidate snapshots; long podcasts reach a few megabytes.
MAX_PLAN_BYTES = 16 * 1024 * 1024


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def path_within(path: str, roots: Sequence[str]) -> bool:
    """True if ``path``, with symlinks resolved, is one of ``roots`` or sits under one."""
    if not path:
        return False
    target = _real(path)
    for root in roots:
        base = _real(root)
        try:
            if os.path.commonpath([target, base]) == base:
                return True
        except ValueError:  # different drives on Windows
            continue
    return False


def roots_from_env() -> List[str]:
    raw = os.environ.get(ROOTS_ENV, "")
    return [p for p in raw.split(os.pathsep) if p.strip()]


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"success": False, "error_code": code, "error_message": message}, status_code=status)


def create_app(
    api_key: str,
    roots: Iterable[str],
    provider_factory: Optional[Callable[[], ComputeProvider]] = None,
) -> FastAPI:
    """Build the worker app. ``api_key`` and at least one root are required."""
    if not api_key or len(api_key) < 16:
        raise ValueError(f"A worker key of at least 16 characters is required (set {KEY_ENV}).")
    root_list = [os.path.abspath(r) for r in roots if r]
    if not root_list:
        raise ValueError(f"At least one shared-storage root is required (--root or {ROOTS_ENV}).")
    for r in root_list:
        if not os.path.isdir(r):
            raise ValueError(f"Shared-storage root does not exist: {r}")

    provider: ComputeProvider = (provider_factory or LocalComputeProvider)()
    render_lock = threading.Lock()
    expected = api_key.encode("utf-8")

    app = FastAPI(title="yt-clipping render worker", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.roots = root_list
    app.state.provider = provider

    def authorized(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        return hmac.compare_digest(token.strip().encode("utf-8"), expected)

    @app.get("/health")
    def health(request: Request) -> JSONResponse:
        if not authorized(request):
            return _error(401, "UNAUTHORIZED", "Missing or wrong worker key")
        status = provider.probe_health()
        body = status.to_dict()
        body["busy"] = render_lock.locked()
        return JSONResponse(body, status_code=200 if status.available else 503)

    @app.post("/api/v1/compute/render")
    async def render(request: Request) -> JSONResponse:
        if not authorized(request):
            return _error(401, "UNAUTHORIZED", "Missing or wrong worker key")

        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_PLAN_BYTES:
            return _error(413, "PLAN_TOO_LARGE", f"Plan exceeds {MAX_PLAN_BYTES} bytes")
        raw = await request.body()
        if len(raw) > MAX_PLAN_BYTES:
            return _error(413, "PLAN_TOO_LARGE", f"Plan exceeds {MAX_PLAN_BYTES} bytes")

        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the plan must be a JSON object")
            plan = JobPlan.from_dict(data)
        except (ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError) as exc:
            return _error(400, "INVALID_PLAN", f"Could not read the job plan: {exc}")

        source = plan.source.source_path
        out_dir = plan.output.output_dir
        if not source or not path_within(source, root_list):
            return _error(403, "PATH_OUTSIDE_ROOTS", "The plan's source file is outside the worker's shared storage")
        if not out_dir or not path_within(out_dir, root_list):
            return _error(403, "PATH_OUTSIDE_ROOTS", "The plan's output folder is outside the worker's shared storage")
        if not os.path.isfile(source):
            return _error(404, "SOURCE_NOT_FOUND", "The plan's source file does not exist on the worker")

        if not render_lock.acquire(blocking=False):
            return _error(503, "WORKER_BUSY", "A render is already running on this worker; retry later")
        try:
            result = await anyio.to_thread.run_sync(provider.execute_render, plan)
        finally:
            render_lock.release()

        # Never report a file the caller could not reach: the renderer chooses the name.
        if result.success and not path_within(result.output_path, root_list):
            logger.error("[worker] renderer wrote outside the shared roots: %s", result.output_path)
            return _error(500, "OUTPUT_OUTSIDE_ROOTS", "The renderer wrote outside the worker's shared storage")

        body = result.to_dict()
        body["provider_name"] = "remote"
        body.setdefault("telemetry", {})["worker_provider"] = result.provider_name
        # 200 either way: the render ran, and ``success`` carries its outcome.
        return JSONResponse(json.loads(json.dumps(body, default=str)))

    return app


def serve(host: str, port: int, api_key: str, roots: Sequence[str]) -> None:
    import uvicorn

    app = create_app(api_key=api_key, roots=roots)
    uvicorn.run(app, host=host, port=port, log_level="info")
