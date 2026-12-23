"""
Unit tests for JobPlan immutable specification and contracts.
Validates immutability, JSON roundtrip, schema versioning, and fingerprinting.
"""

import pytest
import json
from dataclasses import FrozenInstanceError

from src.yt_clipping.orchestration.job_plan import (
    JobPlan,
    SourceInfo,
    ContentIntelligence,
    VisualInstructions,
    PresentationInstructions,
    OutputConfiguration,
)
from src.yt_clipping.contracts.models import HighlightCandidate, Transcript, TranscriptSegment, WordTimestamp, RenderProfile, ScoreBreakdown


def test_job_plan_immutability():
    source = SourceInfo(
        video_id="test_vid_123",
        source_path="data/assets/test.mp4",
        source_duration=120.0,
        clip_start=10.0,
        clip_end=40.0,
        clip_duration=30.0,
    )
    intel = ContentIntelligence(
        candidate_id="cand_1",
        score=88.5,
        rationale="High energy viral hook",
        dead_air_intervals=((12.0, 13.0),),
        pruned_duration=1.0,
    )
    vis = VisualInstructions(layout_mode="blur_background", target_width=1080, target_height=1920)
    pres = PresentationInstructions(subtitle_preset="hormozi")
    out = OutputConfiguration(output_dir="data/clips", output_filename="cand_1.mp4")

    plan = JobPlan(
        plan_id="plan_abc",
        video_id="test_vid_123",
        source=source,
        intelligence=intel,
        visual=vis,
        presentation=pres,
        output=out,
    )

    # Assert immutability on root plan
    with pytest.raises(FrozenInstanceError):
        plan.video_id = "mutated"

    with pytest.raises(FrozenInstanceError):
        plan.plan_id = "mutated"

    # Assert immutability on nested components
    with pytest.raises(FrozenInstanceError):
        plan.source.source_path = "mutated"

    with pytest.raises(FrozenInstanceError):
        plan.intelligence.score = 99.9

    with pytest.raises(FrozenInstanceError):
        plan.visual.layout_mode = "crop_center"


def test_job_plan_json_serialization_roundtrip():
    source = SourceInfo(
        video_id="test_vid_456",
        source_path="data/assets/sample.mp4",
        source_duration=180.5,
        source_url="https://youtube.com/watch?v=test_vid_456",
        source_metadata={"title": "Test Video", "fps": 30},
        clip_start=15.0,
        clip_end=45.0,
        clip_duration=30.0,
    )
    intel = ContentIntelligence(
        candidate_id="cand_viral",
        score=92.0,
        rationale="Strong narrative crescendo",
        transcript_segments=({"segment_id": 1, "start": 15.0, "end": 45.0, "text": "Hello world"},),
        dead_air_intervals=((20.0, 21.0), (30.0, 31.0)),
        keep_intervals=((15.0, 20.0), (21.0, 30.0), (31.0, 45.0)),
        pruned_duration=2.0,
        confidence_breakdown={"hook": 0.95, "engagement": 0.89},
        hook_title="Must Watch Moment",
    )
    vis = VisualInstructions(
        layout_mode="split_screen",
        aspect_ratio="9:16",
        target_width=1080,
        target_height=1920,
        cta_instructions={"enabled": True, "text": "Follow for more"},
    )
    pres = PresentationInstructions(
        subtitles_enabled=True,
        subtitle_preset="beast_bounce",
        words=({"word": "Hello", "start": 15.0, "end": 15.5, "confidence": 0.99, "speaker_tag": "SPEAKER_00"},),
    )
    out = OutputConfiguration(
        output_dir="data/rendered_clips",
        output_filename="cand_viral.mp4",
        output_path="data/rendered_clips/cand_viral.mp4",
        vcodec="libx264",
        gpu_enabled=False,
    )

    original_plan = JobPlan(
        plan_id="plan_full_roundtrip",
        video_id="test_vid_456",
        source=source,
        intelligence=intel,
        visual=vis,
        presentation=pres,
        output=out,
    )

    # Serialize to JSON
    json_str = original_plan.to_json(indent=2)
    assert isinstance(json_str, str)
    assert "test_vid_456" in json_str
    assert "cand_viral" in json_str

    # Deserialization from JSON
    reconstructed = JobPlan.from_json(json_str)

    assert reconstructed.plan_id == original_plan.plan_id
    assert reconstructed.video_id == original_plan.video_id
    assert reconstructed.source.source_duration == original_plan.source.source_duration
    assert reconstructed.intelligence.score == original_plan.intelligence.score
    assert reconstructed.intelligence.dead_air_intervals == original_plan.intelligence.dead_air_intervals
    assert reconstructed.visual.layout_mode == "split_screen"
    assert reconstructed.presentation.words == original_plan.presentation.words
    assert reconstructed.output.vcodec == "libx264"

    # Deterministic fingerprint match
    assert original_plan.compute_fingerprint() == reconstructed.compute_fingerprint()


def test_job_plan_build_from_candidate():
    candidate = HighlightCandidate(
        candidate_id="c_test_99",
        video_id="vid_meta_1",
        start_seconds=12.5,
        end_seconds=42.5,
        duration_seconds=30.0,
        score=85.0,
        breakdown=ScoreBreakdown(hook_score=8.5, moment_score=8.0, confidence=0.85),
        rationale="Strong emotional hook",
        hook_title="Unbelievable Discovery",
    )
    transcript = Transcript(
        video_id="vid_meta_1",
        language="en",
        duration_seconds=120.0,
        text="Sample transcript segment text here.",
        segments=[
            TranscriptSegment(
                segment_id=1,
                start=12.5,
                end=42.5,
                text="Sample transcript segment text here.",
                words=[
                    WordTimestamp(word="Sample", start=12.5, end=13.0, confidence=0.98),
                    WordTimestamp(word="transcript", start=13.1, end=14.0, confidence=0.95),
                ],
            )
        ],
    )
    profile = RenderProfile(
        layout_mode="blur_background",
        vcodec="libx264",
        subtitle_preset="neon_cyber",
        enable_cta=True,
        cta_text="Subscribe Now",
    )

    plan = JobPlan.build_from_candidate(
        candidate=candidate,
        source_path="data/assets/source.mp4",
        transcript=transcript,
        profile=profile,
        output_dir="data/clips",
    )

    assert plan.video_id == "vid_meta_1"
    assert plan.source.clip_start == 12.5
    assert plan.source.clip_end == 42.5
    assert plan.intelligence.candidate_id == "c_test_99"
    assert plan.intelligence.score == 85.0
    assert plan.intelligence.hook_title == "Unbelievable Discovery"
    assert plan.visual.cta_instructions is not None
    assert plan.visual.cta_instructions["text"] == "Subscribe Now"
    assert len(plan.presentation.words) == 2
    assert plan.presentation.subtitle_preset == "neon_cyber"
