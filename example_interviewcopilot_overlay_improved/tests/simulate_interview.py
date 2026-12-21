"""Run the app's server without speech recognition and type what the interviewer says.

For trying the answer bank in the overlay without a meeting. It works on a temporary database
with one empty interview, so the real interviews and sessions are not touched. Answer and Quick
still call the real model.

    python tests/simulate_interview.py bank.json [--variants tmp/bank_variants.json]

Then open overlay.html (the Electron app must be closed: both use port 8015) and, in another
terminal, send speech:

    python tests/simulate_interview.py --say "Tell me about yourself. And why did you leave 908?"

The text arrives word by word, like live recognition, and then as a final transcript.

To watch a recorded interview again in the overlay, with the interview profile and the answer bank
that are active now (on a temporary copy of the database):

    python tests/simulate_interview.py --session 2dbda39b [--speed 3] [--from 280]

It waits for the overlay to connect, then plays what the interviewer said in that session at the
pace of speech (--speed 3 is three times faster; silences are cut to 3 seconds). --from skips the
first seconds of the session. Without an id, the latest session that has answers is played.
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
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))


async def say(text: str, port: int) -> None:
    import websockets

    async with websockets.connect(f"ws://localhost:{port}") as socket:
        await socket.send(json.dumps({"type": "sim.say", "text": text}))
        await asyncio.sleep(0.2)


SPEECH_WORDS_PER_SECOND = 2.5
MAX_SILENCE_SECONDS = 3.0


async def serve(bank_path: str, variants_path: str, replay: dict | None = None) -> None:
    import websockets

    import server
    from actions import ActionService
    from answer_bank import validate_entries
    from config import settings
    from stt_service import is_phantom_speech

    entries = []
    if bank_path:
        entries = validate_entries(json.loads(Path(bank_path).read_text(encoding="utf-8")))
        if variants_path:
            variants = json.loads(Path(variants_path).read_text(encoding="utf-8"))
            for entry in entries:
                entry["auto_variants"] = variants.get(entry["id"], [])
        profile = server.storage.save_interview_profile({"name": "Simulated interview"})
        server.storage.set_active_interview_profile(profile["id"])
        server.storage.replace_answer_bank(profile["id"], entries)
    server.action_service = ActionService(server.storage, server.llm_service, server.emit)
    await asyncio.to_thread(server.action_service.bank_index)

    async def speak(text: str, words_per_second: float = 8.0) -> None:
        utterance_id = str(uuid.uuid4())
        words = text.split()
        for count in range(2, len(words) + 1, 2):
            await server.emit_transcript({
                "type": "transcript.partial", "utterance_id": utterance_id, "source": "other", "status": "partial",
                "text": " ".join(words[:count]), "created_at": time.time(),
            })
            await asyncio.sleep(2 / words_per_second)
        if is_phantom_speech(text):
            text = ""  # as the real recognizer path does
        else:
            server.storage.save_utterance(utterance_id, server.session_id, "other", "final", text)
        await server.emit_transcript({
            "type": "transcript.final", "utterance_id": utterance_id, "source": "other", "status": "final",
            "text": text, "created_at": time.time(),
        })

    handle_json = server.handle_json

    async def handle(message: dict) -> None:
        if message.get("type") == "sim.say":
            server.run_in_background(speak(str(message.get("text") or "")))
            return
        await handle_json(message)

    async def play_session() -> None:
        rows = [
            dict(row) for row in server.storage.connection.execute(
                "SELECT text, created_at FROM utterances WHERE session_id = ? AND status = 'final' AND source = 'other' "
                "ORDER BY created_at", (replay["session"],)
            )
        ]
        if not rows:
            print("That session has no interviewer speech.", flush=True)
            return
        started, speed = rows[0]["created_at"], replay["speed"]
        rows = [row for row in rows if row["created_at"] - started >= replay["start"]]
        print(f"{len(rows)} speeches to play. Waiting for the overlay to connect...", flush=True)
        while not server.clients:
            await asyncio.sleep(0.2)
        await asyncio.sleep(1.0)
        previous_end = None
        for row in rows:
            duration = len(row["text"].split()) / SPEECH_WORDS_PER_SECOND
            if previous_end is not None:
                silence = row["created_at"] - duration - previous_end
                await asyncio.sleep(max(0.3, min(silence, MAX_SILENCE_SECONDS)) / speed)
            previous_end = row["created_at"]
            print(f"[{row['created_at'] - started:5.0f}s] {row['text'][:110]}", flush=True)
            await speak(row["text"], SPEECH_WORDS_PER_SECOND * speed)
        print("End of the recorded session.", flush=True)

    server.handle_json = handle
    loaded = f"{len(entries)} answers loaded" if bank_path else f"Replaying session {replay['session'][:8]}"
    print(f"{loaded}. Listening on ws://localhost:{settings.ws_port}", flush=True)
    async with websockets.serve(server.websocket_handler, settings.host, settings.ws_port, max_size=8 * 2**20):
        if replay:
            server.run_in_background(play_session())
        await asyncio.Future()


def session_to_replay(database: Path, prefix: str) -> str:
    """Full id of the session to play: the one that starts with `prefix`, else the latest with answers."""
    import sqlite3

    connection = sqlite3.connect(database)
    try:
        if prefix:
            row = connection.execute("SELECT id FROM sessions WHERE id LIKE ?", (prefix + "%",)).fetchone()
        else:
            row = connection.execute(
                "SELECT session_id FROM actions WHERE status = 'completed' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
    finally:
        connection.close()
    if not row:
        raise SystemExit("No such session.")
    return row[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bank", nargs="?")
    parser.add_argument("--variants", default="")
    parser.add_argument("--say", default="")
    parser.add_argument("--session", nargs="?", const="", default=None,
                        help="play a recorded session (start of its id; default: the latest with answers)")
    parser.add_argument("--speed", type=float, default=1.0, help="with --session: 2 plays twice as fast")
    parser.add_argument("--from", dest="start", type=float, default=0.0, help="with --session: skip the first seconds")
    args = parser.parse_args()
    port = int(os.getenv("INTERVIEW_COPILOT_WS_PORT", "8015"))
    if args.say:
        asyncio.run(say(args.say, port))
    elif args.session is not None:
        folder = tempfile.TemporaryDirectory()
        source = Path(os.getenv("INTERVIEW_COPILOT_DB") or APP / "interview_runtime.sqlite3")
        copy = Path(folder.name) / "replay.sqlite3"
        shutil.copy(source, copy)
        os.environ["INTERVIEW_COPILOT_DB"] = str(copy)
        os.environ["INTERVIEW_COPILOT_RECORDINGS"] = str(Path(folder.name) / "recordings")
        replay = {"session": session_to_replay(copy, args.session), "speed": max(0.1, args.speed), "start": args.start}
        asyncio.run(serve("", "", replay))
    elif args.bank:
        folder = tempfile.TemporaryDirectory()
        os.environ["INTERVIEW_COPILOT_DB"] = str(Path(folder.name) / "simulated.sqlite3")
        asyncio.run(serve(args.bank, args.variants))
    else:
        parser.error("give a bank file, or --say \"text\"")
