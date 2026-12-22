"""
JobPlan: Immutable, strongly typed rendering specification.
Serves as the portable contract between Content Intelligence and Compute Execution.
"""

from __future__ import annotations
from dataclasses import dataclass, field, asdict
import copy
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime, timezone
import json
import uuid
import hashlib

SCHEMA_VERSION = "1.1.0"


def _snapshot(obj: Any) -> Dict[str, Any]:
    """Detached copy of a contract model, or {} when the object cannot describe itself."""
    to_dict = getattr(obj, "to_dict", None)
    data = to_dict() if callable(to_dict) else None
    return copy.deepcopy(data) if isinstance(data, dict) else {}


@dataclass(frozen=True)
class SourceInfo:
    """Immutable source media reference and metadata."""
    video_id: str
    source_path: str
    source_duration: float
    source_url: Optional[str] = None
    source_metadata: Dict[str, Any] = field(default_factory=dict)
    clip_start: float = 0.0
    clip_end: float = 0.0
    clip_duration: float = 0.0
    # True when source_path is an intermediate that already has its dead air removed.
    pre_pruned: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContentIntelligence:
    """Immutable creative and highlight decisions produced by intelligence modules."""
    candidate_id: str
    score: float
    rationale: str = ""
    transcript_segments: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    dead_air_intervals: Tuple[Tuple[float, float], ...] = field(default_factory=tuple)
    keep_intervals: Tuple[Tuple[float, float], ...] = field(default_factory=tuple)
    pruned_duration: float = 0.0
    confidence_breakdown: Dict[str, float] = field(default_factory=dict)
    hook_title: Optional[str] = None
    suggested_description: Optional[str] = None
    ai_metadata: Dict[str, Any] = field(default_factory=dict)
    # Lossless HighlightCandidate snapshot; empty for hand-written plans.
    candidate: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["transcript_segments"] = list(self.transcript_segments)
        d["dead_air_intervals"] = [list(i) for i in self.dead_air_intervals]
        d["keep_intervals"] = [list(i) for i in self.keep_intervals]
        return d


@dataclass(frozen=True)
class VisualInstructions:
    """Immutable visual layout, crop, overlay, and framing instructions."""
    layout_mode: str = "blur_background"
    aspect_ratio: str = "9:16"
    target_width: int = 1080
    target_height: int = 1920
    crop_window: Optional[Dict[str, Any]] = None
    face_tracking_params: Optional[Dict[str, Any]] = None
    broll_instructions: Optional[Tuple[Dict[str, Any], ...]] = None
    overlay_instructions: Optional[Tuple[Dict[str, Any], ...]] = None
    cta_instructions: Optional[Dict[str, Any]] = None
    outro_instructions: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.broll_instructions is not None:
            d["broll_instructions"] = list(self.broll_instructions)
        if self.overlay_instructions is not None:
            d["overlay_instructions"] = list(self.overlay_instructions)
        return d


@dataclass(frozen=True)
class PresentationInstructions:
    """Immutable subtitle styling and synchronized word delivery."""
    subtitles_enabled: bool = True
    subtitle_preset: str = "hormozi"
    font_family: str = "Montserrat"
    font_size: int = 16
    primary_color: str = "&H00FFFFFF"
    highlight_color: str = "&H0000FFFF"
    words: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    # Language, provider and model of the transcript the words came from.
    transcript_info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["words"] = list(self.words)
        return d


