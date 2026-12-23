# Architecture V3.1 progress

Status on 2026-12-23. PR #1 and PR #2 are merged into `main`. Nothing below has run against live Supabase, Render, YouTube or Meta.

## Built

| Area | Where | Notes |
|---|---|---|
| Wire protocol, crypto | `packages/ytc_protocol` | Re-exported by shims in `src/yt_clipping/contracts/` |
| Cloud API | `cloud_api/`, `Dockerfile.cloud` | Endpoints in `cloud_api/README.md` |
| Database | `cloud_api/migrations/001`–`005` | Forward-only and checksum-verified. Add a new file; never edit an applied one |
| Edge worker | `packages/ytc_edge` | Generic executor, SQLite outbox, SSRF firewall, process-tree control |
| Media, vision, ASR, publishing | `packages/ytc_backends` | YuNet weights ship in the wheel |
| Windows installer | `/join/{code}`, `packages/locks` | Hash-pinned; regenerate the lock with Python 3.11 on Windows |
| Linux edge node | `docker/edge_node` | |
| Studio | `frontend/src/components/{cloud,devices,jobs,review}`, `frontend/src/lib/cloud` | Supabase sign-in, devices, jobs, publish review |
| Render worker | `src/yt_clipping/orchestration/compute/worker_server.py` | `yt-clip compute-worker`, the server for `--compute remote` |
| Per-shot layout | `src/yt_clipping/rendering/face_tracker.py`, `renderer.py` | In `active_speaker` and `auto` clips, shots with no face or person (screenshots, charts, b-roll) show the full frame over a blurred backdrop. Turn off with `--no-adaptive-layout`. `--layout auto` works on `run` and `clip`. |

## Verified

- GitHub Actions on `main` after both merges (d77e6a2), Linux, Python 3.11 and 3.12: 1092 passed, 0 failed, 5 skipped each (Windows-installer test and tests that need sample media or YOLO weights). Cloud image gate passes.
- Render worker: the real `RemoteComputeProvider` and `RenderStage` against the worker under uvicorn, including a real FFmpeg render checked with ffprobe; key, path confinement, busy and malformed-plan refusals (`tests/test_compute_worker.py`).
- Publish review: list, reject, preview signing and approve-from-queue against real PostgreSQL (`tests/cloud/test_cloud_review_queue.py`). The built Studio in headless Chrome against the real cloud API, with stand-ins for Supabase Auth and Storage: sign-in, queue, preview playback of a real MP4, approval gated on the confirmation box, creating a request from a rendered clip, resolving an unknown outcome, filters, no overflow at 390 px, no console errors; the database showed `APPROVED` and `PUBLISHED` with the right hash and post ID.
- Full suite, nothing ignored, real PostgreSQL 15: 1130 passed, 0 failed, 0 skipped (Python 3.12, Windows, 2026-12-23, branch `feature/per-shot-layout`). Run `python -m pytest -o addopts= tests packages`. Plain `pytest` skips the cloud and gate suites because of `addopts` in `pytest.ini`.
- Real clipping run on a 5-minute 1080p fast-cut video (`yt-clip clip --max-clips 3 --layout active_speaker`): 3 clips, 1080×1920 with audio and captions, 3 min 23 s on this PC (GTX 1650, CPU encode). Face analysis is the slowest stage. `yt-clip --help` takes 1.4 s.
- Real `SyncLoop` against uvicorn and PostgreSQL, including publishing and preview upload.
- Cloud image: selfcheck passes at 61.9 MB RSS (budget 120 MB).
- Windows installer: run twice in an isolated profile, both exit 0; device seen by the cloud with 21 capabilities; no plaintext device token on disk.
- Edge image on Linux with real ffprobe: gate 3 passes.
- Studio in headless Chrome: sign-in, hardware list, pairing command, job create and cancel (checked in the database), reload.

- Caption fonts: 21 SIL OFL fonts ship in `data/fonts` with `OFL.txt` and `FONTS.md`. The SupoClip templates that used the unlicensed `THEBOLDFONT` now use Anton; `tests/test_caption_fonts.py` checks every template font ships, every shipped font is OFL and credited, and that libass selects it.
- Four-layer pipeline split (`src/yt_clipping/orchestration/{job_plan.py,compute,stages}`): `tests/test_modular_regressions.py` covers plan losslessness, output verification, plan-only runs, failure states and the CLI.

## Not verified

- The render worker across two real machines with shared storage (tested on one machine only).
- Live Supabase Auth, Realtime and Storage; Render; YouTube and Meta APIs. Tests use local stand-ins.
- VRAM release on a real Whisper CUDA run.
- Scheduled-task registration (the installer test sets `YTC_INSTALL_SKIP_SERVICE=1`).

## Not built

- Publishing-account sign-in. This belongs to OmniPost, a separate project that will connect through the publish-intent API.
- Rights checks before ingesting platform URLs are the operator's call and out of scope here. The existing `rights` ledger still gates processing.
