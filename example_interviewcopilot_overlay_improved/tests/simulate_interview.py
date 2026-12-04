"""Run the app's server without speech recognition and type what the interviewer says.

For trying the answer bank in the overlay without a meeting. It works on a temporary database
with one empty interview, so the real interviews and sessions are not touched. Answer and Quick
still call the real model.

    python tests/simulate_interview.py bank.json [--variants tmp/bank_variants.json]

Then open overlay.html (the Electron app must be closed: both use port 8015) and, in another
terminal, send speech:

    python tests/simulate_interview.py --say "Tell me about yourself. And why did you leave 908?"

The text arrives word by word, like live recognition, and then as a final transcript.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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


async def serve(bank_path: str, variants_path: str) -> None:
    import websockets

    import server
    from actions import ActionService
    from answer_bank import validate_entries
    from config import settings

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

    async def speak(text: str) -> None:
        utterance_id = str(uuid.uuid4())
        words = text.split()
        for count in range(2, len(words) + 1, 2):
            await server.emit_transcript({
                "type": "transcript.partial", "utterance_id": utterance_id, "source": "other", "status": "partial",
                "text": " ".join(words[:count]), "created_at": time.time(),
            })
            await asyncio.sleep(0.25)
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

    server.handle_json = handle
    print(f"{len(entries)} answers loaded. Listening on ws://localhost:{settings.ws_port}", flush=True)
    async with websockets.serve(server.websocket_handler, settings.host, settings.ws_port, max_size=8 * 2**20):
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bank", nargs="?")
    parser.add_argument("--variants", default="")
    parser.add_argument("--say", default="")
    args = parser.parse_args()
    port = int(os.getenv("INTERVIEW_COPILOT_WS_PORT", "8015"))
    if args.say:
        asyncio.run(say(args.say, port))
    elif args.bank:
        folder = tempfile.TemporaryDirectory()
        os.environ["INTERVIEW_COPILOT_DB"] = str(Path(folder.name) / "simulated.sqlite3")
        asyncio.run(serve(args.bank, args.variants))
    else:
        parser.error("give a bank file, or --say \"text\"")