@dataclass(frozen=True)
class OutputConfiguration:
    """Immutable media encoding and target output parameters."""
    output_dir: str = "data/rendered_clips"
    output_filename: str = ""
    output_path: str = ""
    vcodec: str = "libx264"
    acodec: str = "aac"
    bitrate_kbps: Optional[int] = None  # None: quality is controlled by crf
    audio_bitrate_kbps: int = 192
    fps: int = 30
    gpu_enabled: bool = False
    crf: int = 22
    # Lossless RenderProfile snapshot; empty for hand-written plans.
    render_profile: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class JobPlan:
    """
    Immutable, serializable, and reproducible video render specification.
    Contains 100% of the instructions necessary for any ComputeProvider
    to produce the target clip without querying upstream intelligence.
    """
    plan_id: str
    video_id: str
    source: SourceInfo
    intelligence: ContentIntelligence
    visual: VisualInstructions
    presentation: PresentationInstructions
    output: OutputConfiguration
    schema_version: str = SCHEMA_VERSION
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "video_id": self.video_id,
            "created_at": self.created_at,
            "source": self.source.to_dict(),
            "intelligence": self.intelligence.to_dict(),
            "visual": self.visual.to_dict(),
            "presentation": self.presentation.to_dict(),
            "output": self.output.to_dict(),
        }

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    def compute_fingerprint(self) -> str:
        """SHA-256 of what will be rendered. Identity and build time are not part of it."""
        content = {k: v for k, v in self.to_dict().items() if k not in ("plan_id", "created_at")}
        canonical_json = json.dumps(content, sort_keys=True, default=str)
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> JobPlan:
        data = copy.deepcopy(data)
        version = str(data.get("schema_version", "1.0.0"))
        if version.split(".", 1)[0] != SCHEMA_VERSION.split(".", 1)[0]:
            raise ValueError(f"Unsupported JobPlan schema version '{version}' (this build reads {SCHEMA_VERSION}).")

        # Source
        src_raw = data.get("source", {})
        source = SourceInfo(
            video_id=src_raw.get("video_id", data.get("video_id", "")),
            source_path=src_raw.get("source_path", ""),
            source_duration=float(src_raw.get("source_duration", 0.0)),
            source_url=src_raw.get("source_url"),
            source_metadata=dict(src_raw.get("source_metadata", {})),
            clip_start=float(src_raw.get("clip_start", 0.0)),
            clip_end=float(src_raw.get("clip_end", 0.0)),
            clip_duration=float(src_raw.get("clip_duration", 0.0)),
            pre_pruned=bool(src_raw.get("pre_pruned", False)),
        )

        # Intelligence
        intel_raw = data.get("intelligence", {})
        segments_raw = intel_raw.get("transcript_segments", [])
        dead_air_raw = intel_raw.get("dead_air_intervals", [])
        keep_raw = intel_raw.get("keep_intervals", [])
        intelligence = ContentIntelligence(
            candidate_id=intel_raw.get("candidate_id", ""),
            score=float(intel_raw.get("score", 0.0)),
            rationale=intel_raw.get("rationale", ""),
            transcript_segments=tuple(dict(s) for s in segments_raw),
            dead_air_intervals=tuple(tuple(float(x) for x in interval) for interval in dead_air_raw),
            keep_intervals=tuple(tuple(float(x) for x in interval) for interval in keep_raw),
            pruned_duration=float(intel_raw.get("pruned_duration", 0.0)),
            confidence_breakdown=dict(intel_raw.get("confidence_breakdown", {})),
            hook_title=intel_raw.get("hook_title"),
            suggested_description=intel_raw.get("suggested_description"),
            ai_metadata=dict(intel_raw.get("ai_metadata", {})),
            candidate=dict(intel_raw.get("candidate", {})),
        )

        # Visual
        vis_raw = data.get("visual", {})
        broll_raw = vis_raw.get("broll_instructions")
        overlay_raw = vis_raw.get("overlay_instructions")
        visual = VisualInstructions(
            layout_mode=vis_raw.get("layout_mode", "blur_background"),
            aspect_ratio=vis_raw.get("aspect_ratio", "9:16"),
            target_width=int(vis_raw.get("target_width", 1080)),
            target_height=int(vis_raw.get("target_height", 1920)),
            crop_window=vis_raw.get("crop_window"),
            face_tracking_params=vis_raw.get("face_tracking_params"),
            broll_instructions=tuple(dict(b) for b in broll_raw) if broll_raw is not None else None,
            overlay_instructions=tuple(dict(o) for o in overlay_raw) if overlay_raw is not None else None,
            cta_instructions=vis_raw.get("cta_instructions"),
            outro_instructions=vis_raw.get("outro_instructions"),
        )

        # Presentation
        pres_raw = data.get("presentation", {})
        words_raw = pres_raw.get("words", [])
        presentation = PresentationInstructions(
            subtitles_enabled=bool(pres_raw.get("subtitles_enabled", True)),
            subtitle_preset=pres_raw.get("subtitle_preset", "hormozi"),
            font_family=pres_raw.get("font_family", "Montserrat"),
            font_size=int(pres_raw.get("font_size", 16)),
            primary_color=pres_raw.get("primary_color", "&H00FFFFFF"),
            highlight_color=pres_raw.get("highlight_color", "&H0000FFFF"),
            words=tuple(dict(w) for w in words_raw),
            transcript_info=dict(pres_raw.get("transcript_info", {})),
        )

        # Output
        out_raw = data.get("output", {})
        output = OutputConfiguration(
            output_dir=out_raw.get("output_dir", "data/rendered_clips"),
            output_filename=out_raw.get("output_filename", ""),
            output_path=out_raw.get("output_path", ""),
            vcodec=out_raw.get("vcodec", "libx264"),
            acodec=out_raw.get("acodec", "aac"),
            bitrate_kbps=int(out_raw["bitrate_kbps"]) if out_raw.get("bitrate_kbps") is not None else None,
            audio_bitrate_kbps=int(out_raw.get("audio_bitrate_kbps", 192)),
            fps=int(out_raw.get("fps", 30)),
            gpu_enabled=bool(out_raw.get("gpu_enabled", False)),
            crf=int(out_raw.get("crf", 22)),
            render_profile=dict(out_raw.get("render_profile", {})),
        )

        return cls(
            plan_id=data.get("plan_id", str(uuid.uuid4())),
            video_id=data.get("video_id", source.video_id),
            source=source,
            intelligence=intelligence,
            visual=visual,
            presentation=presentation,
            output=output,
            schema_version=data.get("schema_version", "1.0.0"),
            created_at=data.get("created_at", datetime.now(timezone.utc).isoformat()),
        )

    @classmethod
    def from_json(cls, json_str: str) -> JobPlan:
        data = json.loads(json_str)
        return cls.from_dict(data)

    @classmethod
    def build_from_candidate(
        cls,
        candidate: Any,
        source_path: str,
        transcript: Optional[Any] = None,
        profile: Optional[Any] = None,
        output_dir: str = "data/rendered_clips",
        source_metadata: Optional[Dict[str, Any]] = None,
        prune_result: Optional[Any] = None,
        broll_instructions: Optional[List[Dict[str, Any]]] = None,
        plan_id: Optional[str] = None,
        pre_pruned: bool = False,
    ) -> JobPlan:
        """
        Convenience factory to assemble a strongly typed JobPlan from pipeline artifacts.

        ``prune_result`` intervals are in source time and are instructions still to be applied.
        Pass ``pre_pruned=True`` when ``source_path`` already has them applied.
        """
        actual_plan_id = plan_id or f"plan-{candidate.candidate_id}-{uuid.uuid4().hex[:6]}"
        video_id = getattr(candidate, "video_id", None) or getattr(transcript, "video_id", "video")

        clip_start = getattr(candidate, "start_seconds", 0.0)
        clip_end = getattr(candidate, "end_seconds", 0.0)
        clip_dur = getattr(candidate, "duration_seconds", max(0.0, clip_end - clip_start))

        # Words extraction for presentation
        words_list: List[Dict[str, Any]] = []
        seg_list: List[Dict[str, Any]] = []
        transcript_info: Dict[str, Any] = {}
        if transcript and hasattr(transcript, "segments"):
            transcript_info = {
                "language": getattr(transcript, "language", "en"),
                "provider": getattr(transcript, "provider", ""),
                "model_version": getattr(transcript, "model_version", ""),
            }
            for s in transcript.segments:
                if getattr(s, "end", 0.0) <= clip_start or getattr(s, "start", 0.0) >= clip_end:
                    continue
                seg_dict = {
                    "segment_id": getattr(s, "segment_id", 0),
                    "start": getattr(s, "start", 0.0),
                    "end": getattr(s, "end", 0.0),
                    "text": getattr(s, "text", ""),
                    "speaker_tag": getattr(s, "speaker_tag", None),
                    # Kept per segment: ASR words can overrun their segment, so the pairing
                    # cannot be rebuilt from timestamps.
                    "words": [],
                }
                seg_list.append(seg_dict)
                for w in getattr(s, "words", []):
                    w_start = getattr(w, "start", 0.0)
                    w_end = getattr(w, "end", 0.0)
                    # Include words relevant to candidate window
                    if w_end >= clip_start and w_start <= clip_end:
                        word = {
                            "word": getattr(w, "word", ""),
                            "start": w_start,
                            "end": w_end,
                            "confidence": getattr(w, "confidence", 1.0),
                            "speaker_tag": getattr(w, "speaker_tag", None),
                        }
                        words_list.append(word)
                        seg_dict["words"].append(dict(word))

        # Dead air and prune telemetry
        dead_air: Tuple[Tuple[float, float], ...] = ()
        keep_int: Tuple[Tuple[float, float], ...] = ()
        pruned_dur = 0.0
        if prune_result:
            if not pre_pruned:
                dead_air = tuple((float(g.start), float(g.end)) for g in prune_result.dead_air_gaps)
                keep_int = tuple((float(start), float(end)) for start, end in prune_result.keep_intervals)
            pruned_dur = float(getattr(prune_result, "pruned_duration", 0.0))

        # Profile parameters
        vcodec = getattr(profile, "vcodec", "libx264")
        layout_mode = getattr(profile, "layout_mode", "blur_background")
        sub_preset = getattr(profile, "subtitle_preset", "hormozi")
        gpu_enabled = "nvenc" in vcodec.lower()

        cta_instructions = None
        if getattr(profile, "enable_cta", False):
            cta_instructions = {
                "enabled": True,
                "text": getattr(profile, "cta_text", "Subscribe for more"),
                "timing": getattr(profile, "cta_timing", "end"),
                "style": getattr(profile, "cta_style", "modern_pill"),
                "margin_bottom": getattr(profile, "cta_margin_bottom", 440),
            }

        outro_instructions = None
        if getattr(profile, "enable_outro_card", False):
            outro_instructions = {
                "enabled": True,
                "duration": getattr(profile, "outro_duration", 2.5),
                "channel_name": getattr(profile, "outro_channel_name", None),
            }

        source_duration = 0.0
        if source_metadata and "duration" in source_metadata:
            source_duration = float(source_metadata["duration"])
        elif transcript and hasattr(transcript, "duration_seconds"):
            source_duration = float(transcript.duration_seconds)

        return cls(
            plan_id=actual_plan_id,
            video_id=video_id,
            source=SourceInfo(
                video_id=video_id,
                source_path=source_path,
                source_duration=source_duration,
                source_metadata=copy.deepcopy(source_metadata or {}),
                clip_start=round(clip_start, 3),
                clip_end=round(clip_end, 3),
                clip_duration=round(clip_dur, 3),
                pre_pruned=pre_pruned,
            ),
            intelligence=ContentIntelligence(
                candidate_id=getattr(candidate, "candidate_id", actual_plan_id),
                score=float(getattr(candidate, "score", 0.0)),
                rationale=getattr(candidate, "rationale", ""),
                transcript_segments=tuple(seg_list),
                dead_air_intervals=dead_air,
                keep_intervals=keep_int,
                pruned_duration=round(pruned_dur, 3),
                confidence_breakdown={
                    k: v for k, v in _snapshot(getattr(candidate, "breakdown", None)).items()
                    if isinstance(v, (int, float))
                },
                hook_title=getattr(candidate, "hook_title", None),
                suggested_description=getattr(candidate, "suggested_description", None),
                ai_metadata=copy.deepcopy(dict(getattr(candidate, "ai_metadata", {}))),
                candidate=_snapshot(candidate),
            ),
            visual=VisualInstructions(
                layout_mode=layout_mode,
                aspect_ratio=getattr(profile, "aspect_ratio", "9:16"),
                target_width=getattr(profile, "width", 1080),
                target_height=getattr(profile, "height", 1920),
                crop_window=getattr(candidate, "crop_window", None),
                broll_instructions=tuple(broll_instructions) if broll_instructions else None,
                cta_instructions=cta_instructions,
                outro_instructions=outro_instructions,
            ),
            presentation=PresentationInstructions(
                subtitles_enabled=bool(getattr(profile, "burn_subtitles", True)),
                subtitle_preset=sub_preset,
                words=tuple(words_list),
                transcript_info=transcript_info,
            ),
            output=OutputConfiguration(
                # The provider names the file inside output_dir and reports the real path.
                output_dir=output_dir,
                vcodec=vcodec,
                acodec=getattr(profile, "acodec", "aac"),
                fps=int(getattr(profile, "fps", 30)),
                crf=int(getattr(profile, "crf", 22)),
                gpu_enabled=gpu_enabled,
                render_profile=_snapshot(profile),
            ),
        )
