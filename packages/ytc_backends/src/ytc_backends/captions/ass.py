"""ASS Subtitle Generator with Karaoke Word Highlights."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List

logger = logging.getLogger("ytc.captions.ass")


def format_ass_time(seconds: float) -> str:
    """Format seconds into ASS timestamp format: H:MM:SS.cs."""
    seconds = max(0.0, seconds)
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        cs = 99
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """Transcript text is data: it must not be able to open override blocks or start a new line."""
    cleaned = text.replace("\\", "\u29f5").replace("{", "(").replace("}", ")")
    return " ".join(cleaned.split())


def build_ass_karaoke_script(
    segments: List[Dict[str, Any]],
    video_width: int = 1080,
    video_height: int = 1920,
    font_name: str = "Arial",
    font_size: int = 48,
    primary_color: str = "&H00FFFFFF",  # BGR + Alpha: White
    highlight_color: str = "&H0000FFFF",  # Yellow
    outline_color: str = "&H00000000",  # Black
    max_words_per_line: int = 5,
) -> str:
    """Generate complete ASS subtitle script with karaoke timing."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}", font_name):
        raise ValueError("invalid font name")
    scaled_font_size = int(round(font_size * (video_width / 1080.0)))
    margin_lr = max(40, int(video_width * 0.06))
    margin_v = int(video_height * 0.25)  # Bottom margin for vertical short

    header = f"""[Script Info]
Title: YTC Clipping Karaoke Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {video_width}
PlayResY: {video_height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: KaraokeDefault,{font_name},{scaled_font_size},{primary_color},{highlight_color},{outline_color},&H80000000,1,0,0,0,100,100,0,0,1,4,2,2,{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for seg in segments:
        words = seg.get("words", [])
        if not words:
            # Fallback if no word timestamps: segment level
            start_t = format_ass_time(seg.get("start", 0.0))
            end_t = format_ass_time(seg.get("end", 1.0))
            text = escape_ass_text(str(seg.get("text", "")))
            events.append(f"Dialogue: 0,{start_t},{end_t},KaraokeDefault,,0,0,0,,{text}")
            continue

        # Group words into chunks of up to max_words_per_line
        for i in range(0, len(words), max_words_per_line):
            chunk = words[i : i + max_words_per_line]
            if not chunk:
                continue

            chunk_start = chunk[0]["start"]
            chunk_end = chunk[-1]["end"]
            start_t = format_ass_time(chunk_start)
            end_t = format_ass_time(chunk_end)

            karaoke_text_parts = []
            for w in chunk:
                w_text = escape_ass_text(str(w.get("word", "")))
                w_duration_cs = max(1, int(round((w.get("end", 0.0) - w.get("start", 0.0)) * 100)))
                karaoke_text_parts.append(f"{{\\k{w_duration_cs}}}{w_text}")

            line_text = " ".join(karaoke_text_parts)
            events.append(f"Dialogue: 0,{start_t},{end_t},KaraokeDefault,,0,0,0,,{line_text}")

    return header + "\n".join(events) + "\n"
