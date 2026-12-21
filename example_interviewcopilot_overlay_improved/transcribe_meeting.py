"""Full transcript of a recorded meeting, with both sides in the order they spoke.

    venv\\Scripts\\python.exe transcribe_meeting.py            the last recording
    venv\\Scripts\\python.exe transcribe_meeting.py <folder>   another one

Writes transcript.md in the recording folder. Run it after the meeting: it uses the GPU.
"""

from __future__ import annotations

import argparse
import os
import re
import wave
from datetime import datetime
from difflib import SequenceMatcher
from math import gcd
from pathlib import Path

import numpy as np
from scipy.signal import correlate, resample_poly

from config import settings


ECHO_WINDOW_SECONDS = 3.0
ECHO_SIMILARITY = 0.75
JOIN_SECONDS = 2.0
SAMPLE_RATE = 16000
REGION_GAP_SECONDS = 0.8
REGION_MAX_SECONDS = 25.0
COPY_CORRELATION = 0.8


def load_model():
    # torch and ctranslate2 each bring their own OpenMP. The live recognizer (audio_recorder.py) sets the same flag.
    os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"
    from faster_whisper import WhisperModel

    try:
        return WhisperModel(settings.stt_model, device="cuda", compute_type="int8_float16")
    except Exception as exc:
        print(f"GPU not available ({exc}). Using the CPU, which is much slower.")
        return WhisperModel(settings.stt_model, device="cpu", compute_type="int8")


def load_audio(path: Path) -> np.ndarray:
    with wave.open(str(path)) as file:
        rate = file.getframerate()
        samples = np.frombuffer(file.readframes(file.getnframes()), dtype=np.int16)
    common = gcd(rate, SAMPLE_RATE)
    return resample_poly(samples.astype(np.float32) / 32768, SAMPLE_RATE // common, rate // common).astype(np.float32)


def speech_regions(audio: np.ndarray) -> list[tuple[int, int]]:
    """Stretches of speech, in samples. Each one is transcribed alone: with the whole file at once,
    Whisper skipped passages and joined sentences that were half a minute apart."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(min_silence_duration_ms=400, speech_pad_ms=250, max_speech_duration_s=REGION_MAX_SECONDS)
    regions: list[list[int]] = []
    for item in get_speech_timestamps(audio, options):
        start, end = item["start"], item["end"]
        last = regions[-1] if regions else None
        if last and start - last[1] < REGION_GAP_SECONDS * SAMPLE_RATE and end - last[0] < REGION_MAX_SECONDS * SAMPLE_RATE:
            last[1] = end
        else:
            regions.append([start, end])
    return [(start, end) for start, end in regions]


def is_copy(piece: np.ndarray, start: float, theirs: list[tuple[float, np.ndarray]]) -> bool:
    """True when my track holds the same signal as theirs: both inputs were on the same mix."""
    for offset, audio in theirs:
        first = int((start - offset - 0.5) * SAMPLE_RATE)
        other = audio[max(0, first) : max(0, first + len(piece) + SAMPLE_RATE)]
        if len(other) < len(piece) // 2 or not other.any():
            continue
        match = np.abs(correlate(piece, other, method="fft")).max()
        if match / (np.linalg.norm(piece) * np.linalg.norm(other) + 1e-9) >= COPY_CORRELATION:
            return True
    return False


def transcribe(model, path: Path, theirs: list[tuple[float, np.ndarray]]) -> list[dict]:
    """`theirs` is empty for the tracks of the other people."""
    name, start_ms = path.stem.rsplit("_", 1)
    offset = int(start_ms) / 1000
    audio = load_audio(path)
    print(f"{path.name}: {len(audio) / SAMPLE_RATE / 60:.1f} min", flush=True)
    lines, copied = [], 0.0
    for first, last in speech_regions(audio):
        piece = audio[first:last]
        start = offset + first / SAMPLE_RATE
        if is_copy(piece, start, theirs):
            copied += len(piece) / SAMPLE_RATE
            continue
        segments, _ = model.transcribe(
            piece, language=settings.language, beam_size=5, vad_filter=False, condition_on_previous_text=False,
        )
        for item in segments:
            if item.text.strip() and item.no_speech_prob < 0.8:
                lines.append({"who": name, "start": start + item.start, "end": start + item.end, "text": item.text.strip()})
    if copied:
        print(f"  {copied:.0f} s of my track are a copy of the others' audio: left out. Check the microphone chosen in the app.")
    return lines


def without_echo(mine: list[dict], theirs: list[dict]) -> list[dict]:
    """Without headphones the microphone also hears the other people. Drop those lines."""
    letters = lambda text: re.sub(r"[^a-z0-9 ]", "", text.lower())  # noqa: E731
    kept = []
    for line in mine:
        nearby = " ".join(
            letters(other["text"]) for other in theirs
            if other["start"] < line["end"] + ECHO_WINDOW_SECONDS and other["end"] > line["start"] - ECHO_WINDOW_SECONDS
        )
        text = letters(line["text"])
        # Short lines ("yeah", "okay") are often said by both sides: keep them.
        if len(text.split()) >= 4 and nearby:
            matched = sum(block.size for block in SequenceMatcher(None, text.split(), nearby.split(), autojunk=False).get_matching_blocks())
            if matched / len(text.split()) >= ECHO_SIMILARITY:
                continue
        kept.append(line)
    return kept


def write_transcript(folder: Path, lines: list[dict], names: dict[str, str]) -> Path:
    blocks: list[dict] = []
    for line in sorted(lines, key=lambda item: item["start"]):
        last = blocks[-1] if blocks else None
        if last and last["who"] == line["who"] and line["start"] - last["end"] < JOIN_SECONDS:
            last["text"] += " " + line["text"]
            last["end"] = line["end"]
        else:
            blocks.append(dict(line))
    output = folder / "transcript.md"
    with output.open("w", encoding="utf-8") as file:
        file.write(f"# Meeting {folder.name}\n\n")
        for block in blocks:
            clock = datetime.fromtimestamp(block["start"]).strftime("%H:%M:%S")
            file.write(f"**[{clock}] {names[block['who']]}:** {block['text']}\n\n")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", type=Path)
    parser.add_argument("--me", default="Evaldo")
    parser.add_argument("--them", default="Kim/Kirk")
    args = parser.parse_args()
    folder = args.folder
    if folder is None:
        recorded = sorted(path.parent for path in settings.recordings_dir.glob("*/*.wav"))
        if not recorded:
            raise SystemExit(f"No recordings in {settings.recordings_dir}")
        folder = recorded[-1]
    model = load_model()
    their_files = sorted(folder.glob("them_*.wav"))
    their_audio = [(int(path.stem.rsplit("_", 1)[1]) / 1000, load_audio(path)) for path in their_files]
    theirs = [line for path in their_files for line in transcribe(model, path, [])]
    mine = [line for path in sorted(folder.glob("me_*.wav")) for line in transcribe(model, path, their_audio)]
    mine = without_echo(mine, theirs)
    print(f"Lines: {len(mine)} mine, {len(theirs)} from the others")
    print(write_transcript(folder, mine + theirs, {"me": args.me, "them": args.them}))


if __name__ == "__main__":
    main()
