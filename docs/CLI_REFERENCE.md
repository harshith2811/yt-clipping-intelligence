# `yt-clip` command reference

Generated from the argument parser by `scripts/gen_cli_reference.py`. Do not edit by hand.
Run `yt-clip <command> --help` for the same text in a terminal.

Paths in the defaults (such as `data/jobs.db`) are relative to the folder you run
the command from, so run `yt-clip` from the repo root.

## Commands

- [`doctor`](#yt-clip-doctor): Inspect and diagnose local platform dependencies and environment
- [`config`](#yt-clip-config): Inspect and validate active application configuration
- [`cleanup`](#yt-clip-cleanup): Prune intermediate rendering chunks and cache artifacts
- [`channels`](#yt-clip-channels): Manage monitored YouTube creator channel registry
- [`daemon`](#yt-clip-daemon): Run continuous background channel polling daemon
- [`queue`](#yt-clip-queue): Inspect priority job queue status
- [`dlq`](#yt-clip-dlq): Inspect and retry webhook dead-letter queue records
- [`quota`](#yt-clip-quota): Inspect daily YouTube Data API quota expenditure
- [`ingest`](#yt-clip-ingest): Ingest and probe authorized video asset
- [`rights`](#yt-clip-rights): Inspect and register content rights
- [`autoprobe`](#yt-clip-autoprobe): Autonomous end-to-end channel scan, virality evaluation, and clipping
- [`run`](#yt-clip-run): Run end-to-end clipping pipeline on authorized asset
- [`clip`](#yt-clip-clip): Run modular clipping pipeline with pluggable compute or dry-run inspection
- [`tts`](#yt-clip-tts): Synthesize AI voiceover speech from text
- [`jobs`](#yt-clip-jobs): List and inspect pipeline jobs
- [`preview`](#yt-clip-preview): Preview highlight candidates and scorecards without rendering
- [`discovery`](#yt-clip-discovery): Simulate or query channel discovery and observed view velocity
- [`heatmap`](#yt-clip-heatmap): Analyze YouTube 'Most Replayed' retention curve & peak moments
- [`trends`](#yt-clip-trends): Analyze real-time video virality or official YouTube Trending Charts
- [`mcp-server`](#yt-clip-mcp-server): Launch Model Context Protocol (MCP) JSON-RPC 2.0 stdio server
- [`mcp`](#yt-clip-mcp): Model Context Protocol management
- [`podcast`](#yt-clip-podcast): Render broadcast-grade vertical Shorts from podcast footage
- [`studio`](#yt-clip-studio): Launch the interactive Web Studio Dashboard and REST API
- [`compute-worker`](#yt-clip-compute-worker): Serve renders for `--compute remote` (needs COMPUTE_WORKER_KEY and shared storage)

## `yt-clip`

```text
usage: yt-clip [-h]
               {doctor,config,cleanup,channels,daemon,queue,dlq,quota,ingest,rights,autoprobe,run,clip,tts,jobs,preview,discovery,heatmap,trends,mcp-server,mcp,podcast,studio,compute-worker}
               ...

YouTube Clipping Intelligence Platform CLI

positional arguments:
  {doctor,config,cleanup,channels,daemon,queue,dlq,quota,ingest,rights,autoprobe,run,clip,tts,jobs,preview,discovery,heatmap,trends,mcp-server,mcp,podcast,studio,compute-worker}
    doctor              Inspect and diagnose local platform dependencies and environment
    config              Inspect and validate active application configuration
    cleanup             Prune intermediate rendering chunks and cache artifacts
    channels            Manage monitored YouTube creator channel registry
    daemon              Run continuous background channel polling daemon
    queue               Inspect priority job queue status
    dlq                 Inspect and retry webhook dead-letter queue records
    quota               Inspect daily YouTube Data API quota expenditure
    ingest              Ingest and probe authorized video asset
    rights              Inspect and register content rights
    autoprobe           Autonomous end-to-end channel scan, virality evaluation, and clipping
    run                 Run end-to-end clipping pipeline on authorized asset
    clip                Run modular clipping pipeline with pluggable compute or dry-run inspection
    tts                 Synthesize AI voiceover speech from text
    jobs                List and inspect pipeline jobs
    preview             Preview highlight candidates and scorecards without rendering
    discovery           Simulate or query channel discovery and observed view velocity
    heatmap             Analyze YouTube 'Most Replayed' retention curve & peak moments
    trends              Analyze real-time video virality or official YouTube Trending Charts
    mcp-server          Launch Model Context Protocol (MCP) JSON-RPC 2.0 stdio server
    mcp                 Model Context Protocol management
    podcast             Render broadcast-grade vertical Shorts from podcast footage
    studio              Launch the interactive Web Studio Dashboard and REST API
    compute-worker      Serve renders for `--compute remote` (needs COMPUTE_WORKER_KEY and shared
                        storage)

options:
  -h, --help            show this help message and exit
```

### `yt-clip doctor`

```text
usage: yt-clip doctor [-h] [--db DB]

options:
  -h, --help  show this help message and exit
  --db DB     Path to SQLite jobs database
```

### `yt-clip config`

```text
usage: yt-clip config [-h] {validate} ...

positional arguments:
  {validate}
    validate  Validate environment variables and print active config

options:
  -h, --help  show this help message and exit
```

#### `yt-clip config validate`

```text
usage: yt-clip config validate [-h]

options:
  -h, --help  show this help message and exit
```

### `yt-clip cleanup`

```text
usage: yt-clip cleanup [-h] [--days DAYS] [--temp-only] [--dry-run | --no-dry-run]

options:
  -h, --help            show this help message and exit
  --days DAYS           Retention period in days (default: 7)
  --temp-only           Clean only temporary rendering files
  --dry-run, --no-dry-run
                        Simulate cleanup without deleting (default true)
```

### `yt-clip channels`

```text
usage: yt-clip channels [-h] {add,list,remove} ...

positional arguments:
  {add,list,remove}
    add              Add or update monitored channel
    list             List monitored channels
    remove           Deactivate monitored channel

options:
  -h, --help         show this help message and exit
```

#### `yt-clip channels add`

```text
usage: yt-clip channels add [-h] --channel-id CHANNEL_ID --name NAME [--handle HANDLE] [--url URL]
                            [--baseline BASELINE] [--db DB]

options:
  -h, --help            show this help message and exit
  --channel-id CHANNEL_ID
                        Canonical YouTube channel ID (UC...)
  --name NAME           Creator or channel name
  --handle HANDLE       Channel handle (@creator)
  --url URL             Channel URL
  --baseline BASELINE   Baseline view benchmark
  --db DB               Path to SQLite database
```

#### `yt-clip channels list`

```text
usage: yt-clip channels list [-h] [--all] [--db DB]

options:
  -h, --help  show this help message and exit
  --all       Include inactive channels
  --db DB     Path to SQLite database
```

#### `yt-clip channels remove`

```text
usage: yt-clip channels remove [-h] --channel-id CHANNEL_ID [--db DB]

options:
  -h, --help            show this help message and exit
  --channel-id CHANNEL_ID
                        Channel ID or handle to remove
  --db DB               Path to SQLite database
```

### `yt-clip daemon`

```text
usage: yt-clip daemon [-h] [--interval INTERVAL] [--max-iterations MAX_ITERATIONS]

options:
  -h, --help            show this help message and exit
  --interval INTERVAL   Polling cycle interval in seconds (default: 300)
  --max-iterations MAX_ITERATIONS
                        Stop after N cycles (for testing)
```

### `yt-clip queue`

```text
usage: yt-clip queue [-h] {status,worker} ...

positional arguments:
  {status,worker}
    status         Display job queue status and counts
    worker         Run 24/7 background job queue worker

options:
  -h, --help       show this help message and exit
```

#### `yt-clip queue status`

```text
usage: yt-clip queue status [-h] [--db DB]

options:
  -h, --help  show this help message and exit
  --db DB     Path to SQLite jobs database
```

#### `yt-clip queue worker`

```text
usage: yt-clip queue worker [-h] [--db DB] [--poll-interval POLL_INTERVAL] [--max-jobs MAX_JOBS]
                            [--output-dir OUTPUT_DIR]

options:
  -h, --help            show this help message and exit
  --db DB               Path to SQLite jobs database
  --poll-interval POLL_INTERVAL
                        Poll interval in seconds
  --max-jobs MAX_JOBS   Max jobs to process before exiting (optional)
  --output-dir OUTPUT_DIR
                        Output directory for rendered clips
```

### `yt-clip dlq`

```text
usage: yt-clip dlq [-h] {list,retry} ...

positional arguments:
  {list,retry}
    list        List failed webhook deliveries
    retry       Retry delivery for a dead-letter item

options:
  -h, --help    show this help message and exit
```

#### `yt-clip dlq list`

```text
usage: yt-clip dlq list [-h] [--db DB]

options:
  -h, --help  show this help message and exit
  --db DB     Path to SQLite database
```

#### `yt-clip dlq retry`

```text
usage: yt-clip dlq retry [-h] --item-id ITEM_ID [--db DB]

options:
  -h, --help         show this help message and exit
  --item-id ITEM_ID  DLQ Item ID to retry
  --db DB            Path to SQLite database
```

### `yt-clip quota`

```text
usage: yt-clip quota [-h] {status} ...

positional arguments:
  {status}
    status    Show today's quota usage, limits, and cost control

options:
  -h, --help  show this help message and exit
```

#### `yt-clip quota status`

```text
usage: yt-clip quota status [-h] [--db DB]

options:
  -h, --help  show this help message and exit
  --db DB     Path to SQLite database
```

### `yt-clip ingest`

```text
usage: yt-clip ingest [-h] --video-id VIDEO_ID [--ledger LEDGER] [--assets-dir ASSETS_DIR]
                      [--db DB]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   Video ID or URL to ingest
  --ledger LEDGER       Path to rights ledger
  --assets-dir ASSETS_DIR
                        Directory for source assets
  --db DB               Path to SQLite database
```

### `yt-clip rights`

```text
usage: yt-clip rights [-h] {register,check,revoke,audit} ...

positional arguments:
  {register,check,revoke,audit}
    register            Register verified rights for a video
    check               Check rights status for a video
    revoke              Revoke rights for a video and cancel pending jobs
    audit               Display immutable rights audit history

options:
  -h, --help            show this help message and exit
```

#### `yt-clip rights register`

```text
usage: yt-clip rights register [-h] --video-id VIDEO_ID --basis
                               {OWNED,EXPLICIT_PERMISSION,CREATIVE_COMMONS,VERIFIED_LICENSE,COMMENTARY_TRANSFORM}
                               --owner OWNER [--license-url LICENSE_URL] [--proof PROOF]
                               [--valid-until VALID_UNTIL] [--notes NOTES] [--ledger LEDGER]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   YouTube Video ID
  --basis {OWNED,EXPLICIT_PERMISSION,CREATIVE_COMMONS,VERIFIED_LICENSE,COMMENTARY_TRANSFORM}
  --owner OWNER         Content owner or creator name
  --license-url LICENSE_URL
                        License documentation URL
  --proof PROOF         Proof reference / agreement ID
  --valid-until VALID_UNTIL
                        Expiration date (ISO 8601)
  --notes NOTES         Audit rationale
  --ledger LEDGER       Path to rights ledger
```

#### `yt-clip rights check`

```text
usage: yt-clip rights check [-h] --video-id VIDEO_ID [--ledger LEDGER]

options:
  -h, --help           show this help message and exit
  --video-id VIDEO_ID  YouTube Video ID
  --ledger LEDGER      Path to rights ledger
```

#### `yt-clip rights revoke`

```text
usage: yt-clip rights revoke [-h] --video-id VIDEO_ID --reason REASON [--actor ACTOR]
                             [--ledger LEDGER] [--db DB]

options:
  -h, --help           show this help message and exit
  --video-id VIDEO_ID  YouTube Video ID
  --reason REASON      Mandatory revocation rationale
  --actor ACTOR        Operator identity
  --ledger LEDGER      Path to rights ledger
  --db DB              Path to SQLite database
```

#### `yt-clip rights audit`

```text
usage: yt-clip rights audit [-h] [--video-id VIDEO_ID] [--ledger LEDGER] [--db DB]

options:
  -h, --help           show this help message and exit
  --video-id VIDEO_ID  Optional filter by Video ID
  --ledger LEDGER      Path to rights ledger
  --db DB              Path to SQLite database
```

### `yt-clip autoprobe`

```text
usage: yt-clip autoprobe [-h] --channel CHANNEL [--max-videos MAX_VIDEOS] [--baseline BASELINE]
                         [--min-duration MIN_DURATION] [--max-duration MAX_DURATION] [--render]
                         [--layout {auto,blur_background,crop_center,split_screen,active_speaker}]
                         [--subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}]
                         [--dry-run | --no-dry-run] [--db DB] [--output-dir OUTPUT_DIR]
                         [--enable-deadair-pruning] [--enable-broll]
                         [--broll-assets-dir BROLL_ASSETS_DIR] [--enable-cta]
                         [--cta-text CTA_TEXT] [--cta-timing {end,intro,persistent}]
                         [--cta-style {modern_pill,neon_banner,minimal}]
                         [--cta-margin-bottom CTA_MARGIN_BOTTOM] [--enable-outro-card]
                         [--outro-duration OUTRO_DURATION]
                         [--outro-channel-name OUTRO_CHANNEL_NAME]
                         [--enable-polish | --no-enable-polish]
                         [--adaptive-layout | --no-adaptive-layout]

options:
  -h, --help            show this help message and exit
  --channel CHANNEL     YouTube channel ID, @handle, or URL
  --max-videos MAX_VIDEOS
                        Max recent uploads to evaluate (default: 1)
  --baseline BASELINE   Channel baseline view velocity benchmark
  --min-duration MIN_DURATION
                        Minimum highlight clip duration in seconds (default: 15.0)
  --max-duration MAX_DURATION
                        Maximum highlight clip duration in seconds (default: 60.0)
  --render              Render top candidate to vertical 9:16 short
  --layout {auto,blur_background,crop_center,split_screen,active_speaker}
                        Visual layout profile (default auto)
  --subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}
                        Subtitle aesthetic preset
  --dry-run, --no-dry-run
                        Dry-run autopost handoff simulation (default true)
  --db DB               Path to SQLite database
  --output-dir OUTPUT_DIR
                        Directory for rendered clips and report.html
  --enable-deadair-pruning
                        Enable DeadAirPruner micro-cuts during rendering (removes pauses >0.5s and
                        filler words)
  --enable-broll        Enable BRollOverlayEngine stock video overlays during rendering
  --broll-assets-dir BROLL_ASSETS_DIR
                        Directory containing stock B-roll video assets (default: assets/broll)
  --enable-cta          Enable animated lower-third Call-to-Action overlay
  --cta-text CTA_TEXT   Call-to-Action display text
  --cta-timing {end,intro,persistent}
                        Call-to-Action display timing window
  --cta-style {modern_pill,neon_banner,minimal}
                        Call-to-Action visual style preset
  --cta-margin-bottom CTA_MARGIN_BOTTOM
                        Safe-zone bottom margin in px for CTA overlay placement (default: 440)
  --enable-outro-card   Enable dedicated animated outro frame with subscribe sequence and bell
                        chime sound
  --outro-duration OUTRO_DURATION
                        Duration of the dedicated outro card in seconds (default: 2.5)
  --outro-channel-name OUTRO_CHANNEL_NAME
                        Channel or brand name to display on the outro card
  --enable-polish, --no-enable-polish
                        Enable broadcast hook pacing and anti-pop audio transitions (default true)
  --adaptive-layout, --no-adaptive-layout
                        active_speaker/auto: show the full frame on shots without a face or
                        person, such as screenshots and charts (default true)
```

### `yt-clip run`

```text
usage: yt-clip run [-h] --video-id VIDEO_ID [--max-clips MAX_CLIPS] [--min-duration MIN_DURATION]
                   [--max-duration MAX_DURATION] [--dry-run | --no-dry-run]
                   [--layout {auto,blur_background,crop_center,split_screen,active_speaker}]
                   [--subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}]
                   [--threshold THRESHOLD] [--gpu] [--vcodec {libx264,h264_nvenc,hevc_nvenc}]
                   [--output-dir OUTPUT_DIR] [--autopost-mode {watched_folder,webhook,omnipost}]
                   [--omnipost-url OMNIPOST_URL] [--omnipost-key OMNIPOST_KEY]
                   [--omnipost-platforms OMNIPOST_PLATFORMS] [--enable-deadair-pruning]
                   [--enable-broll] [--broll-assets-dir BROLL_ASSETS_DIR] [--enable-cta]
                   [--cta-text CTA_TEXT] [--cta-timing {end,intro,persistent}]
                   [--cta-style {modern_pill,neon_banner,minimal}]
                   [--cta-margin-bottom CTA_MARGIN_BOTTOM] [--enable-outro-card]
                   [--outro-duration OUTRO_DURATION] [--outro-channel-name OUTRO_CHANNEL_NAME]
                   [--enable-polish | --no-enable-polish]
                   [--adaptive-layout | --no-adaptive-layout] [--compute {local,remote}]
                   [--inspect-plan]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   Video ID to process
  --max-clips MAX_CLIPS
                        Number of viral clips to extract and render from video (e.g. 3, 5)
  --min-duration MIN_DURATION
                        Minimum highlight clip duration in seconds (default: 15.0)
  --max-duration MAX_DURATION
                        Maximum highlight clip duration in seconds (default: 60.0)
  --dry-run, --no-dry-run
                        Simulate autopost handoff (default true)
  --layout {auto,blur_background,crop_center,split_screen,active_speaker}
                        Visual layout profile (default auto: picked per shot from face tracking)
  --subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}
                        Subtitle animation and aesthetic styling preset
  --threshold THRESHOLD
                        Score threshold for auto-approval
  --gpu                 Enable NVIDIA NVENC GPU hardware acceleration
  --vcodec {libx264,h264_nvenc,hevc_nvenc}
                        Video encoder codec
  --output-dir OUTPUT_DIR
                        Directory for rendered clips
  --autopost-mode {watched_folder,webhook,omnipost}
                        Autopost handoff distribution mode (default: watched_folder)
  --omnipost-url OMNIPOST_URL
                        Base URL for OmniPost social publishing engine (default:
                        http://localhost:3300)
  --omnipost-key OMNIPOST_KEY
                        API Secret Key for OmniPost authentication
  --omnipost-platforms OMNIPOST_PLATFORMS
                        Target social platforms (e.g. youtube,instagram,facebook,linkedin)
  --enable-deadair-pruning
                        Enable DeadAirPruner micro-cuts during rendering (removes pauses >0.5s and
                        filler words)
  --enable-broll        Enable BRollOverlayEngine stock video overlays during rendering
  --broll-assets-dir BROLL_ASSETS_DIR
                        Directory containing stock B-roll video assets (default: assets/broll)
  --enable-cta          Enable animated lower-third Call-to-Action overlay
  --cta-text CTA_TEXT   Call-to-Action display text
  --cta-timing {end,intro,persistent}
                        Call-to-Action display timing window
  --cta-style {modern_pill,neon_banner,minimal}
                        Call-to-Action visual style preset
  --cta-margin-bottom CTA_MARGIN_BOTTOM
                        Safe-zone bottom margin in px for CTA overlay placement (default: 440)
  --enable-outro-card   Enable dedicated animated outro frame with subscribe sequence and bell
                        chime sound
  --outro-duration OUTRO_DURATION
                        Duration of the dedicated outro card in seconds (default: 2.5)
  --outro-channel-name OUTRO_CHANNEL_NAME
                        Channel or brand name to display on the outro card
  --enable-polish, --no-enable-polish
                        Enable broadcast hook pacing and anti-pop audio transitions (default true)
  --adaptive-layout, --no-adaptive-layout
                        active_speaker/auto: show the full frame on shots without a face or
                        person, such as screenshots and charts (default true)
  --compute {local,remote}
                        Execution target compute provider (default: local or COMPUTE_PROVIDER env)
  --inspect-plan        Inspect JobPlan JSON specification without rendering
```

### `yt-clip clip`

```text
usage: yt-clip clip [-h] --video-id VIDEO_ID [--compute {local,remote}] [--dry-run]
                    [--inspect-plan] [--publish] [--max-clips MAX_CLIPS]
                    [--min-duration MIN_DURATION] [--max-duration MAX_DURATION]
                    [--layout {auto,blur_background,crop_center,split_screen,active_speaker}]
                    [--subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}]
                    [--threshold THRESHOLD] [--gpu] [--vcodec {libx264,h264_nvenc,hevc_nvenc}]
                    [--output-dir OUTPUT_DIR] [--enable-deadair-pruning] [--enable-broll]
                    [--broll-assets-dir BROLL_ASSETS_DIR] [--enable-cta] [--cta-text CTA_TEXT]
                    [--cta-timing {end,intro,persistent}]
                    [--cta-style {modern_pill,neon_banner,minimal}]
                    [--cta-margin-bottom CTA_MARGIN_BOTTOM] [--enable-outro-card]
                    [--outro-duration OUTRO_DURATION] [--outro-channel-name OUTRO_CHANNEL_NAME]
                    [--enable-polish | --no-enable-polish]
                    [--adaptive-layout | --no-adaptive-layout]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   Video ID to process
  --compute {local,remote}
                        Execution target compute provider (default: local or COMPUTE_PROVIDER env)
  --dry-run             Generate JobPlan and output inspectable JSON without rendering
  --inspect-plan        Inspect JobPlan JSON specification without rendering
  --publish             Deliver the rendered clip for real (default: simulate the handoff)
  --max-clips MAX_CLIPS
                        Number of viral clips to extract and render (default: 1)
  --min-duration MIN_DURATION
                        Minimum highlight clip duration in seconds (default: 15.0)
  --max-duration MAX_DURATION
                        Maximum highlight clip duration in seconds (default: 60.0)
  --layout {auto,blur_background,crop_center,split_screen,active_speaker}
                        Visual layout profile (default auto: picked per shot from face tracking)
  --subtitle-preset {hormozi,beast_bounce,neon_cyber,karaoke_gold,bold_social,karaoke,clean_editorial,classic}
                        Subtitle animation and aesthetic styling preset
  --threshold THRESHOLD
                        Score threshold for auto-approval
  --gpu                 Enable NVIDIA NVENC GPU hardware acceleration
  --vcodec {libx264,h264_nvenc,hevc_nvenc}
                        Video encoder codec
  --output-dir OUTPUT_DIR
                        Directory for rendered clips
  --enable-deadair-pruning
                        Enable DeadAirPruner micro-cuts during rendering (removes pauses >0.5s and
                        filler words)
  --enable-broll        Enable BRollOverlayEngine stock video overlays during rendering
  --broll-assets-dir BROLL_ASSETS_DIR
                        Directory containing stock B-roll video assets (default: assets/broll)
  --enable-cta          Enable animated lower-third Call-to-Action overlay
  --cta-text CTA_TEXT   Call-to-Action display text
  --cta-timing {end,intro,persistent}
                        Call-to-Action display timing window
  --cta-style {modern_pill,neon_banner,minimal}
                        Call-to-Action visual style preset
  --cta-margin-bottom CTA_MARGIN_BOTTOM
                        Safe-zone bottom margin in px for CTA overlay placement (default: 440)
  --enable-outro-card   Enable dedicated animated outro frame with subscribe sequence and bell
                        chime sound
  --outro-duration OUTRO_DURATION
                        Duration of the dedicated outro card in seconds (default: 2.5)
  --outro-channel-name OUTRO_CHANNEL_NAME
                        Channel or brand name to display on the outro card
  --enable-polish, --no-enable-polish
                        Enable broadcast hook pacing and anti-pop audio transitions (default true)
  --adaptive-layout, --no-adaptive-layout
                        active_speaker/auto: show the full frame on shots without a face or
                        person, such as screenshots and charts (default true)
```

### `yt-clip tts`

```text
usage: yt-clip tts [-h] --text TEXT [--voice VOICE] [--output OUTPUT]

options:
  -h, --help       show this help message and exit
  --text TEXT      Text to speak
  --voice VOICE    Voice identifier (e.g. christopher, jenny, guy, aria)
  --output OUTPUT  Output audio file path (.mp3 or .wav)
```

### `yt-clip jobs`

```text
usage: yt-clip jobs [-h] [--status {PENDING,IN_PROGRESS,SUCCEEDED,FAILED,RETRY_PENDING}] [--db DB]

options:
  -h, --help            show this help message and exit
  --status {PENDING,IN_PROGRESS,SUCCEEDED,FAILED,RETRY_PENDING}
                        Filter by job status
  --db DB               Path to SQLite jobs database
```

### `yt-clip preview`

```text
usage: yt-clip preview [-h] --video-id VIDEO_ID [--min-duration MIN_DURATION]
                       [--max-duration MAX_DURATION]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   Video ID to inspect
  --min-duration MIN_DURATION
                        Minimum highlight clip duration in seconds (default: 15.0)
  --max-duration MAX_DURATION
                        Maximum highlight clip duration in seconds (default: 60.0)
```

### `yt-clip discovery`

```text
usage: yt-clip discovery [-h] [--channel-id CHANNEL_ID] [--channel-name CHANNEL_NAME]
                         [--avg-views AVG_VIEWS] [--sample-video-id SAMPLE_VIDEO_ID]
                         [--sample-title SAMPLE_TITLE] [--views VIEWS] [--duration DURATION]

options:
  -h, --help            show this help message and exit
  --channel-id CHANNEL_ID
                        Channel ID
  --channel-name CHANNEL_NAME
                        Channel Name
  --avg-views AVG_VIEWS
                        Channel average views baseline
  --sample-video-id SAMPLE_VIDEO_ID
                        Sample Video ID
  --sample-title SAMPLE_TITLE
                        Sample Video Title
  --views VIEWS         Public view count
  --duration DURATION   Duration in seconds
```

### `yt-clip heatmap`

```text
usage: yt-clip heatmap [-h] --video-id VIDEO_ID [--visual] [--cache-dir CACHE_DIR]

options:
  -h, --help            show this help message and exit
  --video-id VIDEO_ID   YouTube Video ID
  --visual              Render ASCII retention waveform in terminal
  --cache-dir CACHE_DIR
                        Heatmap cache directory
```

### `yt-clip trends`

```text
usage: yt-clip trends [-h] [--video-id VIDEO_ID] [--chart {popular}] [--region REGION]
                      [--category CATEGORY] [--limit LIMIT]

options:
  -h, --help           show this help message and exit
  --video-id VIDEO_ID  Video ID to evaluate
  --chart {popular}    Fetch official YouTube Trending chart
  --region REGION      ISO 3166-1 alpha-2 region code (e.g. US, GB, IN)
  --category CATEGORY  YouTube Video Category ID (e.g. 24 for Entertainment, 20 for Gaming)
  --limit LIMIT        Maximum number of trending videos to display
```

### `yt-clip mcp-server`

```text
usage: yt-clip mcp-server [-h] [--db DB] [--assets-dir ASSETS_DIR]
                          [--transcripts-dir TRANSCRIPTS_DIR] [--output-dir OUTPUT_DIR]
                          [--log-level {DEBUG,INFO,WARNING,ERROR}]

Launch Model Context Protocol (MCP) JSON-RPC 2.0 stdio server

options:
  -h, --help            show this help message and exit
  --db DB               Path to SQLite jobs database
  --assets-dir ASSETS_DIR
                        Source assets directory
  --transcripts-dir TRANSCRIPTS_DIR
                        Transcripts directory
  --output-dir OUTPUT_DIR
                        Rendered output directory
  --log-level {DEBUG,INFO,WARNING,ERROR}
                        Stderr logging level
```

### `yt-clip mcp`

```text
usage: yt-clip mcp [-h] {serve} ...

positional arguments:
  {serve}
    serve     Start stdio MCP server

options:
  -h, --help  show this help message and exit
```

#### `yt-clip mcp serve`

```text
usage: yt-clip mcp serve [-h] [--db DB] [--assets-dir ASSETS_DIR]
                         [--transcripts-dir TRANSCRIPTS_DIR] [--output-dir OUTPUT_DIR]
                         [--log-level {DEBUG,INFO,WARNING,ERROR}]

options:
  -h, --help            show this help message and exit
  --db DB               Path to SQLite jobs database
  --assets-dir ASSETS_DIR
                        Source assets directory
  --transcripts-dir TRANSCRIPTS_DIR
                        Transcripts directory
  --output-dir OUTPUT_DIR
                        Rendered output directory
  --log-level {DEBUG,INFO,WARNING,ERROR}
                        Stderr logging level
```

### `yt-clip podcast`

```text
usage: yt-clip podcast [-h] --source SOURCE --out OUT [--start START] [--duration DURATION]
                       [--mode {hybrid,stacked_always}] [--host-side {left,right}] [--preview]
                       [--no-subtitles] [--divider-thickness DIVIDER_THICKNESS]
                       [--divider-color DIVIDER_COLOR] [--enable-cta] [--cta-text CTA_TEXT]
                       [--cta-timing {end,intro,persistent}]
                       [--cta-style {modern_pill,neon_banner,minimal}]

Render broadcast-grade vertical Shorts from podcast footage

options:
  -h, --help            show this help message and exit
  --source SOURCE, -s SOURCE
                        Path to input podcast video
  --out OUT, -o OUT     Path to save output vertical MP4
  --start START         Start offset in seconds (default: 0.0)
  --duration DURATION, -d DURATION
                        Duration in seconds (default: 30.0)
  --mode {hybrid,stacked_always}, -m {hybrid,stacked_always}
                        Layout mode: hybrid or stacked_always
  --host-side {left,right}
                        Host seat position in wide shot (left or right)
  --preview             Fast preview mode (540x960 ultrafast)
  --no-subtitles        Disable subtitle burning
  --divider-thickness DIVIDER_THICKNESS
                        Divider bar thickness in pixels (default: 4)
  --divider-color DIVIDER_COLOR
                        Divider bar color in hex (default: 0x202020)
  --enable-cta          Enable animated Call-to-Action overlay
  --cta-text CTA_TEXT   Custom Call-to-Action text
  --cta-timing {end,intro,persistent}
                        CTA appearance timing (default: end)
  --cta-style {modern_pill,neon_banner,minimal}
                        CTA visual style preset
```

### `yt-clip studio`

```text
usage: yt-clip studio [-h] [--host HOST] [--port PORT]

Launch the interactive Web Studio Dashboard and REST API

options:
  -h, --help   show this help message and exit
  --host HOST  Host interface to bind (default: 0.0.0.0)
  --port PORT  Port to listen on (default: 8000)
```

### `yt-clip compute-worker`

```text
usage: yt-clip compute-worker [-h] [--host HOST] [--port PORT] [--root ROOT]

options:
  -h, --help   show this help message and exit
  --host HOST  Interface to bind (default: 127.0.0.1)
  --port PORT  Port to listen on (default: 8765)
  --root ROOT  Shared folder plans may read from and write to; repeat for several
```
