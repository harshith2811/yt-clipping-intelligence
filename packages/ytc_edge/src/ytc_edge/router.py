"""Backend Plugin Router and Discovery Engine (Architecture V3.1, §5.4).

Loads built-in plugins, discovers Python entry-points (`ytc_edge.backends`), and
parses zero-code declarations from the operator's `backends.toml`. Probe results are
cached: probing encodes test clips and must never run on every sync.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import tomllib
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Dict, List, Optional

from ytc_protocol.job_spec import StepSpec

from .backend_api import Backend, ProbeResult
from .backends.command import CommandBackend
from .backends.http import HttpBackend
from .backends.llm_select import LLMSelectBackend

logger = logging.getLogger("ytc.edge.router")

PROBE_TTL_S = 600.0


def get_default_config_path() -> Path:
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / "YTClipper" / "backends.toml"
    return Path.home() / ".config" / "ytclipper" / "backends.toml"


class BackendRouter:
    """Manages backend registration, health probes, and capability routing."""

    def __init__(self, config_path: Optional[Path | str] = None, probe_ttl_s: float = PROBE_TTL_S) -> None:
        self.config_path = Path(config_path) if config_path else get_default_config_path()
        self._backends: Dict[str, Backend] = {}
        self._probes: Dict[str, ProbeResult] = {}
        self._probed_at: Optional[float] = None
        self._ttl = probe_ttl_s
        self._lock = threading.RLock()

        self.register(LLMSelectBackend())
        # Operator configuration first, so it wins over built-ins for the same capability.
        self._load_toml_config()
        self._discover_entry_points()

    def register(self, backend: Backend) -> None:
        """Register a backend instance."""
        with self._lock:
            self._backends[backend.name] = backend
            self._probed_at = None
        logger.debug("Registered backend '%s'", backend.name)

    def _discover_entry_points(self) -> None:
        for ep in entry_points(group="ytc_edge.backends"):
            try:
                loaded = ep.load()
                backend = loaded() if isinstance(loaded, type) else loaded
            except Exception as exc:  # noqa: BLE001 - one broken plugin must not stop the node
                logger.warning("Failed to load backend entry point '%s': %s", ep.name, exc)
                continue
            if isinstance(backend, Backend):
                self.register(backend)

    def _load_toml_config(self) -> None:
        """Parse zero-code backends. A broken entry disables itself, not its neighbours."""
        if not self.config_path.is_file():
            return
        try:
            data = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            logger.error("backends config %s is not valid TOML: %s", self.config_path, exc)
            return
        backends: Dict[str, Any] = data.get("backends", {})
        for name, cfg in backends.get("command", {}).items():
            self._try_register(name, lambda: CommandBackend(
                name=name, capabilities=cfg.get("capabilities", []), argv_template=cfg.get("argv", []),
                probe_cmd=cfg.get("probe_cmd"), outputs=cfg.get("outputs")))
        for name, cfg in backends.get("http", {}).items():
            options = {k: cfg[k] for k in ("allow_private", "auth_secret", "poll_url", "id_field", "status_field",
                                           "result_field", "output", "poll_interval_s") if k in cfg}
            self._try_register(name, lambda: HttpBackend(
                name=name, capabilities=cfg.get("capabilities", []), base_url=cfg.get("url", ""), **options))

    def _try_register(self, name: str, build: Any) -> None:
        try:
            self.register(build())
        except (ValueError, TypeError) as exc:
            logger.error("ignoring backend '%s' in %s: %s", name, self.config_path, exc)

    def probe_all(self) -> Dict[str, ProbeResult]:
        """Probe every backend now and refresh the routing table."""
        with self._lock:
            results: Dict[str, ProbeResult] = {}
            for name, backend in self._backends.items():
                try:
                    results[name] = backend.probe()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Probe failed for backend '%s': %s", name, exc)
                    results[name] = ProbeResult(name, False, [], {"error": str(exc)})
            self._probes = results
            self._probed_at = time.monotonic()
            return dict(results)

    def _current(self) -> Dict[str, ProbeResult]:
        with self._lock:
            if self._probed_at is None or time.monotonic() - self._probed_at > self._ttl:
                self.probe_all()
            return self._probes

    def get_supported_capabilities(self) -> List[str]:
        """Sorted capabilities of all healthy backends (cached)."""
        return sorted({cap for probe in self._current().values() if probe.available for cap in probe.capabilities})

    def _healthy(self, name: str, capability: str) -> bool:
        probe = self._current().get(name)
        return bool(probe and probe.available and capability in probe.capabilities)

    def resolve(self, step: StepSpec) -> Backend:
        """Resolve the first healthy backend providing the step's capability (or the pinned one)."""
        if step.backend:
            if step.backend not in self._backends:
                raise ValueError(f"Pinned backend '{step.backend}' is not registered")
            if not self._healthy(step.backend, step.capability):
                raise RuntimeError(f"Pinned backend '{step.backend}' cannot provide '{step.capability}'")
            return self._backends[step.backend]
        for attempt in range(2):
            for name, backend in self._backends.items():
                if self._healthy(name, step.capability):
                    return backend
            if attempt == 0:
                self.probe_all()  # hardware or tools may have come back
        raise RuntimeError(f"No healthy backend available providing capability '{step.capability}'")
