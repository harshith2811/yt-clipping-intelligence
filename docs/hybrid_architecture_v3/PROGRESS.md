# Architecture V3.1 progress

Status on 2026-11-24. Nothing below has run against live Supabase, Render, YouTube or Meta.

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
| Studio | `frontend/src/components/{cloud,devices,jobs}`, `frontend/src/lib/cloud` | Supabase sign-in, devices, jobs |

## Verified

- Full suite, nothing ignored, real PostgreSQL 15: 1062 passed, 0 skipped (Python 3.12, Windows). Run `python -m pytest -o addopts= tests packages`. Plain `pytest` skips the cloud and gate suites because of `addopts` in `pytest.ini`.
- Real `SyncLoop` against uvicorn and PostgreSQL, including publishing and preview upload.
- Cloud image: selfcheck passes at 61.9 MB RSS (budget 120 MB).
- Windows installer: run twice in an isolated profile, both exit 0; device seen by the cloud with 21 capabilities; no plaintext device token on disk.
- Edge image on Linux with real ffprobe: gate 3 passes.
- Studio in headless Chrome: sign-in, hardware list, pairing command, job create and cancel (checked in the database), reload.

- Four-layer pipeline split (`src/yt_clipping/orchestration/{job_plan.py,compute,stages}`): `tests/test_modular_regressions.py` covers plan losslessness, output verification, plan-only runs, failure states and the CLI.

## Not verified

- Clean Linux install, Python 3.12: 1056 passed, 1 failed, 5 skipped. The failure was a single-reading speed limit in `test_trajectory_optimizer.py`, since changed to best of three and not rerun there. Python 3.11 was not run.
- `RemoteComputeProvider` against a real worker. No server for its endpoint exists in this repository.
- Live Supabase Auth, Realtime and Storage; Render; YouTube and Meta APIs. Tests use local stand-ins.
- VRAM release on a real Whisper CUDA run.
- Scheduled-task registration (the installer test sets `YTC_INSTALL_SKIP_SERVICE=1`).

## Not built

- Caption fonts in a fresh checkout: `data/fonts` is git-ignored.
- OAuth sign-in for publishing accounts. Store tokens with `ytc-edge secret set`.
- A rights check before ingesting platform URLs.
- Studio screens for approving and resolving publish intents (API only).
