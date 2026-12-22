"""Isolated Faster-Whisper ASR Worker Process.

Executed in a separate child process to guarantee 100% VRAM release
when transcription completes (Architecture V3.1 Invariant #8).
"""

import argparse
import json
import logging
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ytc.whisper.worker")


def main() -> int:
    parser = argparse.ArgumentParser(description="Subprocess ASR Worker")
    parser.add_argument("--audio", required=True, help="Input audio or video file path")
    parser.add_argument("--output", required=True, help="Output JSON path")
    parser.add_argument("--device", default="auto", choices=["cuda", "cpu", "auto"])
    parser.add_argument("--model-size", default="base", help="Model size or local directory")
    parser.add_argument("--compute-type", default="default", help="float16, int8, or default")
    args = parser.parse_args()

    audio_path = Path(args.audio)
    if not audio_path.is_file():
        logger.error("Audio input does not exist: %s", audio_path)
        return 1

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        logger.error("faster_whisper not installed in worker environment: %s", exc)
        return 2

    device = args.device
    compute_type = args.compute_type
    if device == "auto":
        try:
            import ctranslate2
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            device = "cpu"

    if compute_type == "default":
        compute_type = "float16" if device == "cuda" else "int8"

    logger.info("Loading Faster-Whisper model '%s' on %s (%s)...", args.model_size, device, compute_type)
    model = WhisperModel(args.model_size, device=device, compute_type=compute_type)

    logger.info("Transcribing '%s'...", audio_path.name)
    segments_iter, info = model.transcribe(
        str(audio_path),
        beam_size=5,
        word_timestamps=True,
        vad_filter=True,
    )

    segments_data = []
    for seg in segments_iter:
        words_data = []
        if seg.words:
            for w in seg.words:
                words_data.append({
                    "word": w.word,
                    "start": round(w.start, 3),
                    "end": round(w.end, 3),
                    "probability": round(w.probability, 3),
                })
        segments_data.append({
            "id": seg.id,
            "seek": seg.seek,
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text.strip(),
            "words": words_data,
        })

    result = {
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "duration": round(info.duration, 3),
        "segments": segments_data,
    }

    out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    logger.info("Transcription complete. Wrote %d segments to %s", len(segments_data), out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
