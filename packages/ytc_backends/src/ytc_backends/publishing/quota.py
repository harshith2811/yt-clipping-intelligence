"""Platform quota accounting. Check and reservation are one atomic database statement."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger("ytc.publishing.quota")

PLATFORM_DAILY_THRESHOLDS = {
    "youtube": 8000,   # 80% of Google's default 10,000
    "instagram": 50,
    "facebook": 50,
}

YOUTUBE_ACTION_COSTS = {
    "videos.insert": 1600,
    "videos.list": 1,
    "search.list": 100,
    "channels.list": 1,
}


class QuotaExceededError(Exception):
    """Raised when an operation would exceed the platform's daily quota budget."""


def check_and_reserve_quota(db: Any, platform: str, action: str, points: Optional[int] = None) -> int:
    """Reserve points for ``action`` or raise QuotaExceededError."""
    if points is None:
        points = YOUTUBE_ACTION_COSTS.get(action, 1) if platform == "youtube" else 1
    threshold = PLATFORM_DAILY_THRESHOLDS.get(platform, 1000)
    total = db.reserve_quota(platform, points, action, threshold)
    if total is None:
        raise QuotaExceededError(
            f"Operation '{action}' on {platform} requires {points} points and would exceed safe threshold of {threshold}.")
    logger.info("reserved %d quota points for %s on %s (%d/%d)", points, action, platform, total, threshold)
    return points
