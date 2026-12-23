"""Discrete Unit ID Prompt Engine Backend (Architecture V3.1, harvested from SupoClip).

Tokenizes transcripts into numbered discrete sentence units (#id), forcing the LLM
to return discrete [first..last] unit ranges. Timestamp arithmetic is strictly
handled in Python, eliminating LLM timestamp hallucinations.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import List, Optional, Type

from pydantic import BaseModel, Field

from ytc_protocol.job_spec import StepSpec
from ..backend_api import Backend, ProbeResult, StepContext, StepResult

logger = logging.getLogger("ytc.edge.backends.llm_select")


@dataclass
class Unit:
    id: int
    start_s: float
    duration_s: float
    speaker: str
    text: str


class LLMSelectInputs(BaseModel):
    transcript_ref: str
    provider: str = Field(default="gemini", max_length=32)
    model: str = Field(default="gemini-2.0-flash", max_length=64)
    target_clips: int = Field(default=3, ge=1, le=10)
    min_duration_s: float = Field(default=20.0, ge=5.0)
    max_duration_s: float = Field(default=60.0, le=180.0)
    creator_instructions: Optional[str] = None


def format_transcript_units(units: List[Unit]) -> str:
    """Format units into '#<id> <time> +<sec>s <speaker>: <text>'."""
    lines = []
    last_speaker = None
    for u in units:
        mins = int(u.start_s // 60)
        secs = int(u.start_s % 60)
        time_str = f"{mins:02d}:{secs:02d}"
        spk_str = f"{u.speaker}: " if u.speaker != last_speaker else ""
        lines.append(f"#{u.id} {time_str} +{u.duration_s:.1f}s {spk_str}{u.text}")
        last_speaker = u.speaker
    return "\n".join(lines)


def parse_ranges(response_text: str, max_unit: int) -> List[tuple[int, int]]:
    """Extract [first, last] unit ranges from LLM output."""
    # Look for ranges like 12..35 or {"first": 12, "last": 35}
    ranges = []
    # Try regex first: first..last or #first..#last
    matches = re.findall(r"#?(\d+)\.\.#?(\d+)", response_text)
    for m in matches:
        first = int(m[0])
        last = int(m[1])
        if 1 <= first <= last <= max_unit:
            ranges.append((first, last))

    # Try json block
    if not ranges:
        try:
            # find JSON array
            m = re.search(r"\[.*\]", response_text, re.DOTALL)
            if m:
                data = json.loads(m.group(0))
                for item in data:
                    f = int(item.get("first", 0))
                    l = int(item.get("last", 0))
                    if 1 <= f <= l <= max_unit:
                        ranges.append((f, l))
        except Exception:
            pass
    return ranges


class LLMSelectBackend(Backend):
    """Selects viral clip candidates using Discrete Unit ID prompts."""

    def __init__(self, name: str = "llm_select") -> None:
        self.name = name

    def probe(self) -> ProbeResult:
        return ProbeResult(name=self.name, available=True, capabilities=["llm.select.units"])

    def input_model(self, capability: str) -> Type[BaseModel]:
        return LLMSelectInputs

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = step.inputs
        transcript_ref = inputs.get("transcript_ref", "")
        # Resolve transcript from workdir
        t_path = ctx.resolve_input(transcript_ref)

        try:
            raw_transcript = json.loads(t_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return StepResult(step_id=step.id, status="failed", error=f"Invalid transcript JSON: {exc}")

        # Parse units
        units: List[Unit] = []
        uid = 1
        for seg in raw_transcript.get("segments", []):
            start = float(seg.get("start", 0.0))
            end = float(seg.get("end", start + 2.0))
            dur = max(end - start, 0.5)
            spk = seg.get("speaker", "SPEAKER_00")
            txt = seg.get("text", "").strip()
            if txt:
                units.append(Unit(id=uid, start_s=start, duration_s=dur, speaker=spk, text=txt))
                uid += 1

        if not units:
            return StepResult(step_id=step.id, status="failed", error="No valid speech units in transcript")

        formatted_listing = format_transcript_units(units)
        ctx.progress(20, f"Tokenized into {len(units)} discrete units")

        target_clips = int(inputs.get("target_clips", 3))
        min_dur = float(inputs.get("min_duration_s", 20.0))
        max_dur = float(inputs.get("max_duration_s", 60.0))

        # Check for real API key in secrets
        gemini_key = ctx.secrets.get("GEMINI_API_KEY")

        model = str(inputs.get("model", "gemini-2.0-flash"))
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", model):
            return StepResult(step_id=step.id, status="failed", error="invalid model name", retryable=False)

        selected_clips = []
        method = "heuristic"
        if gemini_key:
            prompt = (
                f"You are a master short-form editor. From the numbered transcript below, select the top "
                f"{target_clips} most engaging, high-energy short clip ranges ({int(min_dur)}s to {int(max_dur)}s).\n"
                f"RULES:\n"
                f"- Return ONLY a JSON list of objects with 'first', 'last', and 'title' keys.\n"
                f"- Use only unit IDs #1 to #{len(units)}.\n\n"
                f"<transcript>\n{formatted_listing}\n</transcript>"
            )
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                body = {"contents": [{"parts": [{"text": prompt}]}]}
                # Header, not query string: URLs end up in logs.
                resp = await ctx.http.post(url, json=body, headers={"x-goog-api-key": gemini_key}, timeout=60.0)
                if resp.status_code == 200:
                    text_resp = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = parse_ranges(text_resp, len(units))
                    for f, l in parsed:
                        length = units[l - 1].start_s + units[l - 1].duration_s - units[f - 1].start_s
                        if min_dur <= length <= max_dur and len(selected_clips) < target_clips:
                            selected_clips.append({"first": f, "last": l})
                            method = "llm"
                else:
                    logger.warning("LLM request returned HTTP %d; using heuristic selection", resp.status_code)
            except Exception as exc:
                logger.warning("LLM request failed (%s); using heuristic selection", type(exc).__name__)

        if not selected_clips:
            # Deterministic heuristic windowing
            curr_start = 1
            curr_dur = 0.0
            for u in units:
                curr_dur += u.duration_s
                if curr_dur > max_dur:
                    curr_start, curr_dur = u.id, u.duration_s
                if curr_dur >= min_dur:
                    selected_clips.append({"first": curr_start, "last": u.id})
                    curr_start = u.id + 1
                    curr_dur = 0.0
                    if len(selected_clips) >= target_clips:
                        break

        # Compute exact timestamps from discrete unit IDs
        unit_map = {u.id: u for u in units}
        final_clips = []
        for idx, sc in enumerate(selected_clips, start=1):
            f_unit = unit_map[sc["first"]]
            l_unit = unit_map[sc["last"]]
            clip_start = f_unit.start_s
            clip_end = l_unit.start_s + l_unit.duration_s
            final_clips.append({
                "clip_idx": idx,
                "first_unit": sc["first"],
                "last_unit": sc["last"],
                "start_s": round(clip_start, 3),
                "end_s": round(clip_end, 3),
                "duration_s": round(clip_end - clip_start, 3),
            })

        if not final_clips:
            return StepResult(step_id=step.id, status="failed", error="no clip satisfies the duration limits",
                              error_code="NO_CANDIDATES", retryable=False)
        ctx.artifacts.open_part("selected_clips.json").write_text(json.dumps(final_clips, indent=2), encoding="utf-8")
        out_path = (await ctx.promote("selected_clips.json")).path
        ctx.progress(100, f"Selected {len(final_clips)} clips from discrete units")

        return StepResult(
            step_id=step.id,
            status="completed",
            outputs={"clips": final_clips, "selected_path": str(out_path), "selection_method": method},
        )
