# Architecture V3.1 progress

Status on 2026-12-22. Nothing below has run against live Supabase, Render, YouTube or Meta.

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

## Verified

- GitHub Actions on PR #1, Linux, Python 3.11 and 3.12: 1058 passed, 0 failed, 5 skipped each (Windows-installer test and tests that need sample media or YOLO weights). Cloud image gate passes.
- Render worker: the real `RemoteComputeProvider` and `RenderStage` against the worker under uvicorn, including a real FFmpeg render checked with ffprobe; key, path confinement, busy and malformed-plan refusals (`tests/test_compute_worker.py`).
- Publish review: list, reject, preview signing and approve-from-queue against real PostgreSQL (`tests/cloud/test_cloud_review_queue.py`). The built Studio in headless Chrome against the real cloud API, with stand-ins for Supabase Auth and Storage: sign-in, queue, preview playback of a real MP4, approval gated on the confirmation box, creating a request from a rendered clip, resolving an unknown outcome, filters, no overflow at 390 px, no console errors; the database showed `APPROVED` and `PUBLISHED` with the right hash and post ID.
- Full suite, nothing ignored, real PostgreSQL 15: 1092 passed, 0 failed, 0 skipped (Python 3.12, Windows, 2026-12-22, branch `feature/render-worker-and-review`). Run `python -m pytest -o addopts= tests packages`. Plain `pytest` skips the cloud and gate suites because of `addopts` in `pytest.ini`.
- Real `SyncLoop` against uvicorn and PostgreSQL, including publishing and preview upload.
- Cloud image: selfcheck passes at 61.9 MB RSS (budget 120 MB).
- Windows installer: run twice in an isolated profile, both exit 0; device seen by the cloud with 21 capabilities; no plaintext device token on disk.
- Edge image on Linux with real ffprobe: gate 3 passes.
- Studio in headless Chrome: sign-in, hardware list, pairing command, job create and cancel (checked in the database), reload.

- Four-layer pipeline split (`src/yt_clipping/orchestration/{job_plan.py,compute,stages}`): `tests/test_modular_regressions.py` covers plan losslessness, output verification, plan-only runs, failure states and the CLI.

## Not verified

- The render worker across two real machines with shared storage (tested on one machine only).
- Live Supabase Auth, Realtime and Storage; Render; YouTube and Meta APIs. Tests use local stand-ins.
- VRAM release on a real Whisper CUDA run.
- Scheduled-task registration (the installer test sets `YTC_INSTALL_SKIP_SERVICE=1`).

## Not built

- Caption fonts in a fresh checkout: `data/fonts` is git-ignored. Without them libass falls back to a system font: on Windows `THEBOLDFONT` became Arial Bold and the caption still rendered (checked 2026-12-22); on Linux it is whatever fontconfig picks (not checked). 21 of the 22 fonts are SIL OFL; `THEBOLDFONT.ttf` (used by four SupoClip templates) has no licence in the file and is marked "free version".
- OAuth sign-in for publishing accounts. Store tokens with `ytc-edge secret set`.
- A rights check before ingesting platform URLs.
