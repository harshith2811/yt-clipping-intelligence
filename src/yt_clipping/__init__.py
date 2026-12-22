"""
YouTube Clipping Intelligence Platform - Master Repository.
Rights-aware video discovery, highlight intelligence, verified vertical clipping, and autopost handoff.
"""

__version__ = "1.0.0"

try:
    from .config import AppConfig
    from .cli.master_cli import main, build_parser
except ModuleNotFoundError as _exc:  # pragma: no cover - exercised by the slim cloud image
    # The cloud control-plane image (Dockerfile.cloud) ships only ``yt_clipping.contracts``.
    # Tolerate exactly that layout; any other missing module (e.g. a broken dependency)
    # must still fail loudly.
    if not (_exc.name or "").endswith((".config", ".cli")):
        raise
    __all__ = ["__version__"]
else:
    __all__ = ["__version__", "AppConfig", "main", "build_parser"]
