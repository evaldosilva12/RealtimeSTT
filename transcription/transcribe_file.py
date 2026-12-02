"""Transcricao offline de um arquivo de audio longo com faster-whisper.

Gera <saida>.json (segmentos + palavras com timestamps, usado depois na
diarizacao), <saida>.txt e <saida>.srt.

Uso (com o venv do example_interviewcopilot_overlay_improved):
    python transcribe_file.py ..\\audio\\Bizi-Interview.mp3
    python transcribe_file.py audio.mp3 --model medium.en --language en
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

# ctranslate2 e torch (Windows) trazem cada um um libiomp5md.dll; sem isto o processo aborta.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def fmt_ts(seconds: float, srt: bool = False) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    sep = "," if srt else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("audio", type=Path)
    p.add_argument("--out-dir", type=Path, default=Path(__file__).parent / "output")
    p.add_argument("--model", default="large-v3")
    p.add_argument("--language", default="en")
    p.add_argument("--device", default="cuda")
    p.add_argument("--compute-type", default="int8_float16",
                   help="int8_float16 cabe em 6 GB; use int8 para CPU")
    p.add_argument("--beam-size", type=int, default=5)
    args = p.parse_args()

    if not args.audio.is_file():
        raise SystemExit(f"Audio nao encontrado: {args.audio}")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    base = args.out_dir / args.audio.stem

    from faster_whisper import WhisperModel

    print(f"Carregando {args.model} ({args.device}, {args.compute_type})...", flush=True)
    t0 = time.time()
    model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type)
    print(f"Modelo carregado em {time.time() - t0:.1f}s", flush=True)

    segments_iter, info = model.transcribe(
        str(args.audio),
        language=args.language,
        beam_size=args.beam_size,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=False,  # evita loops de repeticao em audio longo
    )
    total = info.duration
    print(f"Audio: {total / 60:.1f} min | idioma={info.language} ({info.language_probability:.2f})", flush=True)

    segments = []
    t1 = time.time()
    for seg in segments_iter:
        segments.append({
            "id": seg.id,
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text.strip(),
            "words": [
                {"start": round(w.start, 3), "end": round(w.end, 3),
                 "word": w.word, "probability": round(w.probability, 3)}
                for w in (seg.words or [])
            ],
        })
        pct = min(100.0, seg.end / total * 100)
        print(f"\r{pct:5.1f}%  {fmt_ts(seg.end)} / {fmt_ts(total)}  ({time.time() - t1:.0f}s)", end="", flush=True)
    print()

    base.with_suffix(".json").write_text(
        json.dumps({"audio": str(args.audio), "duration": total, "language": info.language,
                    "model": args.model, "segments": segments}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    base.with_suffix(".txt").write_text(
        "\n".join(f"[{fmt_ts(s['start'])}] {s['text']}" for s in segments), encoding="utf-8")
    base.with_suffix(".srt").write_text(
        "\n".join(f"{i}\n{fmt_ts(s['start'], True)} --> {fmt_ts(s['end'], True)}\n{s['text']}\n"
                  for i, s in enumerate(segments, 1)), encoding="utf-8")

    print(f"{len(segments)} segmentos em {time.time() - t1:.0f}s. Saida: {base}.[json|txt|srt]")


if __name__ == "__main__":
    main()
