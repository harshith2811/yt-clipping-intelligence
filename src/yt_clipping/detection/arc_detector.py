"""
Narrative Arc Detector for High-Retention Short-Form Highlight Discovery.
Enforces 'Strong Start, Strong End' paradigm:
- Strong Start (Hook): Opens with curiosity gap, question, bold claim, or high-conviction statement.
  Rejects clips starting on weak dangling connectors (e.g. 'and', 'so', 'because', 'uh').
- Escalation (Arc Body): Tension or interest builds via revelation, contrast, or explanation.
- Strong End (Payoff): Resolves with a punchline, conclusion, takeaway, or emotional resolution.
  Rejects clips trailing off mid-sentence or ending on weak hedges ('kind of', 'sort of').
- Speech Dynamics: Evaluates tempo variance (WPM modulation) and dramatic pause beats.
Zero external dependencies, microsecond latency (< 10ms for full video).
"""

from typing import List, Optional, Tuple, Any, Set
import uuid
import math
import statistics

from ..contracts.models import (
    Transcript,
    HighlightCandidate,
    ScoreBreakdown,
    HeatmapData,
    WordTimestamp,
)
from .sentence_classifier import (
    SentenceClassifier,
    ClassifiedSentence,
    HOOK,
    CONTEXT,
    ESCALATION,
    REVELATION,
    PAYOFF,
    FILLER,
    SPONSOR,
    HOOK_QUESTION_WORDS,
    HOOK_BOLD_ABSOLUTES,
    HOOK_PROVOCATIVE,
    HOOK_IMPERATIVES,
    PAYOFF_CONCLUSION_MARKERS,
    PAYOFF_EMOTION_RESOLUTION,
    WEAK_OPENERS,
    WEAK_ENDINGS,
    PROVOCATIVE_THEY_HOOKS,
    CONTRAST_BUT_HOOKS,
    has_outcome,
    has_stakes,
)

PAYOFF_CLIMAX_MARKERS = frozenset({
    "changes everything", "blow your mind", "completely", "solution",
    "the reason is", "that is how", "that's how", "that is why", "that's why",
    "turns out", "it turns out", "in fact", "the point is", "my take",
    "at the end of the day", "the bottom line", "so yeah", "and that's",
    "i'm fine with", "i'm cool with", "worth it", "not worth it",
    "makes a big difference", "pretty cool", "peace", "let me know",
})

RHETORICAL_CLOSING_PATTERNS = (
    "would you", "could you", "what do you", "have you", "how about",
    "do you think", "will you", "should you", "can you",
)
from .dedupe import suppress_overlapping_candidates
from .audio_energy import AudioEnergyAnalyzer, MotionEnergyAnalyzer, AdaptiveCadenceScorer


