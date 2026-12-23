# OmniPost Content Intelligence & Pre-Publish Quality Engine
## Comprehensive Specification: Instagram Agent Skill Harvesting, Quality Scoring, AI Copilot & MCP Integration

> **Document Version:** 1.0.0  
> **Target Subsystem:** OmniPost Studio & Publisher Engine  
> **License & Source Attribution:** MIT License (`Jakeschincariol/instagram-agent-skill`)  
> **Ecosystem Context:** Downstream publishing & intelligence consumer of **EdgeRelay** and **YT Clipper**

---

## 1. Executive Summary & Architecture Context

**OmniPost** is the multi-platform publishing, scheduling, and channel operations engine in the 3-tier creator pipeline:

```
[ YT Clipper ]          ──►         [ EdgeRelay ]          ──►         [ OmniPost ]
AI Discovery & Scripting           Distributed GPU Compute            Content Intelligence &
(Viral Hooks, Timestamps)          (NVENC, Whisper, YuNet,            Pre-Publish Quality Gate
                                    720p Previews, Approval)          (Hook Score, Slop Detector,
                                                                       Scheduler, Multi-Platform)
```

By harvesting and adapting the MIT-licensed tools, schemas, and heuristics from `Jakeschincariol/instagram-agent-skill`, OmniPost elevates from a passive social media scheduler into an **autonomous publishing intelligence platform**. 

Before any post is dispatched to YouTube Shorts, Instagram Reels, TikTok, Facebook Reels, Threads, or LinkedIn, it passes through the **OmniPost Pre-Publish Quality Gate** (`0–100` score), linting captions against truncation rules, eliminating AI clichés, scoring hooks against viral formulas, and optimizing pacing beats.

---

## 2. Subsystem 1: Composer Pre-Publish Quality & Ranking Engine (`0–100` Score)

The Pre-Publish Quality Gate scores content on a deterministic 100-point scale prior to publication. Content scoring `<70` raises actionable warnings in the Composer UI.

```
┌────────────────────────────────────────────────────────────────────────┐
│                   OMNIPOST COMPOSER PRE-PUBLISH GATE                   │
│                                                                        │
│   [ 88 / 100 ] EXCELLENT                                               │
│   ├── Hook Strength:      27/30  (Negative Bias Formula matched)       │
│   ├── AI Humanization:    25/25  (0 slop patterns detected)            │
│   ├── Caption Formatting: 18/20  (First line wraps before '...more')    │
│   └── Audio/Beat Pacing:  18/25  (Strong 0-3s retention anchor)        │
└────────────────────────────────────────────────────────────────────────┘
```

### 2.1 Hook Scorer (`hookscore.py` + `hooks.json`)
Evaluates video opening titles, thumbnail overlays, and first-line captions against **26 proven short-form hook formulas**:

* **Formula Categories:**
  1. *Curiosity Gaps:* "The real reason nobody talks about..."
  2. *Negative Bias / Warning:* "Stop doing [X] if you want [Y]..."
  3. *Contrarian / Hot Take:* "Why everything you know about [X] is wrong..."
  4. *Direct Value Promise:* "How I achieved [X] in [Y] days without [Z]..."
  5. *Transformation Arc:* "From [Pain Point] to [Desired State]..."
* **Scoring Heuristics:**
  - Pattern match weighting ($30\%$ of total score).
  - Power word density (e.g., *stealth, blueprint, lethal, brutal, mistake*).
  - Syllable punchiness: Penalizes hooks exceeding 12 syllables or 65 characters before the primary verb.
* **Inline Rewriter:** If a hook scores below 20/30, the engine proposes 3 instant high-scoring rewrites tailored to the creator's niche.

### 2.2 AI Slop Detector & Humanizer (`slop.json` + `detect.py` + `humanize.py`)
Scans captions, scripts, and descriptions for generic, low-retention AI idioms.

* **Pattern Database (`slop.json`):**
  - *Banned Throat-Clearing Openers:* "In today's fast-paced digital world...", "Have you ever wondered...", "Let's dive in...", "Unleash your potential..."
  - *Cliché Buzzwords:* "tapestry", "testament", "delve", "game-changer", "transformative", "crucial", "beacon".
  - *Symmetrical Sentence Stacking:* Detects rhythmic triad structures ("Not only X, but also Y, ensuring Z").
* **Inline Humanizer:**
  - Highlights slop phrases inline with yellow indicators in the Composer.
  - Offers a **"Humanize"** one-click fix that replaces robotic phrasing with casual, high-impact conversational language.

### 2.3 Caption Linter & Truncation Preview (`caption.py`)
Protects captions from awkward platform-specific truncation cutoffs:

