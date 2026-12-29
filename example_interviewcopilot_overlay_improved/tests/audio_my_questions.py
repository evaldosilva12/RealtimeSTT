"""Play a spoken "any questions for us?" part of an interview through the real pipeline.

Each line of the scenario is spoken by a synthetic voice (WAV), fed to the speech recognizer at
real speed, and then my side is played as written in "then": "answer" is the Answer button; the
others are the buttons of the "my questions" list, on the question that contains the words:
"skip:", "restore:", "done:", "up:", "down:", "pick:". Real model calls.

It runs on a temporary copy of the database, with the interview that is active now, so the
questions come from that interview's answer bank. Nothing is written to the real database.

    powershell -File tests\\make_question_audio.ps1 -Cases tests\\my_questions_scenario.json -Out tmp\\myq_audio
    python tests/audio_my_questions.py tests/my_questions_scenario.json tmp/myq_audio [--typed]

--typed skips speech recognition and sends the written text as the transcript.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))

CHUNK_SECONDS = 0.1
QUIET_AFTER_SECONDS = 2.5
COMMANDS = {"skip": "myq.skip", "restore": "myq.restore", "done": "myq.done", "pick": "myq.pick", "up": "myq.move", "down": "myq.move"}


def packet(samples: bytes, rate: int) -> bytes:
    meta = json.dumps({"source": "others_audio", "sampleRate": rate}).encode("utf-8")
    return len(meta).to_bytes(4, "little") + meta + samples


def show_plan(state: dict | None) -> None:
    if not state:
        print("    plan: (none)")
        return
    marks = {"open": " ", "answered": "x", "skipped": "-"}
    print(f"    plan ({'on' if state['active'] else 'closed'}):")
    for item in state["items"]:
        arrow = ">" if item["id"] == state["current"] else " "
        print(f"     {arrow}[{marks[item['status']]}] {item['text'][:90]}")


async def run(args: argparse.Namespace) -> None:
    import server
    from actions import ActionService

    steps = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    files = sorted(Path(args.audio).glob("*.wav"))
    if not args.typed and len(files) != len(steps):
        raise SystemExit(f"{len(steps)} lines but {len(files)} audio files in {args.audio}")

    events: list[dict] = []

    class Client:
        async def send(self, payload: str) -> None:
            events.append(json.loads(payload))

    server.clients.add(Client())
    service = server.action_service = ActionService(server.storage, server.llm_service, server.emit)
    await asyncio.to_thread(service.bank_index)

    stt = None
    if not args.typed:
        from stt_service import STTService

        stt = STTService(server.session_id, server.storage, server.emit_transcript)
        stt.start(asyncio.get_running_loop())
        print("loading speech recognition...", flush=True)
        started = time.perf_counter()
        while not stt.ready.is_set():
            await asyncio.sleep(0.5)
            if time.perf_counter() - started > 300:
                raise SystemExit("speech recognition did not start in 5 minutes")

    async def feed(samples: bytes, rate: int) -> None:
        step = int(rate * CHUNK_SECONDS) * 2
        clock = time.perf_counter()
        for start in range(0, len(samples), step):
            stt.feed_audio_message(packet(samples[start : start + step], rate))
            clock += CHUNK_SECONDS
            await asyncio.sleep(max(0.0, clock - time.perf_counter()))

    async def hear(number: int, text: str) -> str:
        mark = len(events)
        if stt is None:
            utterance = str(uuid.uuid4())
            server.storage.save_utterance(utterance, server.session_id, "other", "final", text)
            await server.emit_transcript({"type": "transcript.final", "utterance_id": utterance, "source": "other",
                                          "status": "final", "text": text, "created_at": time.time()})
            return text
        with wave.open(str(files[number])) as audio:
            rate, samples = audio.getframerate(), audio.readframes(audio.getnframes())
        await feed(samples, rate)
        await feed(b"\x00" * int(rate * QUIET_AFTER_SECONDS) * 2, rate)
        for _ in range(100):
            if any(event["type"] == "transcript.final" for event in events[mark:]):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)
        return " ".join(event["text"].strip() for event in events[mark:] if event["type"] == "transcript.final")

    def plan_state() -> dict | None:
        return next((event for event in reversed(events) if event["type"] == "myq.state"), None)

    async def act(command: str, heard: str) -> None:
        mark = len(events)
        started = time.perf_counter()
        if command == "answer":
            action_id = str(uuid.uuid4())
            await server.handle_json({"type": "action.request", "action_id": action_id, "action_type": "answer_last_n", "text": heard})
            task = service.running.get(action_id)
            if task:
                await task
        else:
            name, words = command.split(":", 1)
            item = next((item for item in (plan_state() or {"items": []})["items"] if words.lower() in item["text"].lower()), None)
            if not item:
                print(f"  [{command}] no question with these words")
                return
            message = {"type": COMMANDS[name], "id": item["id"], "action_id": str(uuid.uuid4())}
            if name in ("up", "down"):
                message["steps"] = -1 if name == "up" else 1
            await server.handle_json(message)
        done = [event for event in events[mark:] if event["type"] == "action.completed"]
        print(f"  [{command}] {time.perf_counter() - started:.1f} s")
        if done:
            ids = " ".join(done[-1].get("bank_ids") or [])
            print(f"    ON SCREEN{f' ({ids})' if ids else ''}:")
            for line in done[-1]["response"].splitlines():
                if line.strip():
                    print(f"      {line}")
        show_plan(plan_state())

    if stt is not None:
        await feed(b"\x00" * 32000, 16000)
    for number, step in enumerate(steps):
        heard = await hear(number, step["text"])
        print(f"\nINTERVIEWER: {heard}", flush=True)
        for command in step.get("then", []):
            await act(command, heard)
    if stt is not None:
        # The recognizer's own shutdown can hang on its worker process: the run is over, leave.
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenario")
    parser.add_argument("audio", nargs="?", default="")
    parser.add_argument("--typed", action="store_true")
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "interview.sqlite3"
        source = Path(os.environ.get("INTERVIEW_COPILOT_DB") or APP / "interview_runtime.sqlite3")
        if source.exists():
            shutil.copy(source, copy)
        os.environ["INTERVIEW_COPILOT_DB"] = str(copy)
        os.environ["INTERVIEW_COPILOT_RECORDINGS"] = str(Path(folder) / "recordings")
        asyncio.run(run(arguments))
