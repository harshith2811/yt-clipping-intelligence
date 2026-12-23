"""Windows Kernel Power State Management (Architecture V3.1).

Locks thread execution state to prevent workstation sleep during heavy renders,
while allowing display sleep to preserve power and laptop thermals.
"""

from __future__ import annotations

import logging
import sys

logger = logging.getLogger("ytc.edge.power")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

_is_windows = sys.platform == "win32"


def acquire_system_power_lock() -> bool:
    """Prevent the OS from sleeping while tasks are running."""
    if _is_windows:
        try:
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            res = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            logger.info("Acquired Windows SetThreadExecutionState power lock (0x%X)", flags)
            return bool(res)
        except Exception as exc:
            logger.warning("Failed to set Windows power lock: %s", exc)
            return False
    logger.debug("System power lock is a no-op on %s", sys.platform)
    return True


def release_system_power_lock() -> bool:
    """Restore normal OS power/sleep management when idle."""
    if _is_windows:
        try:
            import ctypes
            res = ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            logger.info("Released Windows SetThreadExecutionState power lock to normal")
            return bool(res)
        except Exception as exc:
            logger.warning("Failed to release Windows power lock: %s", exc)
            return False
    return True
