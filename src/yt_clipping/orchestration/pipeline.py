"""
End-to-End Orchestrated Clipping Pipeline.
Coordinates independent lifecycle stages: Ingestion, Rights, Intelligence, Compute Execution,
Quality Assurance, and Publishing Handoff with checkpoint recovery.
"""

from __future__ import annotations
from typing import Optional, List, Dict, Any, Tuple
import uuid
import os
import subprocess
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

from ..contracts.models import (
    ClipJob,
    JobStage,
    JobStatus,
    RenderProfile,
    HighlightCandidate,
    Transcript,
    TranscriptSegment,
    WordTimestamp,
    ComplianceProfile,
    RightsManifest,
    RenderedClip,
    QAReport,
    HandoffReceipt,
)
from ..contracts.interfaces import (
    RightsPolicy,
    AssetProvider,
    Transcriber,
    HighlightDetector,
    HighlightScorer,
    Renderer,
    QualityVerifier,
    HandoffPublisher,
    RightsPolicyViolationError,
)
from .state_machine import JobJournal
from ..config import is_legal_officer_enabled
from ..discovery.heatmap import HeatmapAnalyzer
from ..detection.segmenter import suppress_overlapping_candidates
from ..detection.short_viability import ShortViabilityValidator
from ..scoring.metadata_generator import MetadataGenerator
from ..detection.deadair import DeadAirPruner, PruneResult
from ..rendering.b_roll import BRollOverlayEngine, BRollConfig, BRollOverlayResult
from ..scoring.visual_director import VisualCreativeDirector, VisualInterventionDecision
from ..rendering.renderer import RenderingError
from ..utils.file_ops import safe_remove

# Modular Architectural Contracts and Stages
from .job_plan import JobPlan
from .compute import (
    ComputeProvider,
    LocalComputeProvider,
    RenderResult,
    HealthStatus,
    get_compute_provider,
)
from .stages import (
    RightsStage,
    IntelligenceStage,
    RenderStage,
    ValidationStage,
    HandoffStage,
)


def remap_transcript_for_keep_intervals(
    transcript: Transcript,
    keep_intervals: List[Tuple[float, float]],
    candidate_start: float = 0.0,
) -> Transcript:
    """
    Constructs a new continuous Transcript relative to 0.0 with timestamps shifted
    to account for excised dead-air intervals.
    """
    remapped_segments: List[TranscriptSegment] = []
    current_time_offset = 0.0

    interval_mappings = []
    for k_start, k_end in keep_intervals:
        dur = k_end - k_start
        interval_mappings.append((k_start, k_end, current_time_offset))
        current_time_offset += dur

    for seg in transcript.segments:
        new_words: List[WordTimestamp] = []
        for w in seg.words:
            w_mid = (w.start + w.end) / 2.0
            for k_start, k_end, out_offset in interval_mappings:
                if k_start <= w_mid <= k_end:
                    s_rel = out_offset + (max(w.start, k_start) - k_start)
                    e_rel = out_offset + (min(w.end, k_end) - k_start)
                    if e_rel <= s_rel:
                        continue
                    new_words.append(
                        WordTimestamp(
                            word=w.word,
                            start=round(s_rel, 3),
                            end=round(e_rel, 3),
                            confidence=w.confidence,
                            speaker_tag=w.speaker_tag,
                        )
                    )
                    break

        if new_words:
            remapped_segments.append(
                TranscriptSegment(
                    segment_id=len(remapped_segments) + 1,
                    start=new_words[0].start,
                    end=new_words[-1].end,
                    text=" ".join(w.word for w in new_words),
                    words=new_words,
                    speaker_tag=seg.speaker_tag,
                )
            )

    return Transcript(
        video_id=transcript.video_id,
        language=transcript.language,
        duration_seconds=round(current_time_offset, 3),
        text=" ".join(s.text for s in remapped_segments),
        segments=remapped_segments,
    )


# A word cut by a clip boundary with less than this share of it inside the clip is
# left out rather than pulled in whole: a clip should not open on the last word of
# the previous sentence or close on the first word ("And") of the next.
_MOSTLY_OUTSIDE = 0.4
_PRE_ROLL = 0.10
_TAIL = 0.25
SHORTS_MAX_DURATION = 60.0


def enforce_max_duration(
    candidate: HighlightCandidate,
    max_duration: Optional[float],
    transcript: Optional[Transcript] = None,
) -> HighlightCandidate:
    """Hard-caps a candidate to ``max_duration`` seconds (e.g. 60 s for Shorts).

    Prefers ending cleanly on the last complete word inside the cap; falls back
    to a hard time clamp when no word fits.
    """
    if max_duration is None or max_duration <= 0:
        return candidate
    cap = float(max_duration)
    if (candidate.end_seconds - candidate.start_seconds) <= cap + 1e-6:
        candidate.duration_seconds = round(candidate.end_seconds - candidate.start_seconds, 2)
        return candidate

    limit_end = candidate.start_seconds + cap
    new_end = limit_end
    if transcript and transcript.segments:
        fitting_ends = [
            w.end
            for seg in transcript.segments
            for w in seg.words
            if candidate.start_seconds < w.end <= limit_end
        ]
        # Keep the clean word ending if it doesn't throw away more than 5 s.
        if fitting_ends and (max(fitting_ends) - candidate.start_seconds) >= max(1.0, cap - 5.0):
            new_end = max(fitting_ends)

    candidate.end_seconds = round(min(new_end, limit_end), 2)
    # Guard against float rounding pushing duration to 60.01s.
    if candidate.end_seconds - candidate.start_seconds > cap:
        candidate.end_seconds = round(candidate.end_seconds - 0.01, 2)
    candidate.duration_seconds = round(max(0.0, candidate.end_seconds - candidate.start_seconds), 2)
    return candidate


