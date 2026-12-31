# Working on YT Clipping Intelligence

Notes for anyone changing this code, human or coding agent. Read this before your first change. [README.md](README.md) explains what the product does; [docs/README.md](docs/README.md) indexes the rest.

## Scope

- This repo is the clipper: discovery, transcription, highlight scoring, framing, rendering, QA, the studio and the publish handoff.
- Publishing to social accounts and account sign-in (OAuth) belong to **OmniPost**, a separate project. Here, stop at the handoff (`src/yt_clipping/publisher/`, the publish-intent API in `cloud_api/`).
- The existing rights ledger gates processing. Do not add new rights or copyright checks unless asked.
- The main target is **Windows 11 with a 4 GB NVIDIA GPU and 16 GB RAM**. CI runs on Linux. Keep both working, and verify on Windows first.

## Layout

| Path | Contents |
| :--- | :--- |
| `src/yt_clipping/cli/` | `yt-clip` entry point. `parser.py` defines every command; `commands/` holds the handlers |
| `src/yt_clipping/web/` | FastAPI studio server. `server.py` builds the app (auth middleware, CORS, mounts); `routers/` holds the endpoints; `state.py` holds shared paths, settings and services; `docs.html` and `landing.html` are the pages it serves |
| `src/yt_clipping/orchestration/` | `pipeline.py` (end-to-end run), `job_plan.py` (immutable plan), `stages/`, `compute/` (local or remote render worker), `project_store.py` (clip sidecars), `db.py` (SQLite schema) |
| `src/yt_clipping/{transcription,detection,scoring}/` | Word-level ASR, candidate moments, highlight scoring (signals plus Gemini) |
| `src/yt_clipping/rendering/` | FFmpeg renderer, face tracking and camera paths, captions (`captions.py` presets), b-roll, CTA, fonts |
| `src/yt_clipping/discovery/` | Channel watcher, pinger daemon, trends, heatmaps; `top_trending/` is the 10M+ channel trending feed |
| `src/yt_clipping/{podcast,qa,publisher,mcp}/` | Podcast split screen, render verification, publish handoff, MCP server |
| `src/yt_clipping/supoclip/` | Caption templates, workflow planner and editor used by the studio |
| `frontend/` | Next.js 15 studio. One page with tabs (`src/app/page.tsx`, view state in `src/lib/store`); API client in `src/lib/api/client.ts` |
| `packages/ytc_protocol`, `ytc_edge`, `ytc_backends` | Hybrid wire protocol, edge worker, media backends. `ytc_protocol` is the source of truth for the protocol, over any doc |
| `cloud_api/` | Optional cloud control plane (FastAPI + PostgreSQL). Migrations in `cloud_api/migrations/` |
| `tests/`, `e2e/` | pytest suite (`tests/cloud` needs Docker); Node feature tests against a mock backend |
| `scripts/` | `gen_cli_reference.py` (regenerates the CLI doc) and `verify_spoken_mvp.py` (real end-to-end run on a local video) |

