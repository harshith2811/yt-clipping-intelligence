"""
Content Intelligence Stage.
Orchestrates ASR transcription, audience retention analysis, candidate detection,
scoring, dead-air pruning, and produces the immutable JobPlan contract.
"""

from __future__ import annotations
import logging
from typing import Optional, List, Dict, Any

from ...contracts.models import (
    Transcript,
    HighlightCandidate,
    RenderProfile,
)
from ...contracts.interfaces import (
    Transcriber,
    HighlightDetector,
    HighlightScorer,
)
from ...discovery.heatmap import HeatmapAnalyzer
from ...detection.segmenter import suppress_overlapping_candidates
from ...detection.short_viability import ShortViabilityValidator
from ...scoring.metadata_generator import MetadataGenerator
from ...detection.deadair import DeadAirPruner
from ...scoring.visual_director import VisualCreativeDirector
from ..job_plan import JobPlan

logger = logging.getLogger(__name__)


class IntelligenceStage:
    """
    Independent content intelligence orchestrator.
    Analyzes audio, words, hooks, and narrative curves, culminating in
    a deterministic, immutable JobPlan for compute execution.
    """

    def __init__(
        self,
        transcriber: Transcriber,
        detector: HighlightDetector,
        scorer: HighlightScorer,
        heatmap_analyzer: Optional[HeatmapAnalyzer] = None,
        metadata_generator: Optional[MetadataGenerator] = None,
        viability_validator: Optional[ShortViabilityValidator] = None,
        dead_air_pruner: Optional[DeadAirPruner] = None,
        visual_director: Optional[VisualCreativeDirector] = None,
    ):
        self.transcriber = transcriber
        self.detector = detector
        self.scorer = scorer
        self.heatmap_analyzer = heatmap_analyzer or HeatmapAnalyzer()
        self.metadata_generator = metadata_generator or MetadataGenerator()
        self.viability_validator = viability_validator or ShortViabilityValidator()
        self.dead_air_pruner = dead_air_pruner or DeadAirPruner()
        self.visual_director = visual_director or VisualCreativeDirector()

    def transcribe(
        self,
        asset_path: str,
        video_id: str,
        cached_transcript: Optional[Transcript] = None,
    ) -> Transcript:
        """Retrieves cached transcript or executes local/speech model transcription."""
        if cached_transcript and cached_transcript.segments:
            return cached_transcript

        loaded = self.transcriber.load_from_cache(video_id)
        if loaded and loaded.segments:
            return loaded

        return self.transcriber.transcribe(asset_path, video_id)

    def extract_heatmap(
        self,
        video_id: str,
        duration_seconds: float,
        transcript: Optional[Transcript] = None,
        min_duration: float = 15.0,
        max_duration: float = 60.0,
    ) -> Optional[Any]:
        """Extracts audience retention curve and replay intensity peaks."""
        try:
            return self.heatmap_analyzer.extract_heatmap(
                video_id=video_id,
                duration_seconds=duration_seconds,
                transcript=transcript,
                min_duration=min_duration,
                max_duration=max_duration,
            )
        except Exception as exc:
            logger.debug(f"Heatmap extraction bypassed: {exc}")
            return None

    def detect(
        self,
        transcript: Transcript,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
        heatmap_data: Optional[Any] = None,
    ) -> List[HighlightCandidate]:
        """Detects highlight intervals, tolerating detectors with a narrower signature."""
        try:
            return self.detector.detect_candidates(
                transcript,
                min_duration=min_duration,
                max_duration=max_duration,
                heatmap=heatmap_data,
            )
        except TypeError:
            try:
                return self.detector.detect_candidates(
                    transcript,
                    min_duration=min_duration,
                    max_duration=max_duration,
                )
            except TypeError:
                return self.detector.detect_candidates(transcript)

    def score(
        self,
        candidates: List[HighlightCandidate],
        transcript: Transcript,
        heatmap_data: Optional[Any] = None,
    ) -> List[HighlightCandidate]:
        """Scores candidates, best first."""
        scored = [self.scorer.score_candidate(c, transcript, heatmap=heatmap_data) for c in candidates]
        scored.sort(key=lambda c: c.score, reverse=True)
        return scored

    def select_top(self, scored: List[HighlightCandidate]) -> HighlightCandidate:
        """Best candidate once overlapping ones are suppressed."""
        deduped = suppress_overlapping_candidates(scored)
        return max(deduped, key=lambda c: c.score) if deduped else scored[0]

    def evaluate_viability(
        self,
        candidate: HighlightCandidate,
        transcript: Transcript,
        auto_approve_threshold: float = 65.0,
    ) -> Dict[str, Any]:
        """Evaluates stand-alone short narrative viability and loop affinity."""
        checkpoint_data: Dict[str, Any] = {}
        if self.viability_validator:
            try:
                report = self.viability_validator.validate_candidate(candidate, transcript)
                checkpoint_data["viability"] = report.to_dict()
                candidate.loop_affinity_score = round(report.loop_hook_score * 10.0, 1)
                if not report.is_viable:
                    candidate.approval_status = "REJECTED"
                    critique = "; ".join(report.reasons_for_rejection)
                    candidate.rationale = f"{candidate.rationale} [Viability Rejected: {critique}]".strip()
                elif candidate.score >= auto_approve_threshold:
                    candidate.approval_status = "APPROVED"
                else:
                    candidate.approval_status = "PENDING_APPROVAL"
            except Exception:
                candidate.approval_status = (
                    "APPROVED" if candidate.score >= auto_approve_threshold else "PENDING_APPROVAL"
                )
        else:
            candidate.approval_status = (
                "APPROVED" if candidate.score >= auto_approve_threshold else "PENDING_APPROVAL"
            )

        checkpoint_data["approval_status"] = candidate.approval_status
        checkpoint_data["loop_affinity_score"] = getattr(candidate, "loop_affinity_score", 0.0)
        return checkpoint_data

    def generate_plan(
        self,
        candidate: HighlightCandidate,
        source_path: str,
        transcript: Optional[Transcript] = None,
        profile: Optional[RenderProfile] = None,
        output_dir: str = "data/rendered_clips",
        source_metadata: Optional[Dict[str, Any]] = None,
        prune_result: Optional[Any] = None,
        broll_instructions: Optional[List[Dict[str, Any]]] = None,
        plan_id: Optional[str] = None,
        pre_pruned: bool = False,
    ) -> JobPlan:
        """
        Constructs the immutable JobPlan contract separating intelligence from compute.
        """
        return JobPlan.build_from_candidate(
            candidate=candidate,
            source_path=source_path,
            transcript=transcript,
            profile=profile,
            output_dir=output_dir,
            source_metadata=source_metadata,
            prune_result=prune_result,
            broll_instructions=broll_instructions,
            plan_id=plan_id,
            pre_pruned=pre_pruned,
        )
