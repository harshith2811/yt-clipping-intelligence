"""
Regression tests for the four-layer pipeline split (JobPlan / ComputeProvider / stages).

The split must not change what is rendered, what is recorded, or what is published.
Doubles here only replace slow or external parts (FFmpeg, HTTP); the pipeline, stages,
journal, rights policy, QA and publisher are the real ones.
"""

import argparse
import hashlib
import json
import os
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from src.yt_clipping.cli.commands import pipeline as pipeline_cmds
from src.yt_clipping.cli.master_cli import build_parser, cmd_clip, cmd_run
from src.yt_clipping.contracts.models import (
    HighlightCandidate,
    JobStage,
    JobStatus,
    QAReport,
    RenderedClip,
    RenderProfile,
    RightsBasis,
    RightsManifest,
    RightsStatus,
    ScoreBreakdown,
    Transcript,
    TranscriptSegment,
    WordTimestamp,
)
from src.yt_clipping.detection.deadair import DeadAirGap, PruneResult
from src.yt_clipping.orchestration.compute import LocalComputeProvider, RemoteComputeProvider, RenderResult
from src.yt_clipping.orchestration.job_plan import JobPlan
from src.yt_clipping.orchestration.pipeline import ClippingPipeline
from src.yt_clipping.orchestration.stages import RenderStage
from src.yt_clipping.orchestration.state_machine import JobJournal
from src.yt_clipping.rendering.b_roll import BRollOverlayResult
from src.yt_clipping.rendering.renderer import RenderingError


def make_profile(**overrides):
    """A profile in which every field that can differ from its default does."""
    values = dict(
        name="custom", width=720, height=1280, fps=60, crf=18, acodec="libopus", burn_subtitles=False,
        layout_mode="split_screen", subtitle_preset="neon_cyber", enable_cta=True, cta_text="Follow",
        cta_timing="intro", cta_style="minimal", cta_duration=1.25, cta_margin_bottom=300,
        enable_outro_card=True, outro_duration=4.0, outro_channel_name="Chan", outro_sub_heading="Bye",
        outro_prompt="Bell", enable_outro_chime=False, outro_chime_style="classic_bell",
        enable_pacing_polish=False, audio_fade_in_seconds=0.5, audio_fade_out_seconds=0.6,
        video_fade_in_seconds=0.7, video_fade_out_seconds=0.8, split_top_x=11, split_bot_x=22, fast_blur=True,
    )
    values.update(overrides)
    return RenderProfile(**values)


def make_candidate(**overrides):
    values = dict(
        candidate_id="cand_1", video_id="vid00000001", start_seconds=10.0, end_seconds=40.0, duration_seconds=30.0,
        score=88.0, breakdown=ScoreBreakdown(hook_score=9.0, moment_score=8.0, rationale="why"), hook_title="Hook",
        suggested_description="Desc", rationale="Because", approval_status="APPROVED", transcript_text="text",
        loop_affinity_score=7.5,
    )
    values.update(overrides)
    return HighlightCandidate(**values)


def make_transcript():
    def words(start, count):
        return [WordTimestamp(f"w{start + i}", float(start + i), start + i + 0.8, 0.9, "S1") for i in range(count)]

    middle = words(10, 10)
    # Real ASR output often lets the last word run past its segment boundary.
    middle.append(WordTimestamp("overrun", 19.9, 20.4, 0.9, "S1"))
    return Transcript(
        video_id="vid00000001", language="te", duration_seconds=100.0, text="full text", provider="prov",
        model_version="m1",
        segments=[
            TranscriptSegment(1, 0.0, 9.0, "before", words(0, 9)),
            TranscriptSegment(2, 10.0, 20.0, "middle", middle, "S1"),
            TranscriptSegment(3, 20.0, 45.0, "after", words(21, 20), "S2"),
        ],
    )


