"""
Word-timed transcripts from YouTube's own caption tracks.

A video can carry two English tracks:

* the uploaded (human) track: the right words, punctuation and casing, but timed
  per line only;
* the automatic (speech-recognition) track, ``en-orig``: a start time for every
  word, but misheard words ("red leg right" for "red light").

Burned-in captions need both: the human words, each shown when it is spoken.
``merge_tracks`` aligns the two word streams and gives every human word the time
of the spoken word it lines up with. When only one track exists the other
builders below are used instead.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..contracts.models import Transcript, TranscriptSegment, WordTimestamp

# A word shown on screen longer than this is assumed to run into a pause.
MAX_WORD_SECONDS = 0.8
# How long the last word of a spoken run is assumed to last.
TAIL_WORD_SECONDS = 0.45

_INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
# "[Mr. Beast]", "[Applause]", "(crowd cheering)", "[ __ ]" (a bleeped word):
# speaker tags and sound cues. ">>" marks a change of speaker.
_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|>>+")
# Each word of a multi-word speech-recognition piece is assumed to last at most this.
_PIECE_WORD_SECONDS = 0.35


def clean_caption_text(text: str) -> str:
    """Caption text without invisible characters, tags, sound cues or speaker marks."""
    text = _TAGS.sub(" ", _INVISIBLE.sub("", text).replace("\n", " "))
    return " ".join(w.lstrip("-") for w in text.split() if w.strip("-"))

AutoWord = Tuple[str, float]           # (word, start)
HumanLine = Tuple[float, float, str]   # (start, end, text)


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9']", "", word.lower())


def parse_auto_words(json3: Dict[str, Any]) -> List[AutoWord]:
    """Words and start times from a speech-recognition json3 track.

    A piece is usually one word, but can be a whole phrase (">> You're kidding.")
    with one start time; its words are then spread over the time up to the next
    piece.
    """
    pieces: List[Tuple[float, List[str]]] = []
    for ev in json3.get("events", []) or []:
        t0 = ev.get("tStartMs")
        if t0 is None:
            continue
        for seg in ev.get("segs", []) or []:
            tokens = clean_caption_text(seg.get("utf8", "")).split()
            if tokens:
                pieces.append(((t0 + seg.get("tOffsetMs", 0)) / 1000.0, tokens))
    pieces.sort(key=lambda p: p[0])

    words: List[AutoWord] = []
    for idx, (start, tokens) in enumerate(pieces):
        span = _PIECE_WORD_SECONDS * len(tokens)
        if idx + 1 < len(pieces):
            span = min(span, max(pieces[idx + 1][0] - start, 0.0))
        step = span / len(tokens)
        words.extend((tok, start + k * step) for k, tok in enumerate(tokens))
    return words


def parse_human_lines(json3: Dict[str, Any]) -> List[HumanLine]:
    """Caption lines from an uploaded json3 track, cleaned and de-duplicated.

    Rolling-display tracks repeat each line in two consecutive events; tags and
    sound cues are removed because they are not speech.
    """
    lines: List[HumanLine] = []
    last_text: Optional[str] = None
    for ev in json3.get("events", []) or []:
        t0 = ev.get("tStartMs")
        if t0 is None:
            continue
        text = clean_caption_text("".join(seg.get("utf8", "") for seg in ev.get("segs", []) or []))
        if not text or text == last_text:
            continue
        last_text = text
        start = t0 / 1000.0
        lines.append((start, start + ev.get("dDurationMs", 0) / 1000.0, text))
    return lines


def _segments_from_words(timed: Sequence[Tuple[str, float, float, int]]) -> List[TranscriptSegment]:
    """Groups (word, start, end, line_index) into one segment per line."""
    segments: List[TranscriptSegment] = []
    current: List[WordTimestamp] = []
    current_line: Optional[int] = None

    def flush() -> None:
        if current:
            segments.append(TranscriptSegment(
                segment_id=len(segments),
                start=current[0].start,
                end=max(current[-1].end, current[0].start + 0.1),
                text=" ".join(w.word for w in current),
                speaker_tag="SPEAKER_00",
                words=list(current),
            ))

    for word, start, end, line in timed:
        if line != current_line:
            flush()
            current = []
            current_line = line
        current.append(WordTimestamp(word=word, start=round(start, 3), end=round(end, 3), confidence=0.97))
    flush()
    return segments


def _word_ends(starts: Sequence[float], spoken_until: Sequence[Optional[float]]) -> List[float]:
    """End time for each word: the next word's start, at most MAX_WORD_SECONDS later.

    ``spoken_until`` overrides that for a word standing in for several spoken ones
    ("$456,000" for "four hundred and fifty six thousand dollars").
    """
    ends: List[float] = []
    for i, st in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else None
        end = st + MAX_WORD_SECONDS
        if spoken_until[i] is not None:
            end = max(end, spoken_until[i])  # type: ignore[arg-type]
        if nxt is not None and nxt > st:
            end = min(end, nxt)
        ends.append(max(end, st + 0.08))
    return ends


# Words closer together than this were squeezed in, not spoken.
_SQUEEZED_SECONDS = 0.04
# A word timed further than this outside its caption line's display time is misplaced.
_OUTSIDE_LINE_SECONDS = 1.0


def _respace_unheard_runs(
    starts: List[float],
    heard: Sequence[bool],
    human: Sequence[Tuple[str, int]],
    lines: Sequence[HumanLine],
) -> List[float]:
    """Re-spaces words the speech track did not hear, using the caption line times.

    When speech recognition misses a stretch ("Oh, you passed. I ain't moving."),
    the human words of that stretch are squeezed into the gap before the next heard
    word, or borrow the time of a word heard seconds later. Each such run is spread
    from its caption line's start to the next well-timed word instead.

    Only words without a matching spoken word are moved (``heard`` is False): caption
    lines can run seconds ahead of the speech, so a heard word's time is kept even
    when it falls outside its line.
    """
    n = len(starts)
    if n < 2:
        return starts

    def window(k: int) -> Tuple[float, float]:
        li = human[k][1]
        start, end, _ = lines[li]
        stop = lines[li + 1][0] if li + 1 < len(lines) else end
        return start, max(stop, end, start)

    suspect = [False] * n
    for k in range(n):
        lo, hi = window(k)
        if starts[k] < lo - _OUTSIDE_LINE_SECONDS or starts[k] > hi + _OUTSIDE_LINE_SECONDS:
            suspect[k] = True
        if k + 1 < n and abs(starts[k + 1] - starts[k]) < _SQUEEZED_SECONDS:
            suspect[k] = suspect[k + 1] = True
    suspect = [bad and not heard[k] for k, bad in enumerate(suspect)]

    out = list(starts)
    k = 0
    while k < n:
        if not suspect[k]:
            k += 1
            continue
        j = k
        while j < n and suspect[j]:
            j += 1
        # Take in the rest of the unheard words of the lines at either end, so a
        # line is never split between moved and unmoved words.
        while k > 0 and not heard[k - 1] and human[k - 1][1] == human[k][1]:
            k -= 1
        while j < n and not heard[j] and human[j][1] == human[j - 1][1]:
            j += 1
        lower = window(k)[0]
        if k > 0:
            lower = max(lower, out[k - 1] + 0.08)
        upper = starts[j] if j < n else max(window(j - 1)[1], lower + 0.25 * (j - k))
        if upper - lower < 0.08 * (j - k):
            k = j
            continue
        # Each caption line's words go where that line was shown, so pauses between
        # lines stay pauses; if the lines leave too little room, spread the run evenly.
        placed: List[float] = []
        m = k
        while m < j:
            li = human[m][1]
            e = m
            while e < j and human[e][1] == li:
                e += 1
            line_start, line_end, _ = lines[li]
            lo = max(line_start, placed[-1] + 0.08 if placed else lower, lower)
            hi = min(max(line_end, lo + 0.25 * (e - m)), window(m)[1], upper)
            if hi - lo < 0.08 * (e - m):
                placed = []
                break
            placed.extend(lo + (q - m) * (hi - lo) / (e - m) for q in range(m, e))
            m = e
        if len(placed) == j - k:
            out[k:j] = placed
        else:
            step = (upper - lower) / (j - k)
            out[k:j] = [lower + (m - k) * step for m in range(k, j)]
        k = j
    return out


def merge_tracks(lines: Sequence[HumanLine], auto: Sequence[AutoWord]) -> List[TranscriptSegment]:
    """Human words with speech-recognition timings (see module docstring)."""
    human: List[Tuple[str, int]] = []
    for li, (_, _, text) in enumerate(lines):
        human.extend((w, li) for w in text.split() if _norm(w))
    if not human or not auto:
        return []

    matcher = difflib.SequenceMatcher(
        a=[_norm(w) for w, _ in auto], b=[_norm(w) for w, _ in human], autojunk=False
    )
    starts: List[Optional[float]] = [None] * len(human)
    spoken_until: List[Optional[float]] = [None] * len(human)
    heard = [False] * len(human)  # timed by a matching spoken word
    for tag, a0, a1, b0, b1 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(b1 - b0):
                starts[b0 + k] = auto[a0 + k][1]
                heard[b0 + k] = True
        elif tag == "replace":
            # Walk both runs in order. A human word spelled like a nearby spoken one
            # ("want"/"won") takes its time; any other takes the next spoken word's
            # start ("$456,000" starts where "four" is said). Only the replaced spoken
            # words are used: the gap to the next one may be a silence.
            ai = a0
            for k in range(b0, b1):
                target = _norm(human[k][0])
                match = next(
                    (j for j in range(ai, min(ai + 3, a1))
                     if difflib.SequenceMatcher(a=target, b=_norm(auto[j][0])).ratio() >= 0.6),
                    None,
                )
                if match is not None:
                    heard[k] = True
                elif ai < a1:
                    match = ai
                if match is not None:
                    starts[k] = auto[match][1]
                    ai = match + 1
            spoken_until[b1 - 1] = auto[a1 - 1][1] + TAIL_WORD_SECONDS
        # "insert" words (no spoken counterpart) are placed below; "delete" words
        # (heard but not in the human text) are dropped.

    # Words still without a time sit between two timed neighbours: space each run evenly.
    i = 0
    while i < len(starts):
        if starts[i] is not None:
            i += 1
            continue
        j = i
        while j < len(starts) and starts[j] is None:
            j += 1
        prev = starts[i - 1] if i > 0 else None
        nxt = starts[j] if j < len(starts) else None
        run = j - i
        if prev is None and nxt is None:
            return []
        if prev is None:
            prev = max(0.0, nxt - 0.25 * (run + 1))  # type: ignore[operator]
        if nxt is None:
            nxt = prev + 0.25 * (run + 1)
        for k in range(run):
            starts[i + k] = prev + (nxt - prev) * (k + 1) / (run + 1)
        i = j

    timed_starts = _respace_unheard_runs([float(s) for s in starts], heard, human, lines)  # type: ignore[arg-type]
    for k in range(1, len(timed_starts)):  # never step backwards
        if timed_starts[k] < timed_starts[k - 1]:
            timed_starts[k] = timed_starts[k - 1] + 0.01
    ends = _word_ends(timed_starts, spoken_until)
    return _segments_from_words(
        [(human[k][0], timed_starts[k], ends[k], human[k][1]) for k in range(len(human))]
    )


def auto_only(auto: Sequence[AutoWord], words_per_segment: int = 12) -> List[TranscriptSegment]:
    """Speech-recognition words grouped into short segments."""
    if not auto:
        return []
    starts = [s for _, s in auto]
    ends = _word_ends(starts, [None] * len(starts))
    return _segments_from_words(
        [(w, starts[k], ends[k], k // words_per_segment) for k, (w, _) in enumerate(auto)]
    )


def human_only(lines: Sequence[HumanLine]) -> List[TranscriptSegment]:
    """Human words spread evenly across each line's display time."""
    timed: List[Tuple[str, float, float, int]] = []
    for li, (start, end, text) in enumerate(lines):
        words = [w for w in text.split() if _norm(w)]
        if not words:
            continue
        stop = lines[li + 1][0] if li + 1 < len(lines) else end
        stop = min(max(stop, start + 0.2 * len(words)), end if end > start else stop)
        step = max((stop - start) / len(words), 0.08)
        for k, w in enumerate(words):
            timed.append((w, start + k * step, start + (k + 1) * step, li))
    return _segments_from_words(timed)


def build_transcript(
    video_id: str,
    duration_seconds: float,
    human_json3: Optional[Dict[str, Any]],
    auto_json3: Optional[Dict[str, Any]],
    language: str = "en",
) -> Optional[Transcript]:
    """Best transcript the tracks allow: merged, then auto only, then human only."""
    lines = parse_human_lines(human_json3) if human_json3 else []
    auto = parse_auto_words(auto_json3) if auto_json3 else []
    for provider, segments in (
        ("youtube-captions-merged", merge_tracks(lines, auto) if lines and auto else []),
        ("youtube-captions-auto", auto_only(auto) if auto else []),
        ("youtube-captions-human", human_only(lines) if lines else []),
    ):
        if segments:
            return Transcript(
                video_id=video_id,
                language=language,
                duration_seconds=float(duration_seconds or segments[-1].end),
                text=" ".join(s.text for s in segments),
                segments=segments,
                provider=provider,
            )
    return None


__all__ = [
    "parse_auto_words", "parse_human_lines", "merge_tracks", "auto_only", "human_only", "build_transcript",
]