class ArcDetector:
    """
    Discovers complete, high-retention highlight moments by scanning for
    strong hooks, escalating narrative context, and satisfying payoffs.
    """

    def __init__(
        self,
        classifier: Optional[SentenceClassifier] = None,
        default_min_duration: float = 15.0,
        default_max_duration: float = 60.0,
        audio_analyzer: Optional[Any] = None,
        motion_analyzer: Optional[Any] = None,
        media_path: Optional[str] = None,
    ):
        self.classifier = classifier or SentenceClassifier()
        self.default_min_duration = default_min_duration
        self.default_max_duration = default_max_duration
        self.audio_analyzer = audio_analyzer
        self.motion_analyzer = motion_analyzer
        self.media_path = media_path
        if self.audio_analyzer is None and media_path is not None:
            self.audio_analyzer = AudioEnergyAnalyzer(media_path=media_path)
        if self.motion_analyzer is None and media_path is not None:
            self.motion_analyzer = MotionEnergyAnalyzer(video_path=media_path)

    def discover_arcs(
        self,
        transcript: Transcript,
        min_duration: Optional[float] = None,
        max_duration: Optional[float] = None,
        heatmap: Optional[HeatmapData] = None,
        deduplicate: bool = True,
        audio_analyzer: Optional[Any] = None,
        motion_analyzer: Optional[Any] = None,
        media_path: Optional[str] = None,
    ) -> List[HighlightCandidate]:
        """
        Discovers complete narrative arcs within duration bounds.
        Each candidate is guaranteed to have a strong start and a strong end.
        """
        min_dur = min_duration or self.default_min_duration
        max_dur = max_duration or self.default_max_duration

        if transcript.duration_seconds and transcript.duration_seconds < min_dur and transcript.duration_seconds >= 5.0:
            min_dur = round(transcript.duration_seconds * 0.9, 1)

        classified_sentences = self.classifier.classify_transcript(transcript)
        if not classified_sentences:
            return []

        # Ground acoustic, motion, and cadence analyzers
        eff_audio_analyzer = audio_analyzer or self.audio_analyzer
        eff_motion_analyzer = motion_analyzer or self.motion_analyzer
        eff_media_path = media_path or self.media_path
        if eff_audio_analyzer is None and eff_media_path is not None:
            eff_audio_analyzer = AudioEnergyAnalyzer(media_path=eff_media_path)
        if eff_motion_analyzer is None and eff_media_path is not None:
            eff_motion_analyzer = MotionEnergyAnalyzer(video_path=eff_media_path)

        cadence_scorer = AdaptiveCadenceScorer(transcript)

        raw_candidates: List[HighlightCandidate] = []
        n = len(classified_sentences)

        # Performance optimization: precompute sentence word counts, cumulative word counts,
        # and standalone payoff scores once per transcript (O(N) instead of O(N*K)).
        word_counts = [len(s.text.split()) for s in classified_sentences]
        cum_words = [0]
        for wc in word_counts:
            cum_words.append(cum_words[-1] + wc)
        payoff_cache = [self._score_payoff_resolution(s) for s in classified_sentences]
        sentence_words = [
            {w for w in s.text.lower().replace("?", "").replace(".", "").split() if len(w) > 3}
            for s in classified_sentences
        ]
        sentence_types = [s.sentence_type for s in classified_sentences]
        has_transcript_words = any(bool(s.words) for s in classified_sentences)

        for i in range(n):
            start_sent = classified_sentences[i]

            # Hard gate 1: Never start on a sponsor segment
            if start_sent.sentence_type == SPONSOR:
                continue

            # Hard gate 2: Conversational boundary repair & dangling starter pruning
            first_word = start_sent.text.split()[0].lower().rstrip(".,!?:;") if start_sent.text.split() else ""
            is_quoted = start_sent.text.strip().startswith((">>", '"', "'"))
            lower_start = start_sent.text.lower().strip()
            is_they_hook = (first_word == "they" and any(lower_start.startswith(th) for th in PROVOCATIVE_THEY_HOOKS))
            is_but_hook = (first_word == "but" and any(lower_start.startswith(bh) for bh in CONTRAST_BUT_HOOKS))

            # Preceding acoustic pause / breath boundary
            if i == 0:
                silence_before = start_sent.start
            else:
                prev_sent = classified_sentences[i - 1]
                silence_before = max(0.0, start_sent.start - prev_sent.end)
            has_pause_boundary = silence_before > 0.35

            if first_word in WEAK_OPENERS and not is_but_hook and not is_quoted:
                # Allow conversational opening if preceded by acoustic pause boundary (> 0.35s)
                # or if it exhibits clear standalone complete sentence structure
                has_clear_structure = (
                    start_sent.confidence >= 0.85
                    and start_sent.sentence_type in (HOOK, REVELATION, CONTEXT, ESCALATION)
                    and word_counts[i] >= 6
                    and start_sent.text.strip().endswith((".", "!", "?"))
                )
                if not has_pause_boundary and not has_clear_structure:
                    continue
            if first_word == "they" and not is_they_hook and not is_quoted:
                has_clear_structure = (
                    start_sent.confidence >= 0.85
                    and start_sent.sentence_type in (HOOK, REVELATION, CONTEXT, ESCALATION)
                    and word_counts[i] >= 6
                    and start_sent.text.strip().endswith((".", "!", "?"))
                )
                if not has_pause_boundary and not has_clear_structure:
                    continue

            # Hard gate 3: Prefer starting on HOOK, REVELATION, or strong CONTEXT.
            # Skip pure FILLER or SPONSOR starts.
            if start_sent.sentence_type in (FILLER, SPONSOR):
                continue

            # Precompute hook score once for this start sentence
            hook_score = self._score_hook_strength(start_sent, has_pause_boundary=has_pause_boundary)

            # Scan forward to discover matching payoffs within duration window
            arc_sentences: List[ClassifiedSentence] = [start_sent]
            hook_evals: List[Tuple[float, int, float, List[ClassifiedSentence], int]] = []

            for j in range(i + 1, n):
                end_sent = classified_sentences[j]

                # Stop if we hit a sponsor read
                if end_sent.sentence_type == SPONSOR:
                    break

                arc_sentences.append(end_sent)
                arc_dur = end_sent.end - start_sent.start

                if arc_dur > max_dur:
                    break

                if arc_dur >= min_dur:
                    # Check end boundary quality
                    end_text = end_sent.text.strip()
                    ends_sentence = end_text.endswith((".", "!", "?"))
                    
                    # Reject weak trailing hedges ("kind of", "sort of", "i guess")
                    end_lower = end_text.lower()
                    has_weak_ending = any(w in end_lower[-30:] for w in WEAK_ENDINGS)

                    if ends_sentence and not has_weak_ending:
                        cand_num_words = cum_words[j + 1] - cum_words[i]
                        p_score = min(
                            10.0,
                            payoff_cache[j] + self._compute_contextual_payoff_bonus(
                                start_sent, end_sent, h_words=sentence_words[i], p_words=sentence_words[j]
                            )
                        )
                        a_score = self._score_arc_completeness(arc_sentences, precomputed_types=sentence_types[i : j + 1])
                        d_score = self._score_speech_dynamics(
                            arc_sentences, arc_dur, cadence_scorer=cadence_scorer, num_words=cand_num_words, has_words=has_transcript_words
                        )
                        approx_score = hook_score * 3.0 + p_score * 2.5 + a_score * 2.0 + d_score * 1.0

                        # Topological retention alignment: heavily prioritize arcs that cover real viewer replay peaks
                        if heatmap and getattr(heatmap, "peaks", None):
                            for pk in heatmap.peaks:
                                if start_sent.start <= pk.center_time <= end_sent.end:
                                    if pk.classification == "GLOBAL_MAXIMA":
                                        approx_score += 25.0 * pk.intensity
                                    elif pk.classification == "SPIKE_PAYOFF":
                                        approx_score += 15.0 * pk.intensity
                                    else:
                                        approx_score += 8.0 * pk.intensity
                                    break

                        hook_evals.append((approx_score, j, arc_dur, cand_num_words))

            if hook_evals:
                # Keep top 2 distinctly-sized candidate candidates for this hook
                hook_evals.sort(key=lambda e: e[0], reverse=True)
                selected_evals = [hook_evals[0]]
                if len(hook_evals) > 1:
                    for ev in hook_evals[1:]:
                        if abs(ev[2] - hook_evals[0][2]) >= 8.0:
                            selected_evals.append(ev)
                            break

                for _, j, _, ev_words in selected_evals:
                    ev_sents = classified_sentences[i : j + 1]
                    cand = self._evaluate_and_build_candidate(
                        start_sent=start_sent,
                        end_sent=classified_sentences[j],
                        arc_sentences=ev_sents,
                        transcript=transcript,
                        heatmap=heatmap,
                        audio_analyzer=eff_audio_analyzer,
                        motion_analyzer=eff_motion_analyzer,
                        cadence_scorer=cadence_scorer,
                        has_pause_boundary=has_pause_boundary,
                        precomputed_hook_score=hook_score,
                        precomputed_payoff_score=payoff_cache[j],
                        precomputed_num_words=ev_words,
                        hook_words=sentence_words[i],
                        payoff_words=sentence_words[j],
                    )
                    if cand and cand.validate_bounds(transcript.duration_seconds or classified_sentences[j].end):
                        raw_candidates.append(cand)

        if not raw_candidates:
            return []

        raw_candidates.sort(key=lambda c: c.score, reverse=True)

        if deduplicate:
            # De-duplicate the full list. Cutting to the top 150 first let the many
            # overlapping windows around a few replay peaks fill every slot, so other
            # moments of a long video (a 25-minute one yields ~1,000 windows) vanished.
            return suppress_overlapping_candidates(raw_candidates, iou_threshold=0.40, containment_threshold=0.65)
        return raw_candidates[:150]

    def _evaluate_and_build_candidate(
        self,
        start_sent: ClassifiedSentence,
        end_sent: ClassifiedSentence,
        arc_sentences: List[ClassifiedSentence],
        transcript: Transcript,
        heatmap: Optional[HeatmapData] = None,
        audio_analyzer: Optional[Any] = None,
        motion_analyzer: Optional[Any] = None,
        cadence_scorer: Optional[AdaptiveCadenceScorer] = None,
        has_pause_boundary: bool = False,
        precomputed_hook_score: Optional[float] = None,
        precomputed_payoff_score: Optional[float] = None,
        precomputed_num_words: Optional[int] = None,
        hook_words: Optional[Set[str]] = None,
        payoff_words: Optional[Set[str]] = None,
    ) -> Optional[HighlightCandidate]:
        """Evaluates candidate arc across multi-signal dimensions and constructs candidate."""
        w_start = start_sent.start
        w_end = end_sent.end
        w_dur = w_end - w_start

        if w_dur <= 0.0 or w_end <= w_start:
            return None

        first_sentence_text = start_sent.text.strip()
        last_sentence_text = end_sent.text.strip()

        # 1. Hook Strength Score (0.0 - 10.0)
        if precomputed_hook_score is not None:
            hook_score = precomputed_hook_score
        else:
            hook_score = self._score_hook_strength(start_sent, has_pause_boundary=has_pause_boundary)

        # 2. Payoff Resolution Score (0.0 - 10.0)
        if precomputed_payoff_score is not None:
            payoff_score = precomputed_payoff_score
        else:
            payoff_score = self._score_payoff_resolution(end_sent)
        payoff_score = min(
            10.0,
            payoff_score + self._compute_contextual_payoff_bonus(
                start_sent, end_sent, h_words=hook_words, p_words=payoff_words
            )
        )

        # 3. Arc Completeness Score (0.0 - 10.0)
        arc_score = self._score_arc_completeness(arc_sentences)

        # 4. Speech Dynamics & Pacing (0.0 - 10.0)
        pacing_score = self._score_speech_dynamics(
            arc_sentences,
            w_dur,
            cadence_scorer=cadence_scorer,
            num_words=precomputed_num_words,
        )

        # 5. Acoustic Energy Score (0.0 - 10.0)
        if audio_analyzer is not None:
            audio_energy_score = audio_analyzer.evaluate_interval(w_start, w_end)
        else:
            audio_energy_score = 7.0

        # 6. Visual Score (0.0 - 10.0)
        if motion_analyzer is not None:
            visual_score = motion_analyzer.evaluate_interval(w_start, w_end)
        else:
            visual_score = 8.0

        # 7. Audience Retention / Heatmap (0.0 - 10.0)
        heatmap_score = 0.0
        heatmap_rationale = ""
        if heatmap:
            peaks = [pk for pk in heatmap.peaks if w_start <= pk.center_time <= w_end]
            if peaks:
                top_pk = max(peaks, key=lambda p: p.intensity)
                if top_pk.classification == "GLOBAL_MAXIMA":
                    heatmap_score = 10.0
                    heatmap_rationale = f", Heatmap=10.0/10 (Global #1 Peak {top_pk.intensity*100:.0f}%)"
                elif top_pk.classification == "SPIKE_PAYOFF":
                    heatmap_score = min(top_pk.intensity * 9.0 + top_pk.prominence * 6.0, 9.8)
                    heatmap_rationale = f", Heatmap={heatmap_score:.1f}/10 (Replay Spike {top_pk.intensity*100:.0f}%)"
                else:
                    heatmap_score = min(top_pk.intensity * 9.0 + top_pk.prominence * 5.0, 9.2)
                    heatmap_rationale = f", Heatmap={heatmap_score:.1f}/10 (Engagement Wave {top_pk.intensity*100:.0f}%)"
            elif heatmap.points:
                pts = [p.value for p in heatmap.points if p.end_time >= w_start and p.start_time <= w_end]
                if pts:
                    avg_val = sum(pts) / len(pts)
                    heatmap_score = round(avg_val * 8.0, 1)
                    if heatmap_score >= 4.0:
                        heatmap_rationale = f", Heatmap={heatmap_score:.1f}/10 (Avg {avg_val*100:.0f}%)"

        breakdown = ScoreBreakdown(
            hook_score=round(hook_score, 1),
            moment_score=round(payoff_score, 1),
            coherence_score=round(arc_score, 1),
            pacing_score=round(pacing_score, 1),
            audio_energy_score=round(audio_energy_score, 1),
            visual_score=round(visual_score, 1),
            heatmap_score=round(heatmap_score, 1),
            confidence=0.88,
            rationale=(
                f"Hook={hook_score:.1f}/10 [{start_sent.sentence_type}], "
                f"Payoff={payoff_score:.1f}/10 [{end_sent.sentence_type}], "
                f"Arc={arc_score:.1f}/10, Dynamics={pacing_score:.1f}/10, "
                f"Audio={audio_energy_score:.1f}/10"
                f"{heatmap_rationale}."
            ),
        )

        composite = breakdown.compute_composite_score()

        cid = f"cand-arc-{transcript.video_id}-{int(w_start*10)}_{int(w_dur*10)}"
        full_text = " ".join(s.text for s in arc_sentences).strip()
        return HighlightCandidate(
            candidate_id=cid,
            video_id=transcript.video_id,
            start_seconds=round(w_start, 2),
            end_seconds=round(w_end, 2),
            duration_seconds=round(w_dur, 2),
            score=composite,
            breakdown=breakdown,
            hook_title=first_sentence_text[:60] + ("..." if len(first_sentence_text) > 60 else ""),
            suggested_description=f"Highlight from {transcript.video_id}: {full_text[:120]}...",
            rationale=f"Narrative Arc ({w_dur:.1f}s): {breakdown.rationale}",
            transcript_text=full_text,
        )

    def _score_hook_strength(self, sent: ClassifiedSentence, has_pause_boundary: bool = False) -> float:
        """Evaluates opening sentence capture power (0.0 to 10.0)."""
        score = 4.0
        text = sent.text.strip()
        lower = text.lower()
        words = text.split()
        first_word = words[0].lower().rstrip(".,!?:;") if words else ""

        # Question hook
        if first_word in HOOK_QUESTION_WORDS and text.endswith("?"):
            score += 3.0
        elif first_word in HOOK_QUESTION_WORDS:
            score += 1.5

        # Bold absolute
        if any(ba in lower for ba in HOOK_BOLD_ABSOLUTES):
            score += 2.0

        # Provocative opening
        if any(p in lower for p in HOOK_PROVOCATIVE):
            score += 2.0

        # Imperative opening ("Look", "Listen", "Stop")
        if first_word in HOOK_IMPERATIVES:
            score += 1.5

        # Stakes: what is on the line ("whoever survives wins 456 grand")
        if has_stakes(lower):
            score += 2.0

        # Direct address
        if first_word == "you" or "you " in lower[:20]:
            score += 1.0

        # Punchy shortness
        if len(words) <= 10:
            score += 1.0

        # Weak dangling opener penalty or contrast hook boost (mitigated by acoustic pause boundary)
        is_they_hook = (first_word == "they" and any(lower.startswith(th) for th in PROVOCATIVE_THEY_HOOKS))
        is_but_hook = (first_word == "but" and any(lower.startswith(bh) for bh in CONTRAST_BUT_HOOKS))

        # Sentence type boost
        if sent.sentence_type == HOOK:
            score += 1.5
        elif sent.sentence_type == REVELATION:
            score += 1.0
        elif sent.sentence_type == ESCALATION and is_but_hook:
            score += 1.5

        if is_but_hook:
            score += 1.5
        elif first_word in WEAK_OPENERS:
            score -= 1.0 if has_pause_boundary else 3.0
        elif first_word == "they" and not is_they_hook:
            score -= 1.0 if has_pause_boundary else 2.5

        return max(1.0, min(10.0, score))

    def _score_payoff_resolution(self, sent: ClassifiedSentence, full_text: str = "") -> float:
        """Evaluates closing payoff and conclusion power (0.0 to 10.0)."""
        score = 4.0
        text = sent.text.strip()
        lower = text.lower()

        # Strong terminal punctuation
        if text.endswith("!"):
            score += 2.0
        elif text.endswith("."):
            score += 1.0

        # Rhetorical closing question
        if text.endswith("?"):
            if any(lower.startswith(q) for q in RHETORICAL_CLOSING_PATTERNS):
                score += 2.5
            else:
                score += 1.5

        # Climax markers
        if any(c in lower for c in PAYOFF_CLIMAX_MARKERS):
            score += 2.0

        # Conclusion markers
        if any(m in lower for m in PAYOFF_CONCLUSION_MARKERS):
            score += 2.5

        # Emotional resolution
        if any(e in lower for e in PAYOFF_EMOTION_RESOLUTION):
            score += 2.0

        # Outcome of a challenge or game ("you're eliminated", "you just won")
        if has_outcome(lower):
            score += 2.5

        # Sentence type boost
        if sent.sentence_type in (PAYOFF, REVELATION):
            score += 1.5

        # Weak ending penalty
        last_30 = lower[-30:] if len(lower) > 30 else lower
        if any(w in last_30 for w in WEAK_ENDINGS):
            score -= 2.5

        return max(1.0, min(10.0, score))

    def _compute_contextual_payoff_bonus(
        self,
        hook: ClassifiedSentence,
        payoff: ClassifiedSentence,
        h_words: Optional[Set[str]] = None,
        p_words: Optional[Set[str]] = None,
    ) -> float:
        """Computes contextual payoff bonus when ending resolves opening hook or question."""
        bonus = 0.0
        h_text = hook.text.strip().lower()
        p_text = payoff.text.strip().lower()

        # Hook is a question or premise and payoff provides answer or resolution
        if h_text.endswith("?") or any(h_text.startswith(q) for q in ("why", "how", "what", "is", "can", "could")):
            if any(m in p_text for m in ("turns out", "the reason", "because", "actually", "the answer", "real reason", "in fact", "premature")):
                bonus += 1.5
            elif payoff.sentence_type in (PAYOFF, REVELATION):
                bonus += 1.0

        # Lexical or thematic overlap
        if h_words is None:
            h_words = {w for w in h_text.replace("?", "").replace(".", "").split() if len(w) > 3}
        if p_words is None:
            p_words = {w for w in p_text.replace("?", "").replace(".", "").split() if len(w) > 3}
        if len(h_words & p_words) >= 1:
            bonus += 0.5

        return min(3.0, bonus)

    def _score_arc_completeness(
        self,
        sentences: List[ClassifiedSentence],
        precomputed_types: Optional[List[str]] = None,
    ) -> float:
        """Evaluates narrative structure: setup -> escalation -> payoff (0.0 to 10.0)."""
        score = 6.0
        if sentences:
            first_text = sentences[0].text.strip()
            last_text = sentences[-1].text.strip()
            if first_text and first_text[0].isupper():
                score += 1.0
            if last_text and last_text.endswith((".", "!", "?")):
                score += 1.0

        types = precomputed_types if precomputed_types is not None else [s.sentence_type for s in sentences]

        # Contains escalation / tension
        if ESCALATION in types:
            score += 1.0

        # Contains revelation / insight
        if REVELATION in types:
            score += 1.0

        # Low filler ratio
        filler_count = types.count(FILLER)
        filler_ratio = filler_count / max(len(types), 1)
        if filler_ratio < 0.10:
            score += 0.5
        elif filler_ratio > 0.25:
            score -= 2.0

        # Diversity of sentence roles (setup != payoff)
        if sentences[0].sentence_type != sentences[-1].sentence_type:
            score += 0.5

        return max(1.0, min(10.0, score))

    def _score_speech_dynamics(
        self,
        sentences: List[ClassifiedSentence],
        total_dur: float,
        cadence_scorer: Optional[AdaptiveCadenceScorer] = None,
        num_words: Optional[int] = None,
        has_words: Optional[bool] = None,
    ) -> float:
        """Evaluates pacing, tempo variance, and dramatic pauses (0.0 to 10.0)."""
        words_present = has_words if has_words is not None else any(s.words for s in sentences)
        all_words: List[WordTimestamp] = [w for s in sentences for w in s.words] if words_present else []
        if cadence_scorer and cadence_scorer.is_available and all_words:
            base_score = cadence_scorer.score_cadence(
                words=all_words,
                duration=total_dur,
                sentences=sentences,
            )
            # Bonus for dramatic pauses between sentences (0.35s to 1.2s gap)
            pause_beats = 0
            for k in range(len(sentences) - 1):
                gap = sentences[k + 1].start - sentences[k].end
                if 0.35 <= gap <= 1.2:
                    pause_beats += 1

            if 1 <= pause_beats <= 4:
                base_score = min(10.0, base_score + 0.5)

            return max(1.0, min(10.0, base_score))

        if num_words is None:
            num_words = sum(len(s.text.split()) for s in sentences)
        avg_wpm = (num_words / max(total_dur, 1.0)) * 60.0

        # Baseline WPM cadence scoring fallback
        score = 6.0
        if 135.0 <= avg_wpm <= 185.0:
            score += 2.5
        elif 110.0 <= avg_wpm <= 210.0:
            score += 1.5
        elif 80.0 <= avg_wpm < 110.0:
            score += 0.5
        else:
            score -= 0.5

        # If word timestamps are available, measure 3-act tempo variance
        if len(all_words) >= 9 and total_dur >= 10.0:
            third = total_dur / 3.0
            t_start = sentences[0].start
            w1 = [w for w in all_words if w.start < t_start + third]
            w2 = [w for w in all_words if t_start + third <= w.start < t_start + 2 * third]
            w3 = [w for w in all_words if w.start >= t_start + 2 * third]

            if w1 and w2 and w3:
                wpm1 = (len(w1) / third) * 60.0
                wpm2 = (len(w2) / third) * 60.0
                wpm3 = (len(w3) / third) * 60.0

                try:
                    tempo_stdev = statistics.stdev([wpm1, wpm2, wpm3])
                    # Dynamic modulation (speeding up in middle / settling at end)
                    if 8.0 <= tempo_stdev <= 60.0:
                        score += 1.5
                except statistics.StatisticsError:
                    pass

        # Check for dramatic pauses between sentences (0.3s to 1.2s gap is dramatic, not dead air)
        pause_beats = 0
        for k in range(len(sentences) - 1):
            gap = sentences[k + 1].start - sentences[k].end
            if 0.35 <= gap <= 1.2:
                pause_beats += 1

        if 1 <= pause_beats <= 4:
            score += 1.0

        return max(1.0, min(10.0, score))

