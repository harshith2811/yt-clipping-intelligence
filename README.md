# YT Clipping Intelligence

Turns long YouTube videos into vertical 9:16 Shorts. It finds the moments worth clipping, frames each shot around the speaker, burns in animated captions and checks every render before handing it to publishing. It is built to run on one Windows PC with a 4 GB GPU (GTX 1650), with an optional cloud control plane for queuing jobs from a phone.

[![CI](https://github.com/harshith2811/yt-clipping-intelligence/actions/workflows/ci.yml/badge.svg)](https://github.com/harshith2811/yt-clipping-intelligence/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

## What it does

- **Finds the moments.** Word-level transcripts (YouTube's own captions, merged with its speech-recognition word timings; faster-whisper when a video has none), YouTube "Most Replayed" heatmaps, hook and story-arc detection, and Gemini scoring rank candidate clips. Each candidate comes with a score card explaining why.
- **Frames every shot.** YuNet face tracking with a smoothed camera path keeps the active speaker centred. Each shot gets its own layout: shots without a face (screenshots, charts, b-roll) switch to the full frame over a blurred backdrop. Other layouts are split screen for two-person podcasts, crop centre and blur background.
- **Captions that look like Shorts.** Word-by-word animated ASS captions in 9 styles (Hormozi, Beast bounce, neon, karaoke and more), rendered by libass with 21 bundled open-licence fonts and safe-zone margins.
- **Polish.** Optional dead-air pruning, b-roll overlays, call-to-action lower thirds, outro cards, loudness levelling and NVENC GPU encoding.
- **Quality gate.** Every render is probed with ffprobe (decodable, H.264/AAC/yuv420p, audio present, 9:16 shape, expected duration, frame rate) before it counts as done.
- **Studio.** A Next.js web app to discover videos, pick and render highlights, trim in the editor, browse projects and queue clips for publishing.
- **Automation.** A channel-watching daemon, a batch queue, an MCP server so AI agents can drive the pipeline, and a remote render worker.

Publishing to social accounts is handled by a separate project (OmniPost) through the publish handoff API.

## Quickstart (Windows or Linux)

You need Python 3.10+ (CI runs 3.11 and 3.12), FFmpeg on `PATH`, Node 20 with pnpm, and optionally an NVIDIA GPU.

```powershell
git clone https://github.com/harshith2811/yt-clipping-intelligence.git
cd yt-clipping-intelligence
python -m venv .venv; .venv\Scripts\Activate.ps1      # Linux: source .venv/bin/activate

pip install -r requirements.txt
pip install -e packages/ytc_protocol -e packages/ytc_edge -e packages/ytc_backends -e .
python -m yt_clipping.scripts.prebake_models          # one-time model download into models/

copy .env.example .env                                 # then set YOUTUBE_API_KEY and GEMINI_API_KEY
yt-clip doctor                                         # checks FFmpeg, GPU, models, folders, quota
```

Run the studio (two terminals):

```powershell
yt-clip studio --host 127.0.0.1 --port 8000            # API and backend
cd frontend; pnpm install; pnpm dev                    # studio UI on http://localhost:3600
```

Or clip straight from the command line:

```powershell
yt-clip rights register --video-id <YOUTUBE_ID> --basis OWNED --owner "<you>"   # once per video
yt-clip clip --video-id <YOUTUBE_ID> --max-clips 3 --layout auto
yt-clip preview --help                                 # score candidates without rendering
```

The rights ledger blocks any video it has no verified record for, so register a video (owned, licensed, Creative Commons or with permission) before clipping it.

Clips land in `data/projects/<title>_<video_id>/clips/` with a poster and a JSON sidecar. Every command is listed in [docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md). Docker setups are in `docker-compose.yml` (studio, UI, daemon, worker, MCP server) and `docker-compose.gpu.yml`.

## How it works

```mermaid
flowchart LR
    A[YouTube URL or file] --> B[Ingest<br/>yt-dlp, probe]
    B --> C[Transcribe<br/>YouTube captions or faster-whisper]
    C --> D[Find candidates<br/>hooks, arcs, heatmap peaks]
    D --> E[Score<br/>signals + Gemini]
    E --> F[Frame<br/>face tracking, per-shot layout]
    F --> G[Render<br/>FFmpeg, libass captions]
    G --> H[QA gate<br/>ffprobe checks]
    H --> I[Project sidecar<br/>studio library]
    I --> J[Publish handoff<br/>OmniPost]
```

Each run is planned as an immutable `JobPlan` and executed stage by stage, locally or on a remote render worker. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Repository map

| Path | What is there |
| :--- | :--- |
| `src/yt_clipping/` | The engine: `cli/`, `web/` (FastAPI server and routers), `orchestration/` (job plans, stages, compute, project store), `transcription/`, `detection/`, `scoring/`, `rendering/`, `qa/`, `discovery/`, `podcast/`, `publisher/`, `mcp/` |
| `frontend/` | Next.js 15 studio (React 19, Tailwind, zustand) |
| `packages/` | Shared wire protocol (`ytc_protocol`), edge worker (`ytc_edge`), media backends (`ytc_backends`), locked installer deps |
| `cloud_api/` | Optional hybrid cloud control plane (FastAPI + PostgreSQL/Supabase) |
| `tests/` | Python test suite; `tests/cloud` needs Docker for PostgreSQL |
| `e2e/` | Node end-to-end feature tests against a mock backend |
| `docs/` | Architecture, guides and specs: start at [docs/README.md](docs/README.md) |
| `data/` | Runtime data (git-ignored except the bundled fonts) |
| `models/` | Downloaded model weights (git-ignored) |

## Testing

```powershell
pip install -r cloud_api/requirements.txt pytest-asyncio fonttools   # once, as in CI
python -m pytest -o addopts= tests packages      # everything CI runs; cloud tests need Docker
python -m pytest                                 # quick run: skips the cloud and gate suites
cd frontend; pnpm exec tsc --noEmit; pnpm lint
```

## Documentation

- [docs/README.md](docs/README.md): index of all documents
- [AGENTS.md](AGENTS.md): working notes for contributors and coding agents (setup, conventions, traps)
- [docs/hybrid_architecture_v3/PROGRESS.md](docs/hybrid_architecture_v3/PROGRESS.md): what is built and verified

## License

MIT, see [LICENSE](LICENSE). Bundled fonts are SIL OFL 1.1 ([data/fonts/FONTS.md](data/fonts/FONTS.md)); other third-party code and models are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Only clip videos you have the rights to use.