| Platform | Safe Character Cutoff Before "...more" | Max Hashtag Allowance | Recommended Hashtags |
|---|---|---|---|
| **Instagram Reels** | 125 characters | 30 | 3–5 niche-specific |
| **TikTok** | 100 characters | N/A (2200 char total) | 3–4 trending |
| **YouTube Shorts** | 100 characters (Title only) | 3 in title | 3 broad tags |
| **Threads** | 500 characters | N/A | 1–2 inline topic tags |
| **LinkedIn** | 140 characters | N/A | 3–5 professional |

* **Linter Checks:**
  - **The Hook Rule:** First line must contain a complete, punchy thought before the 125-char cutoff.
  - **Spacing & Skimmability:** Checks for double line-breaks between paragraphs; flags walls of text exceeding 3 lines without a break.
  - **Call to Action (CTA) Hygiene:** Ensures exactly *one* explicit CTA (e.g., "Comment BLUEPRINT below", "Save for later") rather than competing CTAs.
  - **Hashtag Cleanup:** Strips spammy hashtags (`#viral`, `#fyp`, `#explorepage`) and clusters relevant niche tags at the bottom.

### 2.4 Reel Beat & Pacing Planner (`beats.py`)
Analyzes the timeline metadata of video clips rendered by **EdgeRelay**:

* **Beat Segmentation:**
  - **0.0s – 3.0s (The Visual Hook):** Requires high kinetic energy, visual movement, or active-speaker framing (verified via YuNet ONNX telemetry from EdgeRelay).
  - **3.0s – 15.0s (The Setup / Core Problem):** Identifies where dead-air was excised.
  - **15.0s – End (The Payoff & Loop Bridge):** Checks the final 2 seconds for a seamless loop transition or seamless audio tail.

---

## 3. Subsystem 2: AI Copilot & Content Generation

### 3.1 Workspace Brand Voice (`templates/voice.md`)
Every workspace within OmniPost saves an immutable brand identity profile:

```markdown
# Workspace Voice Profile: TechCreator Pro
- Tone: Direct, punchy, cynical of hype, highly analytical.
- Banned Words: ["game-changer", "revolutionary", "dive deep", "hustle"].
- Formatting Rules: Short paragraphs (1-2 sentences max), bullet points with emojis, lowercase hooks.
- Sample Approved Captions:
  - "most developers waste 6 hours a week on docker configs. here is the 1-liner fix:"
  - "stop using redis for simple caching. you probably just need an in-memory map:"
```
When AI Copilot drafts captions or suggests rewrites, it strictly conditions on this voice profile.

### 3.2 Structured Carousel Builder (`ig-carousel`)
Generates high-engagement multi-slide carousels from raw notes, video transcripts, or articles:
- **Slide 1 (Cover Hook):** Bold assertion + high contrast visual suggestion.
- **Slides 2–5 (Value Delivery):** Single high-impact insight per slide with clean layout typography.
- **Slide 6 (Summary / Cheat Sheet):** Consolidates points into a save-worthy graphic.
- **Slide 7 (CTA Slide):** Prompts saves, shares, and comments.

### 3.3 One-Click Content Repurposer (`ig-repurpose`)
Takes a master video transcript rendered by EdgeRelay and adapts it across all connected channels:
* **To Instagram Reel:** Conversational caption with line breaks and 3 niche hashtags.
* **To Threads / X:** Multi-part thread breaking down the core takeaway into 4 bite-sized posts.
* **To LinkedIn:** Professional story-driven post focusing on operational efficiency and business lessons.
* **To YouTube Shorts:** Title + SEO-optimized description with timestamp chapters.

### 3.4 Weekly Content Mix Planner (`ig-plan`)
Populates the OmniPost Calendar with an algorithmic 4-pillar posting balance:
1. **Growth / Top-of-Funnel (40%):** Broad appeal, strong contrarian hooks, viral shorts.
2. **Authority / Educational (30%):** Deep tutorials, breakdowns, code/workflow walk-throughs.
3. **Proof / Case Studies (20%):** Results, metrics, before-and-after evidence.
4. **Conversion / Sales (10%):** Direct lead magnet or product CTAs.

---

## 4. Subsystem 3: Growth, Engagement & Account Audits

### 4.1 Profile & Bio Audit Rubric (`rubric.json`)
Evaluates connected Instagram accounts against an audit matrix:
- **Username / Handle Clarity:** Searchable, memorable, zero excess numbers/periods.
- **Title Line Keyword Optimization:** Includes searchable category (e.g., `Alex | AI Automation`).
- **3-Line Bio Formula:**
  - *Line 1 (Identity):* Who you help and what you do.
  - *Line 2 (Proof):* Concrete metric, award, or track record.
  - *Line 3 (CTA):* Pointing directly to link-in-bio or DM keyword.