def apply_pacing_polish(
    candidate: HighlightCandidate,
    transcript: Transcript,
    max_duration: Optional[float] = None,
) -> HighlightCandidate:
    """
    Broadcast Hook Pacing Polish & Word Boundary Protection:
    1. Trims leading dead air > 0.15s down to ~0.10s preceding speech onset.
    2. Protects speech onset against mid-word truncation if cut boundary starts inside a word.
    3. Protects outro boundary against mid-word truncation.
    4. Trims excessive trailing dead air (> 0.40s) down to ~0.25s for clean fade transitions.
    5. When ``max_duration`` is set, trims added tail/pre-roll first and hard-caps the clip.

    A boundary word mostly outside the clip is dropped instead of completed, and the
    pre-roll and tail never reach into the neighbouring words.
    """
    all_words: List[WordTimestamp] = [w for s in transcript.segments for w in s.words]
    inside = [i for i, w in enumerate(all_words)
              if w.end > candidate.start_seconds and w.start < candidate.end_seconds]
    if not inside:
        return enforce_max_duration(candidate, max_duration, transcript)

    def share_inside(w: WordTimestamp) -> float:
        length = w.end - w.start
        if length <= 0:
            return 1.0
        return (min(w.end, candidate.end_seconds) - max(w.start, candidate.start_seconds)) / length

    first, last = inside[0], inside[-1]
    if first < last and all_words[first].start < candidate.start_seconds and share_inside(all_words[first]) < _MOSTLY_OUTSIDE:
        first += 1
    if last > first and candidate.end_seconds < all_words[last].end and share_inside(all_words[last]) < _MOSTLY_OUTSIDE:
        last -= 1

    first_w, last_w = all_words[first], all_words[last]
    prev_end = max((w.end for w in all_words[:first] if w.end <= first_w.start), default=0.0)
    next_start = min((w.start for w in all_words[last + 1:] if w.start >= last_w.end), default=float("inf"))

    if first_w.start < candidate.start_seconds or first_w.start - candidate.start_seconds > 0.15 \
            or candidate.start_seconds < prev_end:
        candidate.start_seconds = round(max(0.0, prev_end, first_w.start - _PRE_ROLL), 2)

    if candidate.end_seconds < last_w.end:
        candidate.end_seconds = round(last_w.end, 2)
    elif candidate.end_seconds - last_w.end > 0.40 or candidate.end_seconds > next_start:
        candidate.end_seconds = round(max(last_w.end, min(last_w.end + _TAIL, next_start)), 2)

    # Give back optional tail / pre-roll padding before cutting any spoken word.
    if max_duration is not None and max_duration > 0:
        cap = float(max_duration)
        if candidate.end_seconds - candidate.start_seconds > cap and candidate.end_seconds > last_w.end:
            excess = (candidate.end_seconds - candidate.start_seconds) - cap
            candidate.end_seconds = round(max(last_w.end, candidate.end_seconds - excess), 2)
        if candidate.end_seconds - candidate.start_seconds > cap and candidate.start_seconds < first_w.start:
            excess = (candidate.end_seconds - candidate.start_seconds) - cap
            candidate.start_seconds = round(min(first_w.start, candidate.start_seconds + excess), 2)
        enforce_max_duration(candidate, cap, transcript)
    else:
        candidate.duration_seconds = round(candidate.end_seconds - candidate.start_seconds, 2)
    return candidate


