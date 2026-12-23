"""
The CLI must not load the web studio (torch, app state) just to parse args.

Importing ``yt_clipping.web`` at CLI import cost ~16 s, so `yt-clip --help`
and `yt-clip rights check` took ~19 s each.
"""

import subprocess
import sys


def _loaded_after(code: str) -> str:
    probe = (
        "import sys\n"
        f"{code}\n"
        "print('LOADED:' + ','.join(m for m in ('torch', 'yt_clipping.web', 'ultralytics') if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    marker = [line for line in out.stdout.splitlines() if line.startswith("LOADED:")]
    assert marker, out.stdout[-800:]
    return marker[-1][len("LOADED:"):]


def test_cli_import_does_not_load_studio_or_torch():
    assert _loaded_after("import yt_clipping.cli.master_cli") == ""


def test_help_does_not_load_studio_or_torch():
    code = (
        "from yt_clipping.cli.master_cli import build_parser\n"
        "try:\n"
        "    build_parser().parse_args(['--help'])\n"
        "except SystemExit:\n"
        "    pass"
    )
    assert _loaded_after(code) == ""


def test_studio_command_still_reaches_the_server(monkeypatch):
    import yt_clipping.web.server as server
    from yt_clipping.cli.commands import studio

    seen = {}
    monkeypatch.setattr(server, "start_server", lambda host, port: seen.update(host=host, port=port))
    args = type("A", (), {"host": "127.0.0.1", "port": 8123})()
    assert studio.cmd_studio(args) == 0
    assert seen == {"host": "127.0.0.1", "port": 8123}
