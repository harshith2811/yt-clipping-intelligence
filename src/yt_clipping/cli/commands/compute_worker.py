"""
``yt-clip compute-worker``: serve renders for ``--compute remote`` on another machine.
"""

import os
import sys


def cmd_compute_worker(args) -> int:
    from yt_clipping.orchestration.compute.worker_server import KEY_ENV, roots_from_env, serve

    key = os.environ.get(KEY_ENV, "")
    roots = list(getattr(args, "root", None) or []) or roots_from_env()
    host = getattr(args, "host", "127.0.0.1")
    port = getattr(args, "port", 8765)

    if not key:
        print(f"[!] Set {KEY_ENV} to a secret of at least 16 characters; the planner sends it as COMPUTE_REMOTE_KEY.",
              file=sys.stderr)
        return 2
    if not roots:
        print("[!] Give at least one --root: the shared folder that holds sources and outputs on both machines.",
              file=sys.stderr)
        return 2

    print(f"[*] Render worker on http://{host}:{port} serving roots: {', '.join(roots)}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("[*] Listening beyond this machine. The key travels in clear text unless a TLS proxy fronts the worker.")
    try:
        serve(host=host, port=port, api_key=key, roots=roots)
        return 0
    except ValueError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n[*] Render worker stopped.")
        return 0
