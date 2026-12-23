"""Command Line Interface for YT-Clipper Edge Agent (`ytc-edge` / `python -m ytc_edge`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from uuid import UUID

import httpx

from ytc_protocol.pairing_crypto import encode_public_key, open_sealed, sign_message
from ytc_protocol.worker_protocol import (
    NetworkMode,
    WorkerPairRequest,
    WorkerPairResponse,
)
from .backends.preview_upload import PreviewUploadBackend
from .db import EdgeDatabase
from .doctor import diagnose, get_hardware_profile
from .executor import JobExecutor
from .logging_setup import configure_logging
from .keychain import (
    clear_device_token,
    get_device_token,
    get_or_create_identity,
    set_device_token,
)
from .realtime import RealtimeClient
from .router import BackendRouter
from .sync import SyncLoop
from .vault import export_vault_file, import_vault_file

logger = logging.getLogger("ytc.edge.cli")


def _config_path() -> Path:
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / "YTClipper" / "data" / "edge_config.json"
    return Path.home() / ".config" / "ytclipper" / "edge_config.json"


def _use_bundled_tools() -> None:
    """Put the installer's own ffmpeg on PATH: scheduled tasks do not inherit an interactive shell's PATH."""
    root = _config_path().parent.parent / "bin"
    for directory in sorted(root.glob("ffmpeg*/bin")) if root.is_dir() else []:
        os.environ["PATH"] = f"{directory}{os.pathsep}{os.environ.get('PATH', '')}"


def save_edge_config(cfg: dict) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def load_edge_config() -> dict:
    path = _config_path()
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def cmd_doctor(args: argparse.Namespace) -> None:
    print("=" * 60)
    print(" YT-Clipper Edge Hardware Doctor")
    print("=" * 60)
    res = diagnose(args.api_url)
    recs = res.pop("recommendations", [])
    for k, v in res.items():
        print(f"  {k:20s}: {v}")
    if recs:
        print("\n Actionable Guidance:")
        for r in recs:
            print(f"  * {r}")
    print("=" * 60)


def cmd_pair(args: argparse.Namespace) -> None:
    code = args.code.strip()
    api_url = args.api_url.rstrip("/")

    print(f"Pairing workstation with control plane at {api_url} using code {code}...")
    ed_key, x_key = get_or_create_identity()
    hw = get_hardware_profile()
    # Must match HOSTNAME_PATTERN: ASCII, starting with a letter or digit.
    hostname = re.sub(r"[^A-Za-z0-9._-]", "", platform.node()).lstrip("._-")[:60] or "edge-node"

    now = datetime.now(timezone.utc)
    public_key_b64 = encode_public_key(ed_key.public_key())
    box_public_key_b64 = encode_public_key(x_key.public_key())

    # Build signature
    from ytc_protocol.worker_protocol import build_pair_signing_message
    msg = build_pair_signing_message(
        pairing_code=code,
        public_key=public_key_b64,
        box_public_key=box_public_key_b64,
        hostname=hostname,
        hardware_profile=hw,
        worker_version="3.1.0",
        client_time=now,
    )
    sig_b64 = sign_message(ed_key, msg)

    pair_req = WorkerPairRequest(
        pairing_code=code,
        public_key=public_key_b64,
        box_public_key=box_public_key_b64,
        hostname=hostname,
        hardware_profile=hw,
        worker_version="3.1.0",
        client_time=now,
        signature=sig_b64,
    )

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(f"{api_url}/api/v1/worker/pair", json=pair_req.model_dump(mode="json"))
        if resp.status_code != 201:
            print(f"Pairing failed (HTTP {resp.status_code}): {resp.text}", file=sys.stderr)
            sys.exit(1)

        pair_resp = WorkerPairResponse.model_validate(resp.json())

    # Open sealed token
    try:
        raw_token = open_sealed(
            x_key,
            pair_resp.sealed_device_token,
            associated_data=pair_resp.device_id.bytes,
        )
        token_str = raw_token.decode("ascii")
    except Exception as exc:
        print(f"Failed to decrypt sealed token: {exc}", file=sys.stderr)
        sys.exit(1)

    # Store in Credential Manager
    set_device_token(token_str)
    save_edge_config({
        "device_id": str(pair_resp.device_id),
        "workspace_id": str(pair_resp.workspace_id),
        "api_url": api_url,
        "sync_endpoint": pair_resp.sync_endpoint,
        "profile": pair_resp.assigned_profile.value,
        # No credential is ever written here: the first sync delivers a fresh realtime grant.
    })

    print(f"SUCCESS! Workstation paired as device {pair_resp.device_id} in workspace {pair_resp.workspace_id}.")
    print(f"Profile: {pair_resp.assigned_profile.value}")


def cmd_run(args: argparse.Namespace) -> None:
    cfg = load_edge_config()
    token = get_device_token()
    if not token or not cfg.get("device_id"):
        print("Workstation is not paired. Run `ytc-edge pair --code <PAIR-XXXXXX> --api-url <URL>` first.", file=sys.stderr)
        sys.exit(1)

    device_id = UUID(cfg["device_id"])
    workspace_id = UUID(cfg["workspace_id"])
    api_url = args.api_url or cfg.get("api_url", "http://localhost:8000")

    db = EdgeDatabase()
    router = BackendRouter()
    router.register(PreviewUploadBackend(api_url, token))
    executor = JobExecutor(db, router)
    metered = str(cfg.get("network_mode") or os.getenv("YTC_NETWORK_MODE", "unmetered")).lower() == "metered"

    async def daemon() -> None:
        realtime = RealtimeClient(on_job_wake=lambda: sync_loop.trigger_wake())
        sync_loop = SyncLoop(
            api_url=api_url,
            device_id=device_id,
            worker_token=token,
            db=db,
            router=router,
            executor=executor,
            realtime_client=realtime,
            workspace_id=workspace_id,
            network_mode=NetworkMode.METERED if metered else NetworkMode.UNMETERED,
        )
        # Realtime is an optimisation: whatever happens to it, the sync loop decides when we stop.
        realtime_task = asyncio.create_task(realtime.run())
        try:
            await sync_loop.run()
        except asyncio.CancelledError:
            sync_loop.stop()
            await sync_loop._shutdown()
        finally:
            realtime.stop()
            realtime_task.cancel()
            await asyncio.gather(realtime_task, return_exceptions=True)

    print(f">>> Edge worker daemon running for device {device_id}...")
    try:
        asyncio.run(daemon())
    except KeyboardInterrupt:
        print("\nWorker stopped.")


def cmd_backends(args: argparse.Namespace) -> None:
    router = BackendRouter()
    if args.action == "list":
        caps = router.get_supported_capabilities()
        print("Supported capabilities:")
        for c in caps:
            print(f"  - {c}")
    elif args.action == "probe":
        results = router.probe_all()
        print("Backend probe results:")
        for name, res in results.items():
            status = "HEALTHY" if res.available else "UNAVAILABLE"
            print(f"  [{status}] {name}: {res.capabilities}")


def cmd_status(args: argparse.Namespace) -> None:
    cfg = load_edge_config()
    token = get_device_token()
    print("=" * 60)
    print(" YT-Clipper Edge Node Status")
    print("=" * 60)
    print(f"  Paired          : {bool(token and cfg.get('device_id'))}")
    if cfg.get("device_id"):
        print(f"  Device ID       : {cfg.get('device_id')}")
        print(f"  Workspace ID    : {cfg.get('workspace_id')}")
        print(f"  Profile         : {cfg.get('profile')}")
        print(f"  Control Plane   : {cfg.get('api_url')}")
    db = EdgeDatabase()
    unacked = len(db.fetch_unacked_events(limit=500))
    print(f"  Unacked Outbox  : {unacked} events")
    print("=" * 60)


def cmd_unpair(args: argparse.Namespace) -> None:
    clear_device_token()
    cfg_file = _config_path()
    if cfg_file.is_file():
        cfg_file.unlink()
    print("Workstation has been unpaired.")


def cmd_secret(args: argparse.Namespace) -> None:
    """Store or remove a secret in the OS credential store (never echoed, never logged)."""
    import getpass

    from .keychain import delete_secret, store_secret

    if args.secret_action == "delete":
        delete_secret(args.name)
        print(f"Removed '{args.name}'.")
        return
    value = getpass.getpass(f"Value for '{args.name}': ") if sys.stdin.isatty() else sys.stdin.read()
    if not value.strip():
        print("Refusing to store an empty secret.", file=sys.stderr)
        sys.exit(1)
    store_secret(args.name, value.strip())
    print(f"Stored '{args.name}'.")


def cmd_vault(args: argparse.Namespace) -> None:
    import getpass
    from .keychain import load_secret, store_secret

    if args.vault_action == "export":
        passphrase = getpass.getpass("Enter master passphrase to encrypt vault: ")
        # Load local social tokens from secure keychain
        yt = load_secret("youtube_token")
        ig = load_secret("instagram_token")
        fb = load_secret("facebook_token")

        tokens = {k: v for k, v in [("youtube", yt), ("instagram", ig), ("facebook", fb)] if v}
        if not tokens:
            print("No active social token credentials found in keychain to export.")
            return

        export_vault_file(args.file, tokens, passphrase)
        print(f"Exported {len(tokens)} token entries to encrypted vault {args.file}")
    elif args.vault_action == "import":
        passphrase = getpass.getpass("Enter master passphrase to decrypt vault: ")
        tokens = import_vault_file(args.file, passphrase)
        # Securely persist decrypted tokens into OS Credential Manager
        restored = 0
        for platform, token_val in tokens.items():
            if token_val:
                store_secret(f"{platform}_token", str(token_val))
                restored += 1
                print(f"Restored '{platform}' credentials into secure OS keychain.")
        print(f"Successfully decrypted and restored {restored} token entries from vault.")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="ytc-edge", description="YT-Clipper Edge Daemon")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # doctor
    doc_p = sub.add_parser("doctor", help="Inspect workstation hardware and environment")
    doc_p.add_argument("--api-url", default=None, help="Check reachability of cloud control plane")
    doc_p.add_argument("--auto-configure", action="store_true", help="Auto-configure local paths")
    doc_p.set_defaults(func=cmd_doctor)

    # pair
    pair_p = sub.add_parser("pair", help="Pair node using a single-use code")
    pair_p.add_argument("--code", required=True, help="15-min pairing code (PAIR-XXXXXX)")
    pair_p.add_argument("--api-url", required=True, help="Base URL of cloud control plane")
    pair_p.set_defaults(func=cmd_pair)

    # run
    run_p = sub.add_parser("run", help="Start the worker sync daemon")
    run_p.add_argument("--api-url", default=None, help="Override cloud API URL")
    run_p.set_defaults(func=cmd_run)

    # status
    stat_p = sub.add_parser("status", help="Show current node status and pairing info")
    stat_p.set_defaults(func=cmd_status)

    # backends
    bk_p = sub.add_parser("backends", help="List or probe compute/rendering backends")
    bk_p.add_argument("action", choices=["list", "probe"], help="Action to perform")
    bk_p.set_defaults(func=cmd_backends)

    # unpair
    unp_p = sub.add_parser("unpair", help="Unpair workstation and remove credentials")
    unp_p.set_defaults(func=cmd_unpair)

    # secret
    sec_p = sub.add_parser("secret", help="Store a credential in the OS credential store")
    sec_p.add_argument("secret_action", choices=["set", "delete"])
    sec_p.add_argument("name", help="e.g. youtube_token, instagram_token:<user id>, GEMINI_API_KEY")
    sec_p.set_defaults(func=cmd_secret)

    # vault
    vlt_p = sub.add_parser("vault", help="Export or import encrypted social token vault")
    vlt_sub = vlt_p.add_subparsers(dest="vault_action", required=True)
    exp_p = vlt_sub.add_parser("export", help="Export tokens to encrypted vault file")
    exp_p.add_argument("--file", default="data/social_tokens.vault", help="Target output file path")
    imp_p = vlt_sub.add_parser("import", help="Import tokens from encrypted vault file")
    imp_p.add_argument("--file", required=True, help="Input vault file path")
    vlt_p.set_defaults(func=cmd_vault)

    args = parser.parse_args(argv)
    configure_logging(log_file=_config_path().parent / "edge.log" if args.subcommand == "run" else None)
    _use_bundled_tools()
    args.func(args)


if __name__ == "__main__":
    main()