class RecordingRenderer:
    """Captures exactly what the pipeline asks the renderer to do and writes a real file."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def render_clip(self, source_path, candidate, profile, output_dir, transcript=None, **kwargs):
        self.calls.append(dict(source_path=source_path, candidate=candidate.to_dict(), profile=profile.to_dict(),
                               transcript=transcript))
        if self.fail:
            raise self.fail
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, f"{candidate.candidate_id}.mp4")
        with open(path, "wb") as handle:
            handle.write(b"rendered" * 400)
        return RenderedClip(
            clip_id=f"clip-{candidate.candidate_id}", job_id=f"job-{candidate.candidate_id}",
            candidate_id=candidate.candidate_id, file_path=path,
            file_hash=hashlib.sha256(b"rendered" * 400).hexdigest(), duration_seconds=candidate.duration_seconds,
            width=profile.width, height=profile.height, manifest_path="m.json", rendered_at="2026-01-01T00:00:00+00:00",
        )


# ------------------------------------------------------------------ the plan loses nothing


@pytest.mark.parametrize("through_json", [False, True], ids=["in-process", "json"])
def test_local_render_receives_the_same_inputs_as_before_the_split(tmp_path, through_json):
    profile, candidate, transcript = make_profile(), make_candidate(), make_transcript()
    plan = JobPlan.build_from_candidate(candidate=candidate, source_path="s.mp4", transcript=transcript,
                                        profile=profile, output_dir=str(tmp_path))
    if through_json:
        plan = JobPlan.from_json(plan.to_json())
    renderer = RecordingRenderer()
    assert LocalComputeProvider(renderer=renderer).execute_render(plan).success

    call = renderer.calls[0]
    assert call["profile"] == profile.to_dict()
    assert call["candidate"] == candidate.to_dict()
    sent = call["transcript"]
    assert (sent.language, sent.provider, sent.model_version) == ("te", "prov", "m1")
    expected = {s.segment_id: [w.to_dict() for w in s.words if w.end >= 10.0 and w.start <= 40.0]
                for s in transcript.segments if s.end > 10.0 and s.start < 40.0}
    assert {s.segment_id: [w.to_dict() for w in s.words] for s in sent.segments} == expected


def test_subtitles_are_identical_with_and_without_the_plan(tmp_path):
    from src.yt_clipping.rendering.captions import SubtitleGenerator

    candidate, transcript = make_candidate(), make_transcript()
    plan = JobPlan.build_from_candidate(candidate=candidate, source_path="s.mp4", transcript=transcript,
                                        profile=make_profile(), output_dir=str(tmp_path))
    renderer = RecordingRenderer()
    LocalComputeProvider(renderer=renderer).execute_render(plan)
    direct, via_plan = tmp_path / "a.ass", tmp_path / "b.ass"
    SubtitleGenerator().generate_ass(candidate, transcript, str(direct))
    SubtitleGenerator().generate_ass(candidate, renderer.calls[0]["transcript"], str(via_plan))
    assert "overrun" in direct.read_text(encoding="utf-8").lower()
    assert direct.read_text(encoding="utf-8") == via_plan.read_text(encoding="utf-8")


def test_plan_describes_the_real_profile():
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4", transcript=None,
                                        profile=make_profile())
    assert (plan.visual.target_width, plan.visual.target_height) == (720, 1280)
    assert plan.output.fps == 60 and plan.output.acodec == "libopus"
    assert plan.presentation.subtitles_enabled is False


def test_plan_does_not_change_when_its_inputs_do():
    candidate, profile, metadata = make_candidate(), make_profile(), {"tags": ["a"]}
    plan = JobPlan.build_from_candidate(candidate=candidate, source_path="s.mp4", transcript=make_transcript(),
                                        profile=profile, source_metadata=metadata)
    before = plan.to_json()
    candidate.breakdown.hook_score = 0.0
    candidate.score = 1.0
    profile.crf = 51
    metadata["tags"].append("b")
    plan.to_dict()["source"]["source_metadata"]["tags"].append("c")
    assert plan.to_json() == before


def test_fingerprint_depends_on_content_not_on_when_it_was_built():
    def build(**kwargs):
        return JobPlan.build_from_candidate(candidate=make_candidate(**kwargs), source_path="s.mp4",
                                            transcript=make_transcript(), profile=make_profile())

    first, second = build(), build()
    assert first.plan_id != second.plan_id
    assert first.compute_fingerprint() == second.compute_fingerprint()
    assert first.compute_fingerprint() != build(end_seconds=41.0, duration_seconds=31.0).compute_fingerprint()


def test_dead_air_gaps_reach_the_plan():
    pruned = PruneResult(original_duration=30.0, pruned_duration=28.0, dead_air_duration=2.0,
                         dead_air_gaps=[DeadAirGap(12.0, 14.0, 2.0)], keep_intervals=[(10.0, 12.0), (14.0, 40.0)])
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4", prune_result=pruned)
    assert plan.intelligence.dead_air_intervals == ((12.0, 14.0),)
    assert plan.intelligence.keep_intervals == ((10.0, 12.0), (14.0, 40.0))


def test_unsupported_plan_version_is_refused():
    data = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4").to_dict()
    data["schema_version"] = "2.0.0"
    with pytest.raises(ValueError, match="schema"):
        JobPlan.from_dict(data)


# ------------------------------------------------------------------ compute providers


def test_result_keeps_the_candidate_identity(tmp_path):
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4", output_dir=str(tmp_path))
    clip = LocalComputeProvider(renderer=RecordingRenderer()).execute_render(plan).to_rendered_clip()
    assert (clip.clip_id, clip.candidate_id, clip.job_id) == ("clip-cand_1", "cand_1", "job-cand_1")
    assert clip.rendered_at == "2026-01-01T00:00:00+00:00"


class FixedProvider:
    provider_name = "remote"

    def __init__(self, result):
        self.result = result

    def execute_render(self, plan):
        return self.result

    def get_capabilities(self):
        return []

    def probe_health(self):
        raise NotImplementedError


def result_for(path, digest, **extra):
    return RenderResult(success=True, output_path=str(path), clip_id="clip-x", duration_seconds=30.0, file_hash=digest,
                        file_size_bytes=1, provider_name="remote", **extra)


@pytest.mark.parametrize("case", ["missing", "empty", "wrong-hash", "no-hash"])
def test_a_provider_cannot_claim_a_render_that_is_not_there(tmp_path, case):
    path = tmp_path / "out.mp4"
    if case != "missing":
        path.write_bytes(b"" if case == "empty" else b"data")
    digest = {"wrong-hash": "0" * 64, "no-hash": ""}.get(case, hashlib.sha256(b"data").hexdigest())
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4")
    result = RenderStage(compute_provider=FixedProvider(result_for(path, digest))).execute(plan)
    assert result.success is False and result.error_message


def test_a_verified_remote_render_is_accepted(tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(b"data")
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4")
    provider = FixedProvider(result_for(path, hashlib.sha256(b"data").hexdigest()))
    assert RenderStage(compute_provider=provider).execute(plan).success is True


def test_remote_api_key_does_not_follow_redirects():
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        raise OSError("stop here")

    provider = RemoteComputeProvider(endpoint_url="http://127.0.0.1:9", api_key="secret")
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4")
    with patch.object(urllib.request, "urlopen", fake_urlopen):
        provider.execute_render(plan)
        provider.probe_health()
    assert len(seen) == 2
    for request in seen:
        assert "Authorization" not in request.headers  # copied to the redirect target by urllib
        assert request.unredirected_hdrs["Authorization"] == "Bearer secret"


# ------------------------------------------------------------------ B-roll


class BRoll:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def apply_broll_overlay(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return BRollOverlayResult(False, kwargs["video_path"], kwargs["video_path"])


def run_broll(tmp_path, broll, transcript):
    plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4", transcript=transcript,
                                        output_dir=str(tmp_path))
    stage = RenderStage(compute_provider=LocalComputeProvider(renderer=RecordingRenderer()), b_roll_engine=broll,
                        output_dir=str(tmp_path))
    return stage.execute(plan, enable_broll=True)


def test_broll_gets_the_scored_candidate_and_runs_without_words(tmp_path):
    broll = BRoll()
    assert "broll_overlay" in run_broll(tmp_path, broll, None).telemetry
    assert broll.calls[0]["candidate"].to_dict() == make_candidate().to_dict()


def test_failed_broll_is_recorded_not_hidden(tmp_path):
    result = run_broll(tmp_path, BRoll(RuntimeError("overlay broke")), make_transcript())
    assert result.success is True
    overlay = result.telemetry["broll_overlay"]
    assert overlay["applied"] is False and "overlay broke" in overlay["error"]


# ------------------------------------------------------------------ whole pipeline


class Publisher:
    def __init__(self):
        self.calls = []

    def publish_clip(self, **kwargs):
        self.calls.append(kwargs)
        from src.yt_clipping.contracts.models import HandoffReceipt

        return HandoffReceipt("r1", kwargs["rendered_clip"].clip_id, "key",
                              "DRY_RUN_SIMULATED" if kwargs["dry_run"] else "DELIVERED", "now", "watched_folder",
                              kwargs["dry_run"])


class Verifier:
    def __init__(self, status="PASSED"):
        self.status = status

    def verify_clip(self, clip, candidate):
        return QAReport(
            qa_id="q", clip_id=clip.clip_id, status=self.status, video_stream_ok=True, audio_stream_ok=True,
            duration_ok=True, actual_duration=30.0, expected_duration=30.0, aspect_ratio_ok=True,
            actual_aspect_ratio="9:16", errors=["bad"] if self.status == "FAILED" else [], warnings=[],
            file_size_bytes=3200,
        )


@pytest.fixture
def make_pipeline(tmp_path):
    def build(renderer=None, verifier=None, candidates=None, **overrides):
        source = tmp_path / "source.mp4"
        source.write_bytes(b"\0" * 5000)
        manifest = RightsManifest(rights_id="r", video_id="vid00000001", basis=RightsBasis.OWNED,
                                  status=RightsStatus.VERIFIED, owner_name="o", proof_reference="p", audit_notes="n")
        rights = MagicMock(spec=["assert_can_process"])
        rights.assert_can_process.return_value = manifest
        assets = MagicMock()
        assets.resolve_asset.return_value = str(source)
        assets.probe_asset.return_value = {"duration": 100.0}
        transcriber = MagicMock()
        transcriber.load_from_cache.side_effect = lambda video_id: make_transcript()
        detector = MagicMock()
        detector.detect_candidates.side_effect = lambda *a, **k: list(candidates or [make_candidate()])
        scorer = MagicMock()
        scorer.score_candidate.side_effect = lambda c, *a, **k: c
        heatmap, metadata = MagicMock(), MagicMock()
        heatmap.extract_heatmap.return_value = None
        metadata.generate_metadata.side_effect = RuntimeError("offline")
        viability = MagicMock()
        viability.validate_candidate.side_effect = RuntimeError("skip")
        args = dict(rights_policy=rights, asset_provider=assets, transcriber=transcriber, detector=detector,
                    scorer=scorer, renderer=renderer or RecordingRenderer(), verifier=verifier or Verifier(),
                    publisher=Publisher(), journal=JobJournal(db_path=str(tmp_path / "jobs.db")),
                    heatmap_analyzer=heatmap, metadata_generator=metadata, viability_validator=viability,
                    output_dir=str(tmp_path / "out"))
        args.update(overrides)
        return ClippingPipeline(**args)

    return build


def test_full_run_records_a_plan_and_survives_the_journal(make_pipeline):
    pipeline = make_pipeline()
    job = pipeline.process_video("vid00000001", profile=make_profile(), job_id="j1")
    assert job.status == JobStatus.SUCCEEDED
    restored = pipeline.journal.get_job("j1")
    assert JobPlan.from_dict(restored.job_plan).compute_fingerprint() == job.job_plan.compute_fingerprint()
    resumed = pipeline.process_video("vid00000001", profile=make_profile(), job_id="j1")
    assert resumed.job_plan.compute_fingerprint() == job.job_plan.compute_fingerprint()


def test_plan_only_never_renders_publishes_or_reports_a_finished_clip(make_pipeline):
    pipeline = make_pipeline()
    job = pipeline.process_video("vid00000001", job_id="p1", plan_only=True)
    assert job.job_plan and not pipeline.renderer.calls and not pipeline.publisher.calls
    assert pipeline.journal.get_job("p1").status == JobStatus.REVIEW_REQUIRED
    reviewed = job.checkpoints[JobStage.REVIEWED.value]["data"]
    assert reviewed["dry_run_plan"] is True and "approval_status" in reviewed


def test_plan_only_on_a_finished_job_does_not_republish(make_pipeline):
    pipeline = make_pipeline()
    pipeline.process_video("vid00000001", job_id="p2")
    renders, posts = len(pipeline.renderer.calls), len(pipeline.publisher.calls)
    plan = pipeline.generate_plan("vid00000001", job_id="p2")
    assert isinstance(plan, JobPlan)
    assert (len(pipeline.renderer.calls), len(pipeline.publisher.calls)) == (renders, posts)
    after = pipeline.journal.get_job("p2")
    assert after.status == JobStatus.SUCCEEDED and after.current_stage == JobStage.HANDED_OFF


def test_plan_only_with_dead_air_describes_the_cut_without_running_it(make_pipeline, tmp_path):
    pipeline = make_pipeline()
    with patch("src.yt_clipping.orchestration.pipeline.subprocess.run") as run:
        job = pipeline.process_video("vid00000001", plan_only=True, enable_deadair_pruning=True)
    run.assert_not_called()
    plan = job.job_plan
    assert os.path.exists(plan.source.source_path)
    assert (plan.source.clip_start, plan.source.clip_end) == (10.0, 40.0)
    assert plan.source.pre_pruned is False


def test_a_source_that_was_already_cut_is_not_described_as_still_needing_cuts(make_pipeline):
    pruner = MagicMock()
    pruner.prune_candidate.return_value = PruneResult(30.0, 20.0, 10.0, keep_intervals=[(10.0, 20.0), (30.0, 40.0)])
    pruner.generate_select_expressions.return_value = ("v", "a")

    def cut(command, **kwargs):
        with open(command[-1], "wb") as handle:
            handle.write(b"x" * 2000)
        return MagicMock(returncode=0)

    pipeline = make_pipeline(dead_air_pruner=pruner)
    with patch("src.yt_clipping.orchestration.pipeline.subprocess.run", side_effect=cut):
        job = pipeline.process_video("vid00000001", enable_deadair_pruning=True)
    assert job.job_plan.source.pre_pruned is True
    assert job.job_plan.intelligence.keep_intervals == ()
    assert job.job_plan.source.source_duration == 20.0


def test_a_failed_cut_is_not_described_as_done(make_pipeline):
    pruner = MagicMock()
    pruner.prune_candidate.return_value = PruneResult(30.0, 20.0, 10.0, keep_intervals=[(10.0, 20.0), (30.0, 40.0)])
    pruner.generate_select_expressions.return_value = ("v", "a")
    pipeline = make_pipeline(dead_air_pruner=pruner)
    with patch("src.yt_clipping.orchestration.pipeline.subprocess.run", return_value=MagicMock(returncode=1)):
        job = pipeline.process_video("vid00000001", enable_deadair_pruning=True)
    plan = job.job_plan
    assert (plan.source.pre_pruned, plan.intelligence.keep_intervals, plan.intelligence.pruned_duration) == (
        False, (), 0.0)


def test_source_duration_comes_from_the_probe(make_pipeline):
    pipeline = make_pipeline()
    pipeline.asset_provider.probe_asset.return_value = {"duration": 77.0}
    assert pipeline.generate_plan("vid00000001").source.source_duration == 77.0


def test_render_failure_keeps_its_type(make_pipeline):
    pipeline = make_pipeline(renderer=RecordingRenderer(fail=RenderingError("disk full")))
    with pytest.raises(RenderingError, match="disk full"):
        pipeline.process_video("vid00000001", job_id="f1")
    assert pipeline.journal.get_job("f1").status == JobStatus.FAILED


def test_failed_qa_report_is_kept_for_the_operator(make_pipeline):
    pipeline = make_pipeline(verifier=Verifier("FAILED"))
    with pytest.raises(RuntimeError, match="QA verification failed"):
        pipeline.process_video("vid00000001", job_id="q1")
    job = pipeline.journal.get_job("q1")
    assert job.status == JobStatus.FAILED and job.error_message.startswith("QA verification failed")
    assert job.qa_report.errors == ["bad"]


@pytest.mark.parametrize("broken", ["qa", "render"])
def test_batch_failures_do_not_stay_in_progress(make_pipeline, broken):
    pipeline = make_pipeline(**({"verifier": Verifier("FAILED")} if broken == "qa" else
                                {"renderer": RecordingRenderer(fail=RenderingError("boom"))}))
    with pytest.raises(RuntimeError):
        pipeline.process_video_multi("vid00000001", max_clips=1)
    assert [j.status for j in pipeline.journal.list_jobs()] == [JobStatus.FAILED]


def test_audio_risk_stays_in_the_qa_checkpoint(make_pipeline, tmp_path):
    pipeline = make_pipeline()
    database = tmp_path / "risk.db"
    database.write_bytes(b"")
    pipeline.validation_stage.risk_db_path = str(database)
    risk = MagicMock(match_status="CLEAR", replacement_audio_path=None)
    risk.to_dict.return_value = {"match_status": "CLEAR"}
    with patch("src.yt_clipping.audio.risk_analyzer.AudioRiskAnalyzer") as analyzer:
        analyzer.return_value.analyze_clip.return_value = risk
        job = pipeline.process_video("vid00000001")
    assert job.checkpoints[JobStage.QA_VERIFIED.value]["data"]["audio_risk"] == {"match_status": "CLEAR"}


def test_segmented_checkpoint_counts_every_detected_candidate(make_pipeline):
    overlapping = [make_candidate(), make_candidate(candidate_id="cand_2", score=70.0)]
    job = make_pipeline(candidates=overlapping).process_video("vid00000001")
    assert job.checkpoints[JobStage.SEGMENTED.value]["data"]["num_candidates"] == 2


# ------------------------------------------------------------------ CLI


class CliPipeline:
    def __init__(self, log):
        self.log = log
        self.compute_provider = LocalComputeProvider(renderer=MagicMock())

    def process_video(self, **kwargs):
        self.log.append(kwargs)
        job = MagicMock()
        job.job_plan = JobPlan.build_from_candidate(candidate=make_candidate(), source_path="s.mp4")
        return job

    process_video_multi = None


def use_pipeline(monkeypatch, log):
    for name in ("src.yt_clipping.cli.master_cli.build_pipeline",):
        monkeypatch.setattr(name, lambda **kwargs: CliPipeline(log))


def test_run_inspect_plan_does_not_render_or_publish(monkeypatch, capsys):
    log = []
    use_pipeline(monkeypatch, log)
    cmd_run(build_parser().parse_args(["run", "--video-id", "dQw4w9WgXcQ", "--no-dry-run", "--inspect-plan"]))
    assert [call["plan_only"] for call in log] == [True]
    assert "IMMUTABLE JOB PLAN" in capsys.readouterr().out


def test_clip_does_not_publish_unless_asked(monkeypatch):
    log = []
    use_pipeline(monkeypatch, log)
    parser = build_parser()
    cmd_clip(parser.parse_args(["clip", "--video-id", "dQw4w9WgXcQ"]))
    cmd_clip(parser.parse_args(["clip", "--video-id", "dQw4w9WgXcQ", "--publish"]))
    assert [call["dry_run"] for call in log] == [True, False]


@pytest.mark.parametrize("command,handler", [("run", cmd_run), ("clip", cmd_clip)])
def test_compute_choice_is_never_silently_dropped(monkeypatch, command, handler):
    def factory(output_dir=None, min_duration=None, max_duration=None, autopost_mode=None, webhook_url=None,
                auth_token=None):
        pytest.fail("built a pipeline that ignores --compute remote")

    monkeypatch.setattr("src.yt_clipping.cli.master_cli.build_pipeline", factory)
    with pytest.raises((TypeError, SystemExit)):
        handler(build_parser().parse_args([command, "--video-id", "dQw4w9WgXcQ", "--compute", "remote"]))


def test_clip_without_a_video_exits_cleanly(capsys):
    with pytest.raises(SystemExit):
        cmd_clip(argparse.Namespace(video_id=None))
    assert "provide a video ID" in capsys.readouterr().err


def test_build_pipeline_passes_the_compute_choice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPUTE_REMOTE_URL", "http://127.0.0.1:9")
    built = pipeline_cmds.build_pipeline(output_dir=str(tmp_path / "o"), compute_provider="remote")
    assert isinstance(built.compute_provider, RemoteComputeProvider)
    assert json.loads(json.dumps(built.compute_provider.probe_health().to_dict()))["available"] is False
