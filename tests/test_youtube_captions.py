"""Merging YouTube's human and speech-recognition caption tracks (no network)."""

from src.yt_clipping.transcription.youtube_captions import (
    MAX_WORD_SECONDS,
    build_transcript,
    merge_tracks,
    parse_auto_words,
    parse_human_lines,
)


def _auto(words_and_starts):
    """A json3 speech track with one event per word."""
    return {"events": [{"tStartMs": int(s * 1000), "segs": [{"utf8": w}]} for w, s in words_and_starts]}


def _human(lines):
    """A json3 uploaded track; each line is shown twice, as YouTube's rolling display does."""
    events = []
    for start, end, text in lines:
        ev = {"tStartMs": int(start * 1000), "dDurationMs": int((end - start) * 1000), "segs": [{"utf8": text}]}
        events.extend([ev, dict(ev)])
    return {"events": events}


def _words(segments):
    return [(w.word, round(w.start, 2), round(w.end, 2)) for s in segments for w in s.words]


def test_human_lines_drop_repeats_tags_cues_and_invisible_characters():
    lines = parse_human_lines(_human([
        (0.0, 2.0, "\u200b[Mr. Beast] I recreated\u200b every set"),
        (2.0, 4.0, "(crowd cheering) -You're out."),
    ]))
    assert [t for _, _, t in lines] == ["I recreated every set", "You're out."]


def test_speech_track_drops_speaker_marks_and_cues_and_splits_phrase_pieces():
    track = {"events": [
        {"tStartMs": 1000, "segs": [{"utf8": "[Music]"}]},
        {"tStartMs": 2000, "segs": [{"utf8": ">> You're"}, {"utf8": " kidding.", "tOffsetMs": 300}]},
        {"tStartMs": 3000, "segs": [{"utf8": ">> Oh, [\u00a0__\u00a0] no way."}]},
        {"tStartMs": 4000, "segs": [{"utf8": "next"}]},
    ]}
    words = [(w, round(s, 2)) for w, s in parse_auto_words(track)]
    assert words == [("You're", 2.0), ("kidding.", 2.3),
                     ("Oh,", 3.0), ("no", 3.33), ("way.", 3.67), ("next", 4.0)]


def test_misheard_words_take_the_human_spelling_and_the_spoken_time():
    auto = parse_auto_words(_auto([("next", 48.4), ("red", 48.6), ("leg", 48.9), ("right", 49.1)]))
    lines = parse_human_lines(_human([(48.0, 50.0, "next red light, right?")]))
    words = _words(merge_tracks(lines, auto))
    assert [w for w, _, _ in words] == ["next", "red", "light,", "right?"]
    assert words[2][1] == 48.9  # "light," is shown when "leg" was heard


def test_a_number_written_as_digits_starts_with_the_spoken_number_and_lasts_until_it_ends():
    spoken = [("you", 13.4), ("just", 13.5), ("won", 13.7), ("four", 14.1), ("hundred", 14.3),
              ("fifty", 15.0), ("six", 15.4), ("thousand", 15.7), ("dollars", 16.4), ("and", 17.4)]
    lines = parse_human_lines(_human([(13.0, 17.0, "you just won $456,000,"), (17.0, 18.0, "and")]))
    words = dict((w, (s, e)) for w, s, e in _words(merge_tracks(lines, parse_auto_words(_auto(spoken)))))
    assert words["$456,000,"][0] == 14.1
    assert words["$456,000,"][1] >= 16.4  # still on screen while "dollars" is said


def test_words_missing_from_the_speech_track_are_spaced_evenly_between_neighbours():
    auto = parse_auto_words(_auto([("we", 10.0), ("go", 12.0)]))
    lines = parse_human_lines(_human([(10.0, 13.0, "we all really go")]))
    starts = [s for _, s, _ in _words(merge_tracks(lines, auto))]
    assert starts == [10.0, 10.67, 11.33, 12.0]


def test_no_word_is_held_across_a_long_silence():
    auto = parse_auto_words(_auto([("wait", 1.0), ("now", 9.0)]))
    lines = parse_human_lines(_human([(1.0, 2.0, "wait"), (9.0, 10.0, "now")]))
    first = _words(merge_tracks(lines, auto))[0]
    assert first[2] - first[1] <= MAX_WORD_SECONDS + 1e-6


def test_build_transcript_prefers_merged_then_auto_then_human():
    auto = _auto([("hello", 1.0), ("there", 1.4)])
    human = _human([(1.0, 2.0, "Hello there.")])
    assert build_transcript("v", 5.0, human, auto).provider == "youtube-captions-merged"
    assert build_transcript("v", 5.0, None, auto).provider == "youtube-captions-auto"
    only_human = build_transcript("v", 5.0, human, None)
    assert only_human.provider == "youtube-captions-human"
    # Human-only words are spread across the line, not stacked on its start.
    starts = [w.start for w in only_human.segments[0].words]
    assert starts[1] > starts[0]
    assert build_transcript("v", 5.0, None, None) is None


# --- The transcriber only uses YouTube captions when they fit the local media ---