## Setup

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e packages/ytc_protocol -e packages/ytc_edge -e packages/ytc_backends -e .
pip install -r cloud_api/requirements.txt pytest-asyncio fonttools   # needed by the full test suite, as in CI
python -m yt_clipping.scripts.prebake_models     # YuNet, YOLOv8, Whisper into models/ (large download)
copy .env.example .env                            # YOUTUBE_API_KEY, GEMINI_API_KEY
yt-clip doctor
cd frontend; pnpm install
```

If you copy or move the checkout, the editable installs and pnpm links break. Re-run the `pip install -e` line (add `--no-deps --no-build-isolation` to skip downloads) and `pnpm install --frozen-lockfile`.

## Run

```powershell
yt-clip studio --host 127.0.0.1 --port 8000    # backend; plain `yt-clip studio` binds 0.0.0.0 (whole LAN)
cd frontend; pnpm dev                          # http://localhost:3600, proxies /api/v1, /clips, /assets to :8000
yt-clip clip --video-id <ID> --max-clips 3 --layout auto
```

- On Windows, don't use uvicorn `--reload`: after a file change the reloader often never comes back and a stale process keeps serving. Restart the server by hand.
- A render plus a browser can use most of 16 GB RAM, and the studio stalls until the render ends. Time stages on their own before believing a speed regression.
- Without `ENVIRONMENT=production` the studio accepts local requests without a key. In production, every request needs `WEB_STUDIO_API_KEY`, sent as `X-API-Key` or `Authorization: Bearer`.
- `pnpm build` makes a static export (`frontend/out`, used by the Render static site). With `NEXT_SERVER=true` set for **both** the build and `next start`, you get a Next server that keeps the API proxy, as `frontend/Dockerfile` does. In PowerShell: `$env:NEXT_SERVER='true'; pnpm build; pnpm start; Remove-Item Env:NEXT_SERVER`.

## Test

```powershell
python -m pytest -o addopts= tests packages    # what CI runs (Linux, Python 3.11 and 3.12); cloud suites need Docker
python -m pytest                               # faster: pytest.ini skips the cloud and gate suites
cd frontend; pnpm exec tsc --noEmit; pnpm lint; pnpm build
```

- `tests/conftest.py` points `DATA_DIR` and the other data paths at a temp folder, and runs every test from its own empty working folder, so library defaults such as `data/jobs.db` land in temp too. Find repo files from `__file__`, never from the working folder. Never write to the real `data/` from a test, and in server code never build paths from the process's starting folder: use the configured directories (`web/state.py`, `config.py`).
- If `YOUTUBE_API_KEY` is set in your environment, some tests that look offline call the live API.
- Transcription tries YouTube's caption tracks before Whisper, which needs the network. `tests/conftest.py` sets `YTC_YOUTUBE_CAPTIONS=0` so tests stay offline; a test of that path must turn it back on and fake the downloads (see `tests/test_youtube_captions.py`).
- `tests/test_docs_and_layout.py` checks that relative imports resolve (including lazy ones inside functions), that doc links work, and that `docs/CLI_REFERENCE.md` matches the parser.
- For a real render, `yt-clip clip` on a short public video is the quickest end-to-end check. Use `ffprobe` on the output, or `src/yt_clipping/qa/verifier.py`.

## Rules that are easy to break

- **CLI changes:** run `python scripts/gen_cli_reference.py` and commit `docs/CLI_REFERENCE.md`.
- **Database migrations** (`cloud_api/migrations/`): forward-only and checksum-verified. Add a new numbered file; never edit an applied one.
- **Installer lock** (`packages/locks`): regenerate with Python 3.11 on Windows.
- **FFmpeg filter expressions:** FFmpeg 9 rejects expressions about 100 levels deep, and flat sums of about 100 terms, with only "Failed to configure input pad". Build time-based expressions with `rendering/trajectory.piecewise_time_expression`, which groups them.
- **Fonts:** only SIL OFL fonts ship (`data/fonts/`, credited in `FONTS.md`); `tests/test_caption_fonts.py` enforces this. `THEBOLDFONT.ttf` has no licence and must stay git- and docker-ignored.
- **Licences:** this repo is MIT. Don't copy code from AGPL/GPL projects (SupoClip is AGPL-3.0). Re-implement from the idea and credit it in `THIRD_PARTY_NOTICES.md`.
- **Docs hub:** `/docs/<file>` and the docs page serve files from the top of `docs/` only, by file name. A guide meant for the hub must live directly in `docs/` and be linked in `web/docs.html`.
- **Secrets:** never commit `.env`, keys or tokens. The repo is public, so test fixtures must use obviously fake values.
- **Generated output** (`data/`, `models/`, `frontend/out`, `.next`) is git-ignored. Keep it that way.

## Workflow

- Branch from `main`, keep commits focused, open a PR. CI must pass: tests on 3.11 and 3.12, plus the cloud image footprint gate.
- CI runs automatically only for PRs into `main` and pushes to `main`. For a PR stacked on another branch, start it with `gh workflow run ci.yml --ref <branch>`.
- An ubuntu runner occasionally hangs installing apt packages and hits the 15-minute limit before any test runs. Re-run the failed job.
- What is built and verified for the hybrid cloud/edge system is tracked in `docs/hybrid_architecture_v3/PROGRESS.md`. Update it when you finish or verify something there.
