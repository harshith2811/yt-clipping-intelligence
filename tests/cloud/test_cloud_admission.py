"""Admission layer, redaction, config fail-closed behaviour, and cloud footprint isolation."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from cloud_api.app.config import ConfigurationError, Settings
from cloud_api.app.logging_setup import RedactingFormatter, redact
from cloud_api.app.ratelimit import TokenBucketLimiter
from cloud_api.app.selfcheck import FORBIDDEN_MODULES
from ytc_cloud_testkit import pair_worker

REPO = Path(__file__).resolve().parents[2]


def test_oversized_bodies_are_rejected_before_parsing(client, world):
    worker = pair_worker(client, world)
    big = json.dumps({"pad": "x" * (70 * 1024)})
    resp = client.post("/api/v1/worker/pair", content=big, headers={"Content-Type": "application/json"})
    assert resp.status_code == 413 and resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    # The sync endpoint allows up to 256 KiB, but not more.
    huge = json.dumps({"pad": "x" * (300 * 1024)})
    resp = client.post("/api/v1/worker/sync", content=huge,
                       headers={**worker.headers(), "Content-Type": "application/json"})
    assert resp.status_code == 413


def test_non_json_bodies_are_rejected(client):
    resp = client.post("/api/v1/worker/pair", content=b"--boundary\r\n", headers={"Content-Type": "multipart/form-data"})
    assert resp.status_code == 415


def test_security_headers_and_request_id(client):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200 and resp.json()["status"] == "ok"
    for header in ("x-content-type-options", "x-frame-options", "cache-control", "x-request-id",
                   "strict-transport-security"):
        assert header in resp.headers
    assert client.get("/api/v1/health/ready").json() == {"status": "ready", "database": "ok"}


def test_sync_is_rate_limited_per_device(client, world):
    worker = pair_worker(client, world)
    client.app.state.limiters.device_sync = TokenBucketLimiter(5, 12 / 60)
    statuses = [client.post("/api/v1/worker/sync", json=worker.sync_body(), headers=worker.headers()).status_code
                for _ in range(6)]
    assert statuses == [200] * 5 + [429]


def test_token_bucket_refills():
    now = [0.0]
    bucket = TokenBucketLimiter(2, 1.0, clock=lambda: now[0])
    assert bucket.try_acquire("k")[0] and bucket.try_acquire("k")[0]
    allowed, retry = bucket.try_acquire("k")
    assert not allowed and retry == pytest.approx(1.0)
    now[0] += 1.0
    assert bucket.try_acquire("k")[0]


@pytest.mark.parametrize(
    "secret",
    [
        "ytw1.0123456789abcdef0123456789abcdef.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl",
        "PAIR-ABCDEF",
    ],
)
def test_redaction_scrubs_secrets(secret):
    assert secret not in redact(f"value={secret} trailing")


def test_redaction_scrubs_headers_and_signed_urls():
    line = redact("Authorization: Bearer abc.def.ghi X-Worker-Token: ytw1.x apikey=svc-key "
                  "https://x.supabase.co/storage/v1/object/upload/sign/p/a.mp4?token=SIGNED&x=1")
    for leaked in ("abc.def.ghi", "svc-key", "SIGNED"):
        assert leaked not in line


def test_redacting_formatter_covers_tracebacks():
    formatter = RedactingFormatter("%(message)s")
    try:
        raise RuntimeError("boom with Bearer sk-live-0123456789")
    except RuntimeError:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    assert "sk-live-0123456789" not in formatter.format(record)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "missing required"),
        ({"DATABASE_URL": "postgresql://x", "PAIRING_CODE_PEPPER": "short", "PUBLIC_API_BASE_URL": "https://a"},
         "at least 32 bytes"),
        ({"DATABASE_URL": "postgresql://x", "PAIRING_CODE_PEPPER": "p" * 40, "PUBLIC_API_BASE_URL": "http://a"},
         "https in production"),
        ({"DATABASE_URL": "postgresql://x", "PAIRING_CODE_PEPPER": "p" * 40, "PUBLIC_API_BASE_URL": "https://a",
          "CORS_ALLOWED_ORIGINS": "*"}, "explicit origins"),
    ],
)
def test_configuration_fails_closed(env, message):
    with pytest.raises(ConfigurationError, match=message):
        Settings.from_env(env)


def test_configuration_parses_full_env():
    settings = Settings.from_env({
        "DATABASE_URL": "postgresql://x", "PAIRING_CODE_PEPPER": "p" * 40, "PUBLIC_API_BASE_URL": "https://api.x/",
        "SUPABASE_URL": "https://proj.supabase.co", "SUPABASE_JWT_SECRET": "s" * 40, "SUPABASE_ANON_KEY": "anon",
        "SUPABASE_SERVICE_ROLE_KEY": "svc", "CORS_ALLOWED_ORIGINS": "https://studio.x, https://m.x/",
        "TRUSTED_PROXY_HOPS": "1",
    })
    assert settings.public_api_base_url == "https://api.x"
    assert settings.cors_allowed_origins == ("https://studio.x", "https://m.x")
    assert settings.storage_configured and settings.realtime_configured
    assert "svc" not in repr(settings) and "s" * 40 not in repr(settings)


def test_cloud_image_layout_imports_no_media_or_ml_modules(tmp_path):
    """Reproduce Dockerfile.cloud's file layout and prove the app runs without the edge stack."""
    import os
    import shutil

    image = tmp_path / "app"
    shutil.copytree(REPO / "cloud_api", image / "cloud_api", ignore=shutil.ignore_patterns("__pycache__"))
    (image / "src" / "yt_clipping").mkdir(parents=True)
    shutil.copy2(REPO / "src" / "yt_clipping" / "__init__.py", image / "src" / "yt_clipping" / "__init__.py")
    shutil.copytree(REPO / "src" / "yt_clipping" / "contracts", image / "src" / "yt_clipping" / "contracts",
                    ignore=shutil.ignore_patterns("__pycache__"))

    script = (
        "import sys, cloud_api.app.main, cloud_api.app.selfcheck as s;"
        "import yt_clipping.contracts.worker_protocol, yt_clipping.contracts.pairing_crypto;"
        "import yt_clipping;"
        "assert cloud_api.app.main.__file__.startswith(sys.argv[1]), cloud_api.app.main.__file__;"
        "assert yt_clipping.__file__.startswith(sys.argv[1]), yt_clipping.__file__;"
        "print(','.join(sorted(m for m in s.FORBIDDEN_MODULES if m in sys.modules)))"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["PYTHONPATH"] = os.pathsep.join([str(image / "src"), str(image)])
    out = subprocess.run([sys.executable, "-c", script, str(image)],
                         cwd=image, capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "", f"forbidden modules loaded: {out.stdout}"
    assert "numpy" in FORBIDDEN_MODULES and "cv2" in FORBIDDEN_MODULES


def test_slim_package_init_still_fails_loudly_on_real_import_errors(tmp_path):
    """The slim-layout tolerance must not mask a genuinely broken dependency."""
    import os

    pkg = tmp_path / "yt_clipping"
    (pkg / "cli").mkdir(parents=True)
    (pkg / "__init__.py").write_text((REPO / "src" / "yt_clipping" / "__init__.py").read_text())
    (pkg / "config.py").write_text("AppConfig = object\n")
    (pkg / "cli" / "__init__.py").write_text("")
    (pkg / "cli" / "master_cli.py").write_text("import definitely_not_installed_ytc\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(tmp_path)
    out = subprocess.run([sys.executable, "-c", "import yt_clipping"], cwd=tmp_path, capture_output=True,
                         text=True, env=env)
    assert out.returncode != 0 and "definitely_not_installed_ytc" in out.stderr