- **Highlight Hygiene:** Evaluates cover aesthetics and categorization.

### 4.2 Content Performance Auditor (`ig-audit`)
Correlates OmniPost analytics with hook formulas:
- Flags which specific hook formulas (Curiosity Gap vs. Negative Bias) generated the highest Retention Rate and Shares.
- Computes **Virality Multiplier** comparing reels against account baseline reach.

### 4.3 Viral Swipe File (`swipe.py`)
A searchable in-app database of high-performing hooks, formats, and transitions saved by the creator. Users can click any swipe card to pre-fill the Composer with that structural template.

### 4.4 Non-Spammy Comment & DM Helpers (`ig-comment`, `ig-dm`)
* **Comment Assistants:** Drafts thoughtful, conversation-starting responses to top fan comments.
* **Keyword Lead Trigger:** Connects with Meta Graph API webhooks to detect lead keywords (e.g. "Send me the guide") and dispatches personalized DM responses within rate-limit budgets.

---

## 5. Subsystem 4: OmniPost MCP Tool Server (`sdk/mcp`)

OmniPost exposes its quality scoring, caption linting, and scheduling engines as a native **Model Context Protocol (MCP)** server. This allows AI agents (such as Claude Code, Cursor, or autonomous background pipelines) to invoke OmniPost capabilities directly.

### 5.1 MCP Tools Catalog

| Tool Name | Parameters | Returns | Description |
|---|---|---|---|
| `omnipost_score_hook` | `hook_text: str`, `niche: str` | `score: int`, `formula_matched: str`, `suggested_rewrites: list[str]` | Scores a video title or hook against the 26 formulas. |
| `omnipost_detect_slop` | `text: str` | `slop_score: int`, `detected_phrases: list[str]`, `humanized_text: str` | Flags AI clichés and returns humanized phrasing. |
| `omnipost_lint_caption` | `caption: str`, `platform: str` | `passed: bool`, `truncation_preview: str`, `issues: list[str]` | Checks character cutoffs, line breaks, and hashtag health. |
| `omnipost_plan_beats` | `transcript: str`, `duration: float` | `beats: list[dict]` | Returns timed beat structure (0-3s hook, retention anchors). |
| `omnipost_schedule_post` | `workspace_id: str`, `media_path: str`, `caption: str`, `platforms: list[str]`, `publish_at: str` | `intent_id: str`, `status: str` | Schedules an approved video across connected channels. |

---

## 6. Pipeline Integration: EdgeRelay ➔ OmniPost

The handoff between **EdgeRelay** (the distributed compute engine) and **OmniPost** (the publishing engine) is automated, cryptographically verified, and zero-egress:

```
[ EdgeRelay Edge Node ]
  1. Computes Faster-Whisper ASR + YuNet face crop + ASS karaoke subtitles
  2. Renders master 1080x1920 MP4 to local disk
  3. Uploads 720p 1.5MB micro-proxy to Supabase Storage
  4. User clicks APPROVE in dashboard
         │
         ▼  POST /api/v1/clips/{id}/approve (Signs Artifact SHA-256)
[ EdgeRelay SyncLoop ]
  5. Receives APPROVED intent on edge worker
  6. Dispatches local file path & metadata to OmniPost Engine
         │
         ▼  (Local HTTP API or MCP Call)
[ OmniPost Pre-Publish Gate ]
  7. Runs `omnipost_score_hook` on video title (Scores 88/100)
  8. Runs `omnipost_detect_slop` on generated description (0 AI slop)
  9. Formats caption for Instagram Reels & YouTube Shorts cutoffs
 10. Dispatches upload to YouTube/Instagram via residential edge IP
```

---

## 7. Implementation Roadmap & Phased Execution

| Phase | Module | Target Deliverable | Dependencies |
|---|---|---|---|
| **Phase 1** | **Pre-Publish Quality Gate** | Port `hooks.json`, `slop.json`, `hookscore.py`, `detect.py`, and `caption.py` into `omnipost/quality/`. Add 0–100 score widget to Composer UI. | None (Pure Python & JSON) |
| **Phase 2** | **MCP Tool Server** | Implement `omnipost/mcp/server.py` exposing `score_hook`, `detect_slop`, and `lint_caption` via stdio JSON-RPC. | `mcp` SDK |
| **Phase 3** | **Repurposer & Brand Voice** | Add `templates/voice.md` workspace profiles and multi-platform text generators. | Phase 1 |
| **Phase 4** | **EdgeRelay Dispatch Bridge** | Wire post-approval webhook in EdgeRelay to feed verified video artifacts into OmniPost scheduling queue. | EdgeRelay Cloud API |
| **Phase 5** | **Profile & Performance Audits** | Add Instagram bio scoring rubric and analytics correlation engine. | Meta Graph API |
