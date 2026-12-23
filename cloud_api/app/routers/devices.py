"""Human-facing device management endpoints (Supabase-authenticated)."""

from __future__ import annotations

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import PairStartRequest

from ..auth import authenticate_user
from ..deps import enforce, limiters_of, parse_body, pool_of, settings_of
from ..services import pairing

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


@router.post("/pair/start")
async def pair_start(request: Request) -> JSONResponse:
    """Issue a single-use ``PAIR-XXXXXX`` code (15-minute TTL) for a new compute node."""
    settings = settings_of(request)
    user = await authenticate_user(request, settings)
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(PairStartRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        response = await pairing.start_pairing(conn, settings, user, req.workspace_id)
    return JSONResponse(response.model_dump(mode="json"), status_code=201)


@router.get("")
async def list_devices(request: Request) -> JSONResponse:
    """List compute nodes registered to the user's workspaces."""
    settings = settings_of(request)
    user = await authenticate_user(request, settings)
    enforce(limiters_of(request).user, user.principal_key)
    async with pool_of(request).acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT d.id, d.workspace_id, d.hostname, d.label, d.hardware_profile,
                   d.assigned_profile, d.capabilities, d.last_seen_at, d.revoked_at, d.capacity, d.realtime_connected,
                   (d.last_seen_at IS NOT NULL AND d.last_seen_at > now() - interval '2 minutes' AND d.revoked_at IS NULL) AS is_online
            FROM public.devices d
            JOIN public.memberships m ON m.workspace_id = d.workspace_id
            WHERE m.user_id = $1 AND d.revoked_at IS NULL
            ORDER BY d.created_at DESC
            """,
            user.user_id,
        )
    devices = []
    for r in rows:
        # Keys are those of ytc_protocol.HardwareProfile; unknown values stay null, never invented.
        hw = r["hardware_profile"] or {}
        capacity = r["capacity"] or {}
        devices.append({
            "id": str(r["id"]),
            "workspace_id": str(r["workspace_id"]),
            "hostname": r["hostname"],
            "label": r["label"],
            "profile": r["assigned_profile"],
            "capabilities": list(r["capabilities"] or []),
            "lastSeenAt": r["last_seen_at"].isoformat() if r["last_seen_at"] else None,
            "isOnline": bool(r["is_online"]),
            "realtimeConnected": bool(r["realtime_connected"]),
            "cpu": hw.get("cpu"),
            "threads": hw.get("cpu_threads"),
            "ramGb": hw.get("ram_gb"),
            "gpuName": hw.get("gpu_name"),
            "vramMb": hw.get("vram_mb"),
            "encoder": hw.get("encoder_supported"),
            "freeDiskGb": capacity.get("free_disk_gb", hw.get("free_disk_gb")),
        })
    return JSONResponse(devices)


workspaces_router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])


@workspaces_router.get("")
async def list_workspaces(request: Request) -> JSONResponse:
    """Workspaces the caller belongs to, with their role."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    rows = await pool_of(request).fetch(
        """
        SELECT w.id, w.name, m.role FROM public.memberships m
        JOIN public.workspaces w ON w.id = m.workspace_id
        WHERE m.user_id = $1 ORDER BY m.created_at, w.id
        """,
        user.user_id,
    )
    return JSONResponse([{"id": str(r["id"]), "name": r["name"], "role": r["role"]} for r in rows])
