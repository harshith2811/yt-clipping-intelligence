# Documentation

Start with the [project README](../README.md) for what the clipper does and how to run it, and [AGENTS.md](../AGENTS.md) before changing code.

## Core

| Document | What it covers |
| :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Pipeline stages, subsystems, job plans and pluggable compute, storage |
| [CLI_REFERENCE.md](CLI_REFERENCE.md) | Every `yt-clip` command and flag, generated from the parser |
| [mcp.md](mcp.md) | The MCP server: protocol, tools, client setup |
| REST API | Served live by the studio at `/api/docs` (OpenAPI at `/api/openapi.json`) |

## Features

| Document | What it covers |
| :--- | :--- |
| [ACTIVE_SPEAKER_AND_CAPTIONS.md](ACTIVE_SPEAKER_AND_CAPTIONS.md) | Speaker framing and animated captions |
| [PODCAST_ENGINE.md](PODCAST_ENGINE.md) | Podcast split-screen Shorts |
| [VIRALITY_AND_ATTRIBUTION.md](VIRALITY_AND_ATTRIBUTION.md) | Upload polling, early-hour view velocity and creator attribution |
| [MULTI_TENANT_AI_PIPELINE_AND_RESOURCE_GOVERNANCE.md](MULTI_TENANT_AI_PIPELINE_AND_RESOURCE_GOVERNANCE.md) | External AI-video ingest, tenants, quotas, VRAM and CPU governance |
| [BACKEND_PLUGIN_GUIDE.md](BACKEND_PLUGIN_GUIDE.md) | Plugging an external render or compute engine into the job system |

## Integration and operations

| Document | What it covers |
| :--- | :--- |
| [OMNIPOST_INTEGRATION_FLOWS.md](OMNIPOST_INTEGRATION_FLOWS.md) | Handoff to OmniPost: payloads, webhooks, signatures |
| [OMNIPOST_INTELLIGENCE_SPEC.md](OMNIPOST_INTELLIGENCE_SPEC.md) | OmniPost-side spec: pre-publish quality scoring, copilot and MCP (reference for the handoff) |
| [OMNIPOST_INTEGRATION_ARCHITECTURE.md](OMNIPOST_INTEGRATION_ARCHITECTURE.md) | Earlier integration design (November 2026) |
| [PRODUCTION_OPERATIONS_AND_BACKUP.md](PRODUCTION_OPERATIONS_AND_BACKUP.md) | Secrets, health checks, incidents, backup and restore |
| [DEPLOY_RENDER_SUPABASE.md](DEPLOY_RENDER_SUPABASE.md) | Deploying the cloud control plane and studio on Render and Supabase |
| [LAN_TESTING_GUIDE.md](LAN_TESTING_GUIDE.md) | Pairing a second machine as an edge node on your LAN |
| [EDGERELAY.md](EDGERELAY.md) | Product spec for the local-first compute relay |

## Hybrid cloud and edge (V3.1)

[hybrid_architecture_v3/](hybrid_architecture_v3/README.md) is the design spec for the cloud control plane, paired edge workers, previews and publishing (modules 00–13). [PROGRESS.md](hybrid_architecture_v3/PROGRESS.md) is the record of what is actually built and verified, and [DECISIONS_LOG.md](hybrid_architecture_v3/DECISIONS_LOG.md) records decisions made while building.

## Decisions, design and research

- [adr/](adr/): architecture decision records (clean-room core, rights gate, views versus retention, autopost contract)
- [design/PRODUCT_DESIGN_SYSTEM.md](design/PRODUCT_DESIGN_SYSTEM.md): studio visual language; [design/REFERENCE_RESEARCH.md](design/REFERENCE_RESEARCH.md): UI references
- [research/](research/): the October 2026 survey of open-source clipping projects and their licences

Older reports, audits and prompt files were removed in December 2026; they are still in git history.