import io
import json
import sys
import types

import pytest

from src.yt_clipping.transcription.transcriber import LocalTranscriber


@pytest.fixture
def fake_youtube(monkeypatch):
    """A yt_dlp stand-in reporting a 120s video with both caption tracks."""
    calls = []
    human = _human([(1.0, 2.0, "Hello there.")])
    auto = _auto([("hello", 1.0), ("there", 1.4)])

    class YoutubeDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            calls.append(url)
            return {
                "duration": 120.0,
                "language": "en",
                "subtitles": {"en": [{"ext": "json3", "url": "https://captions.test/human"}]},
                "automatic_captions": {"en-orig": [{"ext": "json3", "url": "https://captions.test/auto"}]},
            }

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YoutubeDL))
    payloads = {"https://captions.test/human": human, "https://captions.test/auto": auto}
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=0: io.BytesIO(json.dumps(payloads[req.full_url]).encode()),
    )
    monkeypatch.setenv("YTC_YOUTUBE_CAPTIONS", "1")
    return calls


def test_captions_are_merged_for_a_full_youtube_video(fake_youtube, tmp_path):
    t = LocalTranscriber(cache_dir=str(tmp_path))._fetch_youtube_captions("abcdefghijk", media_duration=120.4)
    assert t.provider == "youtube-captions-merged"
    assert [w.word for s in t.segments for w in s.words] == ["Hello", "there."]


def test_captions_are_skipped_when_the_local_media_is_a_different_length(fake_youtube, tmp_path):
    assert LocalTranscriber(cache_dir=str(tmp_path))._fetch_youtube_captions("abcdefghijk", media_duration=30.0) is None


def test_captions_are_skipped_for_ids_that_are_not_youtube_ids(fake_youtube, tmp_path):
    assert LocalTranscriber(cache_dir=str(tmp_path))._fetch_youtube_captions("my_clip_slice", media_duration=120.0) is None
    assert fake_youtube == []


def test_captions_can_be_switched_off(fake_youtube, tmp_path, monkeypatch):
    monkeypatch.setenv("YTC_YOUTUBE_CAPTIONS", "0")
    assert LocalTranscriber(cache_dir=str(tmp_path))._fetch_youtube_captions("abcdefghijk", media_duration=120.0) is None
    assert fake_youtube == []


def test_sentences_the_speech_track_missed_follow_their_caption_lines():
    # Speech recognition heard nothing of the first two lines; their words were
    # squeezed into the instant before "God" or took the time of a later word.
    auto = parse_auto_words(_auto([("this", 7.44), ("is", 7.68), ("god", 7.84), ("telling", 8.24),
                                   ("me", 8.56), ("i'm", 8.72), ("not", 8.88), ("moving", 9.12)]))
    lines = parse_human_lines(_human([
        (4.6, 5.4, "Oh, you passed."),
        (5.4, 7.4, "I ain't moving, I am not moving."),
        (7.4, 9.8, "Y'all, there's a God telling me I'm not moving."),
    ]))
    words = _words(merge_tracks(lines, auto))
    starts = dict((w, s) for w, s, _ in words[:3])
    assert 4.5 <= starts["Oh,"] < starts["you"] < starts["passed."] <= 5.6
    gaps = [b[1] - a[1] for a, b in zip(words, words[1:])]
    assert min(gaps) >= 0.08
    assert dict((w, s) for w, s, _ in words)["telling"] == 8.24  # heard words keep their time


def test_heard_words_keep_their_time_when_the_caption_line_runs_early():
    # The uploaded captions showed the countdown ~3s before it was said.
    auto = parse_auto_words(_auto([("three", 397.88), ("two", 400.94), ("one", 402.47), ("time", 403.24)]))
    lines = parse_human_lines(_human([(395.8, 397.6, "Three, two, one."), (397.6, 399.4, "Time")]))
    starts = [s for _, s, _ in _words(merge_tracks(lines, auto))]
    assert starts == [397.88, 400.94, 402.47, 403.24]


def test_a_stretch_the_speech_track_missed_keeps_the_pauses_between_caption_lines():
    # Speech recognition heard nothing from 392s to 404s; the uploaded lines are
    # the only timing, including the pause after "one." (Whisper: "Time" at ~400.7s).
    auto = parse_auto_words(_auto([("are", 391.28), ("you", 391.44), ("serious", 391.76),
                                   ("and", 404.0), ("just", 404.32)]))
    lines = parse_human_lines(_human([
        (391.7, 393.2, "Are you serious?"), (395.8, 397.3, "Three, two, one."),
        (401.3, 402.3, "Time is up."), (402.3, 403.4, "You did it?"),
        (403.4, 404.2, "You did the umbrella?"), (404.2, 405.3, "And just"),
    ]))
    starts = dict((w, s) for w, s, _ in _words(merge_tracks(lines, auto)))
    assert 395.7 <= starts["Three,"] <= 396.0
    assert starts["Time"] >= 401.2
    assert starts["umbrella?"] < starts["And"] == 404.0
