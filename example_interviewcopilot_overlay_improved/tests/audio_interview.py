"""Play spoken test questions through the app's real pipeline and measure the answer bank.

Each WAV is fed to the speech recognizer at real speed, in the same packets the browser sends.
The transcripts it produces (live and final) go through the server's own code, so the options
the overlay would show are the ones measured here. Then the final transcript is sent to the
Answer path, as the Answer button would do (real model calls).

It runs on a temporary database with one empty interview. The real sessions are not touched.

    powershell -File tests\\make_question_audio.ps1 -Cases tests\\bank_cases_new.json -Out tmp\\bank_audio
    python tests/audio_interview.py bank.json tests/bank_cases_new.json tmp/bank_audio
           [--variants tmp/bank_variants.json] [--no-llm] [--limit 10]

The speech is a synthetic voice: clear, one speaker, no noise. A real call is harder.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))

CHUNK_SECONDS = 0.1
QUIET_AFTER_SECONDS = 2.5  # silence fed after each question, so the recognizer closes it


def covered(case: dict, ids: list[str]) -> bool:
    expected = case["expected"]
    return all(item in ids for item in expected) if case.get("all") else any(item in ids for item in expected)


def packet(samples: bytes, rate: int) -> bytes:
    meta = json.dumps({"source": "others_audio", "sampleRate": rate}).encode("utf-8")
    return len(meta).to_bytes(4, "little") + meta + samples


async def run(args: argparse.Namespace) -> None:
    import server
    from actions import ActionService
    from answer_bank import validate_entries
    from stt_service import STTService

    entries = validate_entries(json.loads(Path(args.bank).read_text(encoding="utf-8")))
    if args.variants:
        variants = json.loads(Path(args.variants).read_text(encoding="utf-8"))
        for entry in entries:
            entry["auto_variants"] = variants.get(entry["id"], [])
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    files = sorted(Path(args.audio).glob("*.wav"))
    if len(files) != len(cases):
        raise SystemExit(f"{len(cases)} cases but {len(files)} audio files in {args.audio}")
    if args.limit:
        cases, files = cases[: args.limit], files[: args.limit]

    profile = server.storage.save_interview_profile({"name": "Audio interview test"})
    server.storage.set_active_interview_profile(profile["id"])
    server.storage.replace_answer_bank(profile["id"], entries)
    by_id = {entry["id"]: entry for entry in entries}

    events: list[dict] = []

    class Client:
        async def send(self, payload: str) -> None:
            events.append({**json.loads(payload), "at": time.perf_counter()})

    server.clients.add(Client())
    server.action_service = ActionService(server.storage, server.llm_service, server.emit)
    await asyncio.to_thread(server.action_service.bank_index)
    stt = STTService(server.session_id, server.storage, server.emit_transcript)
    stt.start(asyncio.get_running_loop())
    print("loading speech recognition...", flush=True)
    started = time.perf_counter()
    while not stt.ready.is_set():
        await asyncio.sleep(0.5)
        if time.perf_counter() - started > 300:
            raise SystemExit("speech recognition did not start in 5 minutes")
    print(f"ready in {time.perf_counter() - started:.0f} s", flush=True)

    async def feed(samples: bytes, rate: int) -> None:
        step = int(rate * CHUNK_SECONDS) * 2
        clock = time.perf_counter()
        for start in range(0, len(samples), step):
            stt.feed_audio_message(packet(samples[start : start + step], rate))
            clock += CHUNK_SECONDS
            await asyncio.sleep(max(0.0, clock - time.perf_counter()))

    # A second of room noise level silence first, so the first question starts clean.
    await feed(b"\x00" * 32000, 16000)

    rows = []
    for number, (case, path) in enumerate(zip(cases, files)):
        with wave.open(str(path)) as audio:
            rate, samples = audio.getframerate(), audio.readframes(audio.getnframes())
        mark = len(events)
        # In a real interview my own answer comes between two questions: they are never joined.
        server.bank_suggester.last_final = None
        speech_start = time.perf_counter()
        await feed(samples, rate)
        speech_end = time.perf_counter()
        await feed(b"\x00" * int(rate * QUIET_AFTER_SECONDS) * 2, rate)
        for _ in range(100):  # the final transcript and its options
            mine = events[mark:]
            if any(event["type"] == "transcript.final" for event in mine) and not server.bank_suggester.running:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        mine = events[mark:]
        finals = [event for event in mine if event["type"] == "transcript.final"]
        heard = " ".join(event["text"].strip() for event in finals)
        suggestions = [event for event in mine if event["type"] == "bank.suggestions"]
        # What the overlay shows at the end: per utterance the last event, options of all of them.
        last_by_utterance: dict[str, dict] = {}
        for event in suggestions:
            last_by_utterance[event["utterance_id"]] = event
        final_options = list(dict.fromkeys(option["id"] for event in last_by_utterance.values() for option in event["options"]))[-4:]
        expected_seen_at = next(
            (event["at"] for event in suggestions if any(option["id"] in case["expected"] for option in event["options"])), None
        )
        row = {
            "case": case, "heard": heard, "options": final_options,
            "first_option_after_speech_end": (expected_seen_at - speech_end) if expected_seen_at else None,
            "final_after_speech_end": (finals[-1]["at"] - speech_end) if finals else None,
            "speech_seconds": speech_end - speech_start,
            "llm_ids": None, "llm_seconds": None, "llm_verbatim": None,
        }
        if not args.no_llm and heard:
            session_id, action_id = str(uuid.uuid4()), str(uuid.uuid4())  # own interview: nothing "already said"
            server.storage.create_session(session_id)
            asked = time.perf_counter()
            await server.action_service.request(session_id, {"action_type": "answer_last_n", "action_id": action_id, "text": heard, "count": len(finals)})
            while action_id in server.action_service.running:
                await asyncio.sleep(0.02)
            done = next((event for event in events if event.get("action_id") == action_id and event["type"] == "action.completed"), None)
            if done:
                row["llm_ids"] = done.get("bank_ids") or []
                row["llm_seconds"] = done["at"] - asked
                row["llm_verbatim"] = all(by_id[item]["answer"] in done["response"] for item in row["llm_ids"])
        rows.append(row)
        status = "ok  " if (covered(case, final_options) if case["expected"] else not final_options) else "MISS"
        print(f"{number:02d} {status} heard: {heard!r}\n        options {final_options}  llm {row['llm_ids']}  want {case['expected']}", flush=True)

    positives = [row for row in rows if row["case"]["expected"]]
    negatives = [row for row in rows if not row["case"]["expected"]]
    exact = sum(
        "".join(filter(str.isalnum, row["heard"].lower())) == "".join(filter(str.isalnum, row["case"]["text"].lower()))
        for row in rows
    )
    option_times = [row["first_option_after_speech_end"] for row in positives if row["first_option_after_speech_end"] is not None]
    final_times = [row["final_after_speech_end"] for row in rows if row["final_after_speech_end"] is not None]
    print()
    print(f"transcripts identical to the spoken text (ignoring punctuation): {exact}/{len(rows)}; nothing heard: {sum(not row['heard'] for row in rows)}")
    print(
        f"overlay options: expected among the 4 shown {sum(covered(row['case'], row['options']) for row in positives)}/{len(positives)}, "
        f"first option is expected {sum(bool(row['options']) and row['options'][0] in row['case']['expected'] for row in positives)}/{len(positives)}, "
        f"nothing offered when nothing was asked {sum(not row['options'] for row in negatives)}/{len(negatives)}"
    )
    if option_times:
        early = sum(value < 0 for value in option_times)
        print(
            f"expected option first shown: median {statistics.median(option_times):+.1f} s relative to the end of the speech "
            f"(negative = while still speaking), {early}/{len(option_times)} before the speech ended, latest {max(option_times):+.1f} s"
        )
    if final_times:
        print(f"final transcript: median {statistics.median(final_times):.1f} s after the end of the speech, max {max(final_times):.1f} s")
    if not args.no_llm:
        asked = [row for row in rows if row["llm_ids"] is not None]
        llm_pos = [row for row in asked if row["case"]["expected"]]
        llm_neg = [row for row in asked if not row["case"]["expected"]]
        times = [row["llm_seconds"] for row in asked]
        print(
            f"Answer with the model: expected entries used {sum(covered(row['case'], row['llm_ids']) for row in llm_pos)}/{len(positives)} "
            f"(word for word in {sum(bool(row['llm_verbatim']) and covered(row['case'], row['llm_ids']) for row in llm_pos)}), "
            f"no entry when nothing was asked {sum(not row['llm_ids'] for row in llm_neg)}/{len(negatives)}, "
            f"whole answer median {statistics.median(times):.1f} s, max {max(times):.1f} s"
        )
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print(f"details: {args.out}")
    stt.shutdown()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bank")
    parser.add_argument("cases")
    parser.add_argument("audio", help="folder with one WAV per case, in order (000.wav, 001.wav, ...)")
    parser.add_argument("--variants", default="")
    parser.add_argument("--no-llm", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", default=str(APP / "tmp" / "audio_interview_result.json"))
    args = parser.parse_args()
    folder = tempfile.TemporaryDirectory()
    os.environ["INTERVIEW_COPILOT_DB"] = str(Path(folder.name) / "audio.sqlite3")
    asyncio.run(run(args))
    os._exit(0)  # the recognizer keeps worker processes alive
