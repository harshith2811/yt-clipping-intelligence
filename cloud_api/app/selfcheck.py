"""Build-time footprint gate for the cloud image.

Fails (exit 1) if any media/ML dependency is installed or importable, if an
FFmpeg binary is on PATH, if importing the app pulls a forbidden module into
memory, or if the post-import resident set exceeds the budget.

    python -m cloud_api.app.selfcheck [--rss-budget-mb 120]
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import sys

FORBIDDEN_MODULES = (
    "cv2", "torch", "torchvision", "torchaudio", "tensorflow", "onnxruntime", "numpy", "scipy", "PIL",
    "faster_whisper", "ctranslate2", "whisper", "ultralytics", "moviepy", "av", "ffmpeg", "yt_dlp",
    "mediapipe", "librosa",
)
FORBIDDEN_BINARIES = ("ffmpeg", "ffprobe")


def resident_set_mb() -> float | None:
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except ImportError:
        return None


def run(rss_budget_mb: float) -> list[str]:
    problems: list[str] = []
    for name in FORBIDDEN_MODULES:
        if importlib.util.find_spec(name) is not None:
            problems.append(f"forbidden module installed: {name}")
    for binary in FORBIDDEN_BINARIES:
        if shutil.which(binary):
            problems.append(f"forbidden binary on PATH: {binary}")

    from cloud_api.app.config import Settings
    from cloud_api.app.main import create_app

    create_app(Settings(
        database_url="postgresql://selfcheck@localhost/selfcheck",
        pairing_pepper=b"selfcheck-pepper-not-used-at-runtime!!",
        public_api_base_url="https://selfcheck.invalid",
        environment="production",
    ))
    loaded = sorted(m for m in FORBIDDEN_MODULES if m in sys.modules)
    if loaded:
        problems.append(f"forbidden modules loaded by app import: {', '.join(loaded)}")

    rss = resident_set_mb()
    if rss is not None:
        print(f"post-import RSS: {rss:.1f} MB (budget {rss_budget_mb:.0f} MB)")
        if rss > rss_budget_mb:
            problems.append(f"RSS {rss:.1f} MB exceeds budget {rss_budget_mb:.0f} MB")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cloud image footprint gate")
    parser.add_argument("--rss-budget-mb", type=float, default=120.0)
    args = parser.parse_args(argv)
    problems = run(args.rss_budget_mb)
    for problem in problems:
        print(f"SELFCHECK FAIL: {problem}", file=sys.stderr)
    if not problems:
        print("selfcheck passed: no media/ML dependencies, within memory budget")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
