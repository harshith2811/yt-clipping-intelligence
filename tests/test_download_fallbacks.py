"""A 403 from one YouTube player client must not end the download: other clients are tried."""

import pytest

from src.yt_clipping.ingestion import asset_provider


class _FakeDownloadError(Exception):
    pass


class _FakeYtDlp:
    """Stands in for the yt_dlp module; fails for the clients listed in ``failing``."""

    class utils:
        DownloadError = _FakeDownloadError

    def __init__(self, failing):
        self.failing = failing
        self.calls = []
        outer = self

        class YoutubeDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download):
                clients = (self.opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
                key = tuple(clients) if clients else None
                outer.calls.append(key)
                if key in outer.failing:
                    raise _FakeDownloadError("HTTP Error 403: Forbidden")
                return {"id": "x"}

            def prepare_filename(self, info):
                return "x.mp4"

        self.YoutubeDL = YoutubeDL


def test_default_client_success_needs_one_call():
    fake = _FakeYtDlp(failing=set())
    info, path = asset_provider._download_with_fallbacks(fake, "u", {"format": "best"})
    assert path == "x.mp4" and fake.calls == [None]


def test_403_on_default_client_falls_back_to_the_next_client():
    fake = _FakeYtDlp(failing={None})
    _, path = asset_provider._download_with_fallbacks(fake, "u", {"format": "best"})
    assert path == "x.mp4"
    assert fake.calls == [None, ("tv", "web_safari")]


def test_every_client_failing_raises_the_download_error():
    fake = _FakeYtDlp(failing={None, ("tv", "web_safari"), ("mweb",), ("ios",)})
    with pytest.raises(_FakeDownloadError):
        asset_provider._download_with_fallbacks(fake, "u", {"format": "best"})
    assert len(fake.calls) == 4


def test_fallback_does_not_mutate_the_callers_options():
    fake = _FakeYtDlp(failing={None})
    opts = {"format": "best"}
    asset_provider._download_with_fallbacks(fake, "u", opts)
    assert "extractor_args" not in opts
