"""Demo on the running app: an interviewer's voice asks questions and the overlay reacts.

Start the app (npm start), show the overlay (Ctrl+Shift+O) and stop any audio capture, then:

    powershell -File tests\\make_question_audio.ps1 -Cases tests\\demo_cases.json -Out tmp\\demo_audio
    python tests/demo_audio.py tests/demo_cases.json tmp/demo_audio [--sound | --speakers-only]

Each WAV is sent to the app's server at real speed, in the packets the app's own audio capture
sends, so the transcript and the prepared answers appear in the overlay as in a call. The audio
goes straight to the recognizer; --sound also plays it on the speakers (keep the app's own audio
capture stopped, or it hears the question twice). --speakers-only plays the audio and sends
nothing: use it with the app's capture of the computer audio running, the path of a real call. After each question the script does what
the case says, as if you had pressed the key: "option" opens the first prepared answer offered
(Alt+Shift+1), "answer" asks the model (Ctrl+Shift+1), "nothing" does nothing.

The questions and answers are saved in the app's current session, like a real interview.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
import wave
from pathlib import Path

import websockets

READ_SECONDS = 9  # time to look at the screen after each step


def packet(samples: bytes, rate: int) -> bytes:
    meta = json.dumps({"source": "others_audio", "sampleRate": rate}).encode("utf-8")
    return len(meta).to_bytes(4, "little") + meta + samples


async def main(cases_path: str, audio_dir: str, sound: bool = False, speakers_only: bool = False, port: int = 8015) -> None:
    cases = json.loads(Path(cases_path).read_text(encoding="utf-8"))
    files = sorted(Path(audio_dir).glob("*.wav"))
    assert len(files) == len(cases), f"{len(cases)} cases, {len(files)} audio files"
    events: list[dict] = []
    async with websockets.connect(f"ws://localhost:{port}", max_size=8 * 2**20) as socket:
        hello = json.loads(await socket.recv())
        print(f"interview: {hello['active_profile']['name']} | speech recognition: {hello.get('stt')}", flush=True)

        async def listen() -> None:
            async for message in socket:
                if isinstance(message, str):
                    events.append({**json.loads(message), "at": time.perf_counter()})

        listener = asyncio.create_task(listen())

        async def feed(samples: bytes, rate: int) -> None:
            if speakers_only:  # the app's own capture hears the speakers
                await asyncio.sleep(len(samples) / 2 / rate)
                return
            step = int(rate * 0.1) * 2
            clock = time.perf_counter()
            for start in range(0, len(samples), step):
                await socket.send(packet(samples[start : start + step], rate))
                clock += 0.1
                await asyncio.sleep(max(0.0, clock - time.perf_counter()))

        async def wait_for(kind: str, mark: int, seconds: float, **match) -> dict | None:
            end = time.perf_counter() + seconds
            while time.perf_counter() < end:
                for event in events[mark:]:
                    if event["type"] == kind and all(event.get(key) == value for key, value in match.items()):
                        return event
                await asyncio.sleep(0.05)
            return None

        await feed(b"\x00" * 32000, 16000)
        for number, (case, path) in enumerate(zip(cases, files), start=1):
            with wave.open(str(path)) as audio:
                rate, samples = audio.getframerate(), audio.readframes(audio.getnframes())
            mark = len(events)
            print(f"\n{number}. interviewer says: {case['text']}", flush=True)
            if sound or speakers_only:
                import winsound

                winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
            await feed(samples, rate)
            spoken = time.perf_counter()
            await feed(b"\x00" * int(rate * 2.0) * 2, rate)
            final = await wait_for("transcript.final", mark, 8)
            await asyncio.sleep(0.6)
            mine = events[mark:]
            heard = " ".join(event["text"].strip() for event in mine if event["type"] == "transcript.final")
            offers = [event for event in mine if event["type"] == "bank.suggestions"]
            options = offers[-1]["options"] if offers else []
            first_offer = next((event for event in offers if event["options"]), None)
            print(f"   heard: {heard!r}")
            when = f" (first shown {first_offer['at'] - spoken:+.1f} s from the end of the speech)" if first_offer else ""
            print(f"   overlay offers: {[option['title'] for option in options] or 'nothing'}{when}", flush=True)
            await asyncio.sleep(2.5)
            action_id, asked = str(uuid.uuid4()), time.perf_counter()
            upto = final["created_at"] + 1 if final else None
            if case["do"] == "option" and options:
                print(f"   -> Alt+Shift+1: open \"{options[0]['title']}\"")
                await socket.send(json.dumps({"type": "bank.show", "action_id": action_id, "entry_id": options[0]["id"],
                                              "text": options[0]["part"], "answered_up_to": upto}))
            elif case["do"] in ("answer", "option") and heard:
                print("   -> Ctrl+Shift+1: Answer (model)")
                await socket.send(json.dumps({"type": "action.request", "action_id": action_id, "action_type": "answer_last_n",
                                              "count": 1, "text": heard, "answered_up_to": upto}))
            else:
                print("   -> no key pressed")
                await asyncio.sleep(READ_SECONDS / 2)
                continue
            done = await wait_for("action.completed", mark, 40, action_id=action_id)
            if done:
                source = f"prepared text {done['bank_ids']}" if done.get("bank_ids") else "written by the model"
                text = " ".join(done["response"].split())
                print(f"   on screen after {done['at'] - asked:.1f} s, {source}:\n      {text[:230]}{'...' if len(text) > 230 else ''}", flush=True)
            else:
                error = next((event.get("message") for event in events[mark:] if event["type"] == "action.error"), "no answer in 40 s")
                print(f"   FAILED: {error}", flush=True)
            await asyncio.sleep(READ_SECONDS)
        listener.cancel()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main(sys.argv[1], sys.argv[2], sound="--sound" in sys.argv[3:], speakers_only="--speakers-only" in sys.argv[3:]))