class ClippingPipeline:
    """
    Coordinates the full clipping intelligence lifecycle.
    Wires independent stages: Rights, Intelligence, Compute Execution, QA Validation, and Handoff.
    """

    def __init__(
        self,
        rights_policy: RightsPolicy,
        asset_provider: AssetProvider,
        transcriber: Transcriber,
        detector: HighlightDetector,
        scorer: HighlightScorer,
        renderer: Renderer,
        verifier: QualityVerifier,
        publisher: HandoffPublisher,
        journal: Optional[JobJournal] = None,
        heatmap_analyzer: Optional[HeatmapAnalyzer] = None,
        metadata_generator: Optional[MetadataGenerator] = None,
        viability_validator: Optional[ShortViabilityValidator] = None,
        dead_air_pruner: Optional[DeadAirPruner] = None,
        b_roll_engine: Optional[BRollOverlayEngine] = None,
        visual_director: Optional[VisualCreativeDirector] = None,
        output_dir: str = "data/rendered_clips",
        compliance_profile: Optional[ComplianceProfile] = None,
        compute_provider: Optional[ComputeProvider] = None,
    ):
        self.rights_policy = rights_policy
        self.asset_provider = asset_provider
        self.transcriber = transcriber
        self.detector = detector
        self.scorer = scorer
        self.renderer = renderer
        self.verifier = verifier
        self.publisher = publisher
        self.journal = journal or JobJournal()
        self.heatmap_analyzer = heatmap_analyzer or HeatmapAnalyzer()
        self.metadata_generator = metadata_generator or MetadataGenerator()
        self.viability_validator = viability_validator or ShortViabilityValidator()
        self.dead_air_pruner = dead_air_pruner or DeadAirPruner()
        self.b_roll_engine = b_roll_engine or BRollOverlayEngine()
        self.visual_director = visual_director or VisualCreativeDirector()
        self.output_dir = output_dir

        if compliance_profile is not None:
            self.compliance_profile = compliance_profile
        else:
            prof_raw = os.getenv("COMPLIANCE_PROFILE", ComplianceProfile.REVIEW_REQUIRED.value)
            try:
                self.compliance_profile = ComplianceProfile(prof_raw)
            except ValueError:
                self.compliance_profile = ComplianceProfile.REVIEW_REQUIRED

        # Pluggable ComputeProvider (defaults to LocalComputeProvider wrapping self.renderer)
        self.compute_provider = compute_provider or LocalComputeProvider(renderer=self.renderer)

        # Decomposed Stages
        self.rights_stage = RightsStage(
            rights_policy=self.rights_policy,
            compliance_profile=self.compliance_profile,
        )
        self.intelligence_stage = IntelligenceStage(
            transcriber=self.transcriber,
            detector=self.detector,
            scorer=self.scorer,
            heatmap_analyzer=self.heatmap_analyzer,
            metadata_generator=self.metadata_generator,
            viability_validator=self.viability_validator,
            dead_air_pruner=self.dead_air_pruner,
            visual_director=self.visual_director,
        )
        self.render_stage = RenderStage(
            compute_provider=self.compute_provider,
            b_roll_engine=self.b_roll_engine,
            output_dir=self.output_dir,
        )
        risk_db = getattr(getattr(self.rights_policy, "db", None), "db_path", None) or getattr(
            getattr(self.journal, "db", None), "db_path", None
        )
        self.validation_stage = ValidationStage(
            verifier=self.verifier,
            risk_db_path=risk_db,
        )
        self.handoff_stage = HandoffStage(
            publisher=self.publisher,
        )

    def _assert_rights_valid(self, video_id: str, stage: str) -> RightsManifest:
        """Enforces fresh DB-backed rights verification at pipeline boundary."""
        return self.rights_stage.execute(video_id=video_id, stage_name=stage)

    def reconcile_job_checkpoints(self, job: ClipJob) -> None:
        """
        Validates on-disk artifacts for each recorded stage in sequential order.
        If any stage's artifact is missing, corrupted, or altered, invalidates that stage
        and all subsequent checkpoints so stale results are never erroneously reused.
        """
        stages_order = [
            JobStage.RIGHTS_CHECKED,
            JobStage.ASSET_INGESTED,
            JobStage.TRANSCRIBED,
            JobStage.SEGMENTED,
            JobStage.SCORED,
            JobStage.REVIEWED,
            JobStage.RENDERED,
            JobStage.QA_VERIFIED,
            JobStage.HANDED_OFF,
        ]

        def invalidate_from(stage_idx: int) -> None:
            for s in stages_order[stage_idx:]:
                if s.value in job.checkpoints:
                    del job.checkpoints[s.value]
            if stage_idx <= stages_order.index(JobStage.SCORED):
                job.candidate = None
            if stage_idx <= stages_order.index(JobStage.RENDERED):
                job.rendered_clip = None
            if stage_idx <= stages_order.index(JobStage.QA_VERIFIED):
                job.qa_report = None
            if stage_idx <= stages_order.index(JobStage.HANDED_OFF):
                job.handoff_receipt = None

        if JobStage.RIGHTS_CHECKED.value in job.checkpoints:
            if self.rights_policy:
                try:
                    job.rights_manifest = self.rights_policy.check_rights(job.video_id)
                except Exception:
                    job.rights_manifest = None
            if not job.rights_manifest or (self.rights_policy and not self.rights_policy.verify_rights(job.rights_manifest)):
                invalidate_from(0)
                return

        if JobStage.ASSET_INGESTED.value in job.checkpoints:
            cp_data = job.checkpoints[JobStage.ASSET_INGESTED.value].get("data", {})
            p = cp_data.get("asset_path")
            if not p or not os.path.exists(p) or os.path.getsize(p) == 0:
                invalidate_from(1)
                return

        if JobStage.TRANSCRIBED.value in job.checkpoints:
            cached_t = self.transcriber.load_from_cache(job.video_id)
            if not cached_t or (not cached_t.segments and cached_t.duration_seconds <= 0):
                invalidate_from(2)
                return

        if JobStage.SCORED.value in job.checkpoints:
            if not job.candidate:
                invalidate_from(3)
                return

        if JobStage.RENDERED.value in job.checkpoints:
            if not job.rendered_clip or not job.rendered_clip.file_path:
                invalidate_from(6)
                return
            clip_path = job.rendered_clip.file_path
            if not os.path.exists(clip_path) or os.path.getsize(clip_path) < 100:
                invalidate_from(6)
                return

        if JobStage.QA_VERIFIED.value in job.checkpoints:
            if not job.qa_report or job.qa_report.status == "FAILED":
                invalidate_from(7)
                return

    def generate_plan(
        self,
        video_id: str,
        profile: Optional[RenderProfile] = None,
        auto_approve_threshold: float = 65.0,
        job_id: Optional[str] = None,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
        enable_deadair_pruning: bool = False,
        enable_broll: bool = False,
        broll_assets_dir: Optional[str] = None,
    ) -> JobPlan:
        """
        Executes intelligence pipeline up to JobPlan synthesis without invoking compute.
        Returns the immutable JobPlan specification.
        """
        job = self.process_video(
            video_id=video_id,
            profile=profile,
            auto_approve_threshold=auto_approve_threshold,
            job_id=job_id,
            min_duration=min_duration,
            max_duration=max_duration,
            enable_deadair_pruning=enable_deadair_pruning,
            enable_broll=enable_broll,
            broll_assets_dir=broll_assets_dir,
            plan_only=True,
        )
        if not job.job_plan:
            raise RuntimeError(f"Failed to generate JobPlan for video {video_id}")
        return job.job_plan

    def process_video(
        self,
        video_id: str,
        profile: Optional[RenderProfile] = None,
        dry_run: bool = True,
        auto_approve_threshold: float = 65.0,
        job_id: Optional[str] = None,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
        enable_deadair_pruning: bool = False,
        enable_broll: bool = False,
        broll_assets_dir: Optional[str] = None,
        plan_only: bool = False,
    ) -> ClipJob:
        """
        Executes the full pipeline for a video ID.
        Resumes from existing checkpoint if available.
        """
        render_profile = profile or RenderProfile()
        actual_job_id = job_id or f"job-{video_id}-{uuid.uuid4().hex[:8]}"

        job = self.journal.get_job(actual_job_id)
        if not job:
            job = ClipJob(
                job_id=actual_job_id,
                video_id=video_id,
                current_stage=JobStage.DISCOVERED,
                status=JobStatus.IN_PROGRESS,
            )
            self.journal.save_job(job)
        else:
            if isinstance(job.job_plan, dict):
                try:
                    job.job_plan = JobPlan.from_dict(job.job_plan)
                except (ValueError, TypeError, KeyError) as exc:
                    logger.warning(f"Discarding unreadable JobPlan of job '{actual_job_id}': {exc}")
                    job.job_plan = None
            if plan_only and JobStage.RENDERED.value in job.checkpoints:
                # Planning must not disturb a job that already produced a clip.
                if not job.job_plan:
                    raise RuntimeError(f"Job '{actual_job_id}' is already rendered and has no stored JobPlan.")
                return job
            job.status = JobStatus.IN_PROGRESS
            job.error_message = None
            self.reconcile_job_checkpoints(job)

        try:
            # Stage 1: Rights Policy Check
            try:
                manifest = self._assert_rights_valid(video_id, stage="rights_preflight")
            except RightsPolicyViolationError as exc:
                self.journal.mark_failed(job, str(exc))
                raise
            job.rights_manifest = manifest

            self.journal.record_stage_checkpoint(
                job, JobStage.RIGHTS_CHECKED, {"rights_id": manifest.rights_id, "basis": manifest.basis.value}
            )

            # Stage 2: Asset Resolution & Preflight Probe
            asset_path = None
            probe_info = None
            if JobStage.ASSET_INGESTED.value in job.checkpoints:
                prev_data = job.checkpoints[JobStage.ASSET_INGESTED.value].get("data", {})
                candidate_path = prev_data.get("asset_path")
                if candidate_path and os.path.exists(candidate_path) and os.path.getsize(candidate_path) > 0:
                    asset_path = candidate_path
                    probe_info = {"duration": prev_data.get("duration", 60.0), "sha256": prev_data.get("sha256", "")}

            if not asset_path:
                try:
                    asset_path = self.asset_provider.resolve_asset(video_id, manifest)
                except FileNotFoundError:
                    asset_path = self.asset_provider.download_asset(video_id, manifest)
                probe_info = self.asset_provider.probe_asset(asset_path)
                self.journal.record_stage_checkpoint(
                    job,
                    JobStage.ASSET_INGESTED,
                    {
                        "asset_path": asset_path,
                        "sha256": probe_info.get("sha256"),
                        "duration": probe_info.get("duration", 0.0),
                    },
                )

            # Stage 3: Transcription
            manifest = self._assert_rights_valid(video_id, stage="transcription")
            job.rights_manifest = manifest
            transcript = None
            if JobStage.TRANSCRIBED.value in job.checkpoints:
                transcript = self.transcriber.load_from_cache(video_id)

            if not transcript:
                transcript = self.intelligence_stage.transcribe(asset_path, video_id)
                self.journal.record_stage_checkpoint(
                    job,
                    JobStage.TRANSCRIBED,
                    {"num_segments": len(transcript.segments), "duration": transcript.duration_seconds},
                )

            # Stage 4 & 5: Candidate Detection, Scoring, & Deduplication
            manifest = self._assert_rights_valid(video_id, stage="segmentation_scoring")
            job.rights_manifest = manifest
            top_candidate = None
            if JobStage.SCORED.value in job.checkpoints and job.candidate:
                top_candidate = job.candidate
            else:
                heatmap_data = self.intelligence_stage.extract_heatmap(
                    video_id=video_id,
                    duration_seconds=transcript.duration_seconds,
                    transcript=transcript,
                    min_duration=min_duration or 15.0,
                    max_duration=max_duration or 60.0,
                )

                candidates = self.intelligence_stage.detect(
                    transcript,
                    min_duration=min_duration,
                    max_duration=max_duration,
                    heatmap_data=heatmap_data,
                )
                if not candidates:
                    raise RuntimeError(
                        f"No valid highlight moments detected for video '{video_id}' within duration bounds."
                    )
                self.journal.record_stage_checkpoint(
                    job, JobStage.SEGMENTED, {"num_candidates": len(candidates)}
                )

                top_candidate = self.intelligence_stage.select_top(
                    self.intelligence_stage.score(candidates, transcript, heatmap_data)
                )
                job.candidate = top_candidate
                self.journal.record_stage_checkpoint(
                    job,
                    JobStage.SCORED,
                    {
                        "top_candidate_id": top_candidate.candidate_id,
                        "score": top_candidate.score,
                        "rationale": top_candidate.rationale,
                        "heatmap_source": heatmap_data.source if heatmap_data else "NONE",
                    },
                )

            # Stage 5b: AI Metadata & Alternative Hooks
            if self.metadata_generator and transcript:
                try:
                    meta = self.metadata_generator.generate_metadata(top_candidate, transcript)
                    if meta.title:
                        top_candidate.hook_title = meta.title
                    if meta.description:
                        top_candidate.suggested_description = meta.description
                    top_candidate.ai_metadata = meta.to_dict()
                except Exception:
                    pass

            # Stage 5c: Ingest Discovered Attribution & Virality Metadata
            try:
                db_m = getattr(self.journal, "db", None)
                if db_m and top_candidate:
                    conn = db_m.get_connection()
                    try:
                        cur = conn.execute(
                            "SELECT attribution_text, hourly_velocity, velocity_multiplier, virality_classification FROM discovered_uploads WHERE video_id = ?",
                            (video_id,),
                        )
                        d_row = cur.fetchone()
                        if d_row:
                            d_attr, d_vel, d_mult, d_class = d_row
                            if d_attr and d_attr not in (top_candidate.suggested_description or ""):
                                top_candidate.suggested_description = f"{top_candidate.suggested_description or ''}\n\n{d_attr}".strip()
                    finally:
                        conn.close()
            except Exception:
                pass

            return self._process_candidate_lifecycle(
                job=job,
                candidate=top_candidate,
                transcript=transcript,
                asset_path=asset_path,
                probe_info=probe_info,
                manifest=manifest,
                render_profile=render_profile,
                auto_approve_threshold=auto_approve_threshold,
                dry_run=dry_run,
                enable_deadair_pruning=enable_deadair_pruning,
                enable_broll=enable_broll,
                broll_assets_dir=broll_assets_dir,
                plan_only=plan_only,
                max_duration=max_duration,
            )

        except Exception as e:
            if job.status != JobStatus.FAILED:
                self.journal.mark_failed(job, str(e))
            raise

    def _process_candidate_lifecycle(
        self,
        job: ClipJob,
        candidate: HighlightCandidate,
        transcript: Transcript,
        asset_path: str,
        probe_info: Optional[Dict[str, Any]],
        manifest: Optional[Any],
        render_profile: RenderProfile,
        auto_approve_threshold: float,
        dry_run: bool,
        enable_deadair_pruning: bool,
        enable_broll: bool,
        broll_assets_dir: Optional[str],
        plan_only: bool = False,
        max_duration: Optional[float] = None,
    ) -> ClipJob:
        job.candidate = candidate

        # Stage 6: Review / Approval Gate (Stand-Alone Short Viability Check)
        viability_checkpoint = self.intelligence_stage.evaluate_viability(
            candidate=candidate,
            transcript=transcript,
            auto_approve_threshold=auto_approve_threshold,
        )

        # Stage 6b: Broadcast Hook Pacing Polish & Word Boundary Protection
        if getattr(render_profile, "enable_pacing_polish", False) and transcript and not enable_deadair_pruning:
            candidate = apply_pacing_polish(candidate, transcript, max_duration=max_duration)
        elif max_duration is not None:
            candidate = enforce_max_duration(candidate, max_duration, transcript=transcript)

        self.journal.record_stage_checkpoint(
            job, JobStage.REVIEWED, viability_checkpoint
        )

        # Validate candidate bounds against actual source duration prior to rendering
        source_dur = probe_info.get("duration", transcript.duration_seconds) if probe_info else transcript.duration_seconds
        if not candidate.validate_bounds(source_dur):
            err = (
                f"Candidate '{candidate.candidate_id}' bounds [{candidate.start_seconds:.2f}, {candidate.end_seconds:.2f}] "
                f"exceed or violate source media duration {source_dur:.2f}s."
            )
            self.journal.mark_failed(job, err)
            raise ValueError(err)

        # Stage 7: Vertical Video Rendering (with checkpoint resumption & fresh rights re-check)
        manifest = self._assert_rights_valid(job.video_id, stage="rendering")
        job.rights_manifest = manifest
        rendered_clip = None
        if JobStage.RENDERED.value in job.checkpoints and job.rendered_clip:
            if os.path.exists(job.rendered_clip.file_path) and os.path.getsize(job.rendered_clip.file_path) > 0:
                rendered_clip = job.rendered_clip

        if not rendered_clip:
            active_source_path = asset_path
            active_candidate = candidate
            active_transcript = transcript
            deadair_telemetry = None
            prune_res = None
            pruning_succeeded = False

            # Pre-render micro-jump-cuts via DeadAirPruner if enabled
            if enable_deadair_pruning and self.dead_air_pruner and transcript:
                prune_res = self.dead_air_pruner.prune_candidate(candidate, transcript)
                deadair_telemetry = prune_res.to_dict()
                worthwhile = prune_res.keep_intervals and (
                    candidate.duration_seconds - prune_res.pruned_duration > 0.1
                )
                if not worthwhile:
                    prune_res = None
                # A plan-only run describes the cut instead of executing it.
                elif not plan_only:
                    pruned_tmp_path = os.path.join(self.output_dir, f"pruned_{candidate.candidate_id}.mp4")
                    os.makedirs(self.output_dir, exist_ok=True)
                    v_expr, a_expr = self.dead_air_pruner.generate_select_expressions(
                        prune_res.keep_intervals, offset_seconds=0.0
                    )
                    if os.path.exists(asset_path) and os.path.getsize(asset_path) > 1000:
                        cut_cmd = [
                            "ffmpeg", "-y", "-i", asset_path,
                            "-filter_complex", f"[0:v]{v_expr}[v];[0:a]{a_expr},atrim=0:{prune_res.pruned_duration:.3f},asetpts=PTS-STARTPTS[a]",
                            "-map", "[v]", "-map", "[a]",
                            "-t", f"{prune_res.pruned_duration:.3f}",
                            "-c:v", "libx264", "-preset", "ultrafast",
                            "-c:a", "aac",
                            pruned_tmp_path,
                        ]
                        try:
                            res = subprocess.run(cut_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                            if res.returncode == 0 and os.path.exists(pruned_tmp_path) and os.path.getsize(pruned_tmp_path) > 1000:
                                pruning_succeeded = True
                                active_source_path = pruned_tmp_path
                            else:
                                if os.path.exists(pruned_tmp_path):
                                    safe_remove(pruned_tmp_path)
                        except Exception as exc:
                            logger.warning(f"Dead-air pruning failed during FFmpeg cut: {exc}")
                            if os.path.exists(pruned_tmp_path):
                                safe_remove(pruned_tmp_path)

                    if pruning_succeeded:
                        candidate.start_seconds = 0.0
                        candidate.end_seconds = prune_res.pruned_duration
                        candidate.duration_seconds = prune_res.pruned_duration
                        active_transcript = remap_transcript_for_keep_intervals(
                            transcript,
                            prune_res.keep_intervals,
                            candidate_start=0.0,
                        )
                    else:
                        prune_res = None
                        logger.info(
                            f"Dead-air pruning bypassed or failed for candidate '{candidate.candidate_id}'. "
                            f"Preserving original bounds [{candidate.start_seconds:.2f}, {candidate.end_seconds:.2f}] and source path."
                        )

            # Generate JobPlan: portable, immutable contract between intelligence and compute
            # Only intervals that were applied, or that a plan-only run leaves to do, are described.
            plan_source_dur = prune_res.pruned_duration if pruning_succeeded else source_dur
            job_plan = self.intelligence_stage.generate_plan(
                candidate=candidate,
                source_path=active_source_path,
                transcript=active_transcript,
                profile=render_profile,
                output_dir=self.output_dir,
                source_metadata={**(job.source_metadata or {}), "duration": plan_source_dur},
                prune_result=prune_res,
                plan_id=f"plan-{candidate.candidate_id}",
                pre_pruned=pruning_succeeded,
            )
            job.job_plan = job_plan

            if plan_only:
                # Nothing was rendered, so the job is waiting for a person, not finished.
                job.status = JobStatus.REVIEW_REQUIRED
                self.journal.record_stage_checkpoint(
                    job,
                    JobStage.REVIEWED,
                    {
                        **viability_checkpoint,
                        "plan_id": job_plan.plan_id,
                        "plan_fingerprint": job_plan.compute_fingerprint(),
                        "dry_run_plan": True,
                    },
                )
                return job

            # Execute rendering via pluggable ComputeProvider / RenderStage
            try:
                render_result = self.render_stage.execute(
                    plan=job_plan,
                    enable_broll=enable_broll,
                    broll_assets_dir=broll_assets_dir,
                )
            finally:
                # Clean up pruned temp file if one was produced
                if active_source_path != asset_path and os.path.exists(active_source_path):
                    safe_remove(active_source_path)

            if not render_result.success:
                raise RenderingError(f"Rendering failed: {render_result.error_message}")

            rendered_clip = render_result.to_rendered_clip()
            job.rendered_clip = rendered_clip

            checkpoint_payload = {
                "clip_id": rendered_clip.clip_id,
                "file_path": rendered_clip.file_path,
                "sha256": rendered_clip.file_hash,
                "plan_fingerprint": job_plan.compute_fingerprint(),
                "compute_provider": render_result.provider_name,
            }
            if deadair_telemetry:
                checkpoint_payload["deadair_pruned"] = deadair_telemetry
            if "broll_overlay" in render_result.telemetry:
                checkpoint_payload["broll_overlay"] = render_result.telemetry["broll_overlay"]

            self.journal.record_stage_checkpoint(
                job,
                JobStage.RENDERED,
                checkpoint_payload,
            )

        # Stage 8: Post-Render Quality Assurance Verification (with checkpoint resumption)
        qa_report = None
        if JobStage.QA_VERIFIED.value in job.checkpoints and job.qa_report and job.qa_report.status != "FAILED":
            qa_report = job.qa_report

        if not qa_report:
            qa_report = self.validation_stage.verify(rendered_clip, candidate)
            job.qa_report = qa_report
            if qa_report.status == "FAILED":
                err = f"QA verification failed for clip '{rendered_clip.clip_id}': {qa_report.errors}"
                self.journal.mark_failed(job, err)
                raise RuntimeError(err)

            qa_checkpoint = {
                "qa_status": qa_report.status,
                "errors": qa_report.errors,
                "warnings": qa_report.warnings,
            }
            audio_risk = self.validation_stage.audit_audio(
                rendered_clip,
                video_id=job.video_id,
                source_metadata=job.source_metadata,
                dry_run=dry_run,
            )
            if audio_risk is not None:
                qa_checkpoint["audio_risk"] = audio_risk
            self.journal.record_stage_checkpoint(
                job, JobStage.QA_VERIFIED, qa_checkpoint
            )

        # Stage 9: Autopost Handoff (with checkpoint resumption & fresh rights re-check)
        manifest = self._assert_rights_valid(job.video_id, stage="publishing_handoff")
        job.rights_manifest = manifest
        handoff_receipt = None
        if JobStage.HANDED_OFF.value in job.checkpoints and job.handoff_receipt:
            handoff_receipt = job.handoff_receipt
        else:
            handoff_receipt = self.handoff_stage.execute(
                rendered_clip=rendered_clip,
                candidate=candidate,
                rights_manifest=manifest,
                qa_report=qa_report,
                dry_run=dry_run,
            )
            job.handoff_receipt = handoff_receipt

        terminal_success = {"DELIVERED", "DRY_RUN_SIMULATED", "DUPLICATE_SKIPPED"}
        async_accepted = {"QUEUED", "SCHEDULED", "PENDING_APPROVAL", "SUBMITTED", "PROCESSING", "ACCEPTED"}

        if handoff_receipt.status in terminal_success or handoff_receipt.status in async_accepted:
            job.current_stage = JobStage.HANDED_OFF
            job.status = JobStatus.SUCCEEDED
            job.error_message = None
        else:
            job.status = JobStatus.FAILED
            job.error_message = f"Handoff returned status '{handoff_receipt.status}'."

        self.journal.record_stage_checkpoint(
            job,
            JobStage.HANDED_OFF,
            {"receipt_id": handoff_receipt.receipt_id, "status": handoff_receipt.status, "dry_run": dry_run},
        )

        return job

    def process_video_multi(
        self,
        video_id: str,
        max_clips: int = 3,
        profile: Optional[RenderProfile] = None,
        dry_run: bool = True,
        auto_approve_threshold: float = 65.0,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
        enable_deadair_pruning: bool = False,
        enable_broll: bool = False,
        broll_assets_dir: Optional[str] = None,
        candidate_window: Optional[Tuple[float, float]] = None,
    ) -> List[ClipJob]:
        """
        Extracts, ranks, and renders up to max_clips distinct, non-overlapping
        viral moments from a single source video.

        ``candidate_window`` (start, end) renders only the scored candidate that best
        overlaps that window: the moment the user picked in the studio, not the top-ranked one.
        """
        render_profile = profile or RenderProfile()
        manifest = self._assert_rights_valid(video_id, stage="batch_render_preflight")

        try:
            asset_path = self.asset_provider.resolve_asset(video_id, manifest)
        except FileNotFoundError:
            asset_path = self.asset_provider.download_asset(video_id, manifest)

        probe_info = None
        try:
            probe_info = self.asset_provider.probe_asset(asset_path)
        except Exception:
            pass

        transcript = self.transcriber.load_from_cache(video_id)
        if not transcript or not transcript.segments:
            transcript = self.transcriber.transcribe(asset_path, video_id)

        heatmap_data = None
        try:
            heatmap_data = self.heatmap_analyzer.extract_heatmap(
                video_id=video_id,
                duration_seconds=transcript.duration_seconds if transcript else 0.0,
                transcript=transcript,
                min_duration=min_duration or 15.0,
                max_duration=max_duration or 60.0,
            )
        except Exception:
            pass

        if transcript is None:
            total_dur = heatmap_data.points[-1].end_time if (heatmap_data and heatmap_data.points) else 60.0
            transcript = Transcript(
                video_id=video_id,
                language="en",
                duration_seconds=total_dur,
                text="",
                segments=[],
            )

        candidates = self.intelligence_stage.detect(
            transcript, min_duration=min_duration, max_duration=max_duration, heatmap_data=heatmap_data
        )

        if not candidates:
            raise RuntimeError(f"No valid highlight moments detected for video '{video_id}' within duration bounds.")

        scored_candidates = self.intelligence_stage.score(candidates, transcript, heatmap_data)
        from ..detection.solid_shorts import SolidShortsDecider
        decider = SolidShortsDecider()
        decision = decider.decide(
            candidates=scored_candidates,
            duration_seconds=transcript.duration_seconds if transcript else 0.0,
            heatmap_data=heatmap_data,
            target_count=max_clips,
            strict_quality=True,
        )
        target_clips = decision.selected_candidates
        if not target_clips and scored_candidates:
            target_clips = [scored_candidates[0]]
        if candidate_window is not None:
            target_clips = [_best_window_match(scored_candidates, candidate_window)]

        completed_jobs: List[ClipJob] = []
        for idx, cand in enumerate(target_clips, 1):
            clip_job_id = f"job-{video_id}-c{idx}-{uuid.uuid4().hex[:6]}"
            job = ClipJob(
                job_id=clip_job_id,
                video_id=video_id,
                current_stage=JobStage.SCORED,
                status=JobStatus.IN_PROGRESS,
                rights_manifest=manifest,
                candidate=cand,
            )
            self.journal.save_job(job)

            if self.metadata_generator and transcript:
                try:
                    meta = self.metadata_generator.generate_metadata(cand, transcript)
                    if meta.title:
                        cand.hook_title = meta.title
                    if meta.description:
                        cand.suggested_description = meta.description
                    cand.ai_metadata = meta.to_dict()
                except Exception:
                    pass

            try:
                rendered_job = self._process_candidate_lifecycle(
                    job=job,
                    candidate=cand,
                    transcript=transcript,
                    asset_path=asset_path,
                    probe_info=probe_info,
                    manifest=manifest,
                    render_profile=render_profile,
                    auto_approve_threshold=auto_approve_threshold,
                    dry_run=dry_run,
                    enable_deadair_pruning=enable_deadair_pruning,
                    enable_broll=enable_broll,
                    broll_assets_dir=broll_assets_dir,
                    max_duration=max_duration,
                )
            except Exception as exc:
                if job.status != JobStatus.FAILED:
                    self.journal.mark_failed(job, str(exc))
                raise
            completed_jobs.append(rendered_job)

        return completed_jobs

    def get_candidates(
        self,
        video_id: str,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
    ) -> List[HighlightCandidate]:
        """
        Extracts, segments, and scores candidate highlights for a video
        without rendering, allowing operator inspection and preview.
        """
        manifest = self._assert_rights_valid(video_id, stage="preview_candidates")
        transcript = self.transcriber.load_from_cache(video_id)
        if not transcript and hasattr(self.transcriber, "fetch_online_transcript"):
            try:
                transcript = self.transcriber.fetch_online_transcript(video_id)
            except Exception as e:
                logger.warning(f"Fast-path online transcript failed for {video_id}: {e}")

        if not transcript:
            try:
                asset_path = self.asset_provider.resolve_asset(video_id, manifest)
                transcript = self.transcriber.transcribe(asset_path, video_id)
            except Exception:
                pass

        heatmap_data = None
        try:
            heatmap_data = self.heatmap_analyzer.extract_heatmap(
                video_id=video_id,
                duration_seconds=transcript.duration_seconds if transcript else 0.0,
                transcript=transcript,
                min_duration=min_duration or 15.0,
                max_duration=max_duration or 60.0,
            )
        except Exception:
            pass

        if transcript is None:
            total_dur = heatmap_data.points[-1].end_time if (heatmap_data and heatmap_data.points) else 60.0
            transcript = Transcript(
                video_id=video_id,
                language="en",
                duration_seconds=total_dur,
                text="",
                segments=[],
            )

        candidates = self.intelligence_stage.detect(
            transcript, min_duration=min_duration, max_duration=max_duration, heatmap_data=heatmap_data
        )
        return suppress_overlapping_candidates(self.intelligence_stage.score(candidates, transcript, heatmap_data))


PipelineCoordinator = ClippingPipeline
RenderPipeline = ClippingPipeline

__all__ = [
    "ClippingPipeline",
    "PipelineCoordinator",
    "RenderPipeline",
    "remap_transcript_for_keep_intervals",
    "SHORTS_MAX_DURATION",
    "enforce_max_duration",
    "apply_pacing_polish",
]


def _best_window_match(candidates: List[Any], window: Tuple[float, float]) -> Any:
    """Returns the candidate with the highest overlap (IoU) with ``window``.

    Raises when nothing overlaps at least half: rendering a different moment than the one
    the user picked would be worse than failing.
    """
    w_start, w_end = float(window[0]), float(window[1])
    best, best_iou = None, 0.0
    for cand in candidates:
        inter = max(0.0, min(cand.end_seconds, w_end) - max(cand.start_seconds, w_start))
        union = max(cand.end_seconds, w_end) - min(cand.start_seconds, w_start)
        iou = inter / union if union > 0 else 0.0
        if iou > best_iou:
            best, best_iou = cand, iou
    if best is None or best_iou < 0.5:
        raise RuntimeError(
            f"No detected highlight matches {w_start:.1f}-{w_end:.1f}s any more; re-run the analysis."
        )
    return best
