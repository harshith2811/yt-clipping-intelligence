"""
Pytest configuration and environment fixtures for YT Clipping Intelligence.
"""

import os
import tempfile
from pathlib import Path
import pytest

# Server services are constructed during collection, before fixtures run.
# Give those services fresh storage rather than the operator's workspace data.
_test_data_root = Path(tempfile.mkdtemp(prefix="yt-clip-tests-"))
for _variable, _relative in {
    "DATA_DIR": "", "ASSETS_DIR": "assets", "OUTPUT_DIR": "rendered_clips",
    "RENDERED_CLIPS_DIR": "rendered_clips", "CLIPS_DIR": "rendered_clips",
    "DATABASE_PATH": "jobs.db", "DB_PATH": "jobs.db",
    "TRANSCRIPTS_DIR": "transcripts", "HEATMAPS_DIR": "heatmaps",
    "TEMP_DIR": "temp", "RIGHTS_LEDGER_PATH": "rights_ledger.json",
    "AUTOPOST_INBOX": "autopost_inbox",
}.items():
    os.environ[_variable] = str(_test_data_root / _relative)

# Ensure testing execution mode for synthetic test harnesses
os.environ.setdefault("YT_EXECUTION_MODE", "test")
os.environ.setdefault("YT_ALLOW_SYNTHETIC", "1")
os.environ.setdefault("MIN_DISK_FREE_GB", "1.0")


@pytest.fixture(autouse=True)
def run_each_test_in_its_own_folder(tmp_path, monkeypatch):
    """Many library defaults are relative to the working directory
    ("data/jobs.db", "data/handoffs/receipts.json", "data/rights_ledger.json",
    "data/trends_cache.db"). Run every test from its own empty folder so those
    land in a temp tree instead of the operator's real data/. Locate repo files
    from __file__, never from the working directory.

    This is a per-test fixture on purpose: changing directory at import time
    would also move the base for pytest's --ignore options.
    """
    monkeypatch.chdir(tmp_path)
    # Transcription would otherwise ask YouTube for captions of any 11-character ID.
    monkeypatch.setenv("YTC_YOUTUBE_CAPTIONS", "0")


@pytest.fixture(autouse=True)
def enforce_rights_by_default(monkeypatch):
    """Keep local dotenv settings from disabling rights regression checks.

    Tests of the explicit bypass can override this with monkeypatch themselves.
    """
    monkeypatch.setenv("LEGAL_OFFICER", "true")
