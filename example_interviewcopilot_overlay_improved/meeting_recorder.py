"""Saves the meeting audio to disk: the other people and my microphone, in separate WAV files.

Nothing is transcribed here. transcribe_meeting.py turns the files into one transcript after the
meeting, so recording adds no load to the live speech recognition, and the audio is still there
when a transcription goes wrong.

Files: recordings/<date_time>/<me|them>_<start in unix ms>.wav. A new file starts after a pause in
the stream (input stopped, connection lost), so the time inside a file always matches the clock.
"""

from __future__ import annotations

import json
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np


SOURCES = {"others_audio": "them", "my_audio": "me"}
GAP_SECONDS = 2.0
WRITE_SECONDS = 1.0  # at most this much audio is lost if the process is killed


class _Track:
    def __init__(self, folder: Path, name: str, sample_rate: int, started_at: float) -> None:
        self.sample_rate = sample_rate
        self.buffer = bytearray()
        self.last_chunk_at = started_at
        path = folder / f"{name}_{int(started_at * 1000)}.wav"
        self.file = wave.open(str(path), "wb")
        self.file.setnchannels(1)
        self.file.setsampwidth(2)
        self.file.setframerate(sample_rate)

    def add(self, chunk: bytes, now: float) -> None:
        self.buffer.extend(chunk)
        self.last_chunk_at = now
        if len(self.buffer) >= self.sample_rate * 2 * WRITE_SECONDS:
            self.flush()

    def flush(self) -> None:
        if self.buffer:
            # writeframes also corrects the WAV header, so the file is valid at any moment.
            self.file.writeframes(bytes(self.buffer))
            self.file._file.flush()
            self.buffer.clear()

    def close(self) -> None:
        self.flush()
        self.file.close()


class MeetingRecorder:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.folder: Path | None = None
        self.started_at = 0.0
        self.tracks: dict[str, _Track] = {}
        self.seconds: dict[str, float] = {}
        self.peaks: dict[str, int] = {}

    @property
    def active(self) -> bool:
        return self.folder is not None

    def start(self) -> None:
        """Does nothing when already recording: the page sends it again after a reconnection."""
        if self.active:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        # WAMP serves this folder: keep the recordings out of the web server.
        (self.root / ".htaccess").write_text("Require all denied\n", encoding="ascii")
        self.started_at = time.time()
        folder = self.root / datetime.fromtimestamp(self.started_at).strftime("%Y-%m-%d_%H-%M-%S")
        folder.mkdir(exist_ok=True)
        self.folder = folder
        self.seconds = {name: 0.0 for name in SOURCES.values()}
        self.peaks = {name: 0 for name in SOURCES.values()}

    def stop(self) -> None:
        for track in self.tracks.values():
            track.close()
        self.tracks.clear()
        self.folder = None

    def feed(self, message: bytes) -> None:
        """One audio packet from the page: 4-byte metadata length, JSON metadata, 16-bit mono PCM."""
        if self.folder is None:
            return
        size = int.from_bytes(message[:4], byteorder="little")
        metadata = json.loads(message[4 : 4 + size])
        name = SOURCES.get(metadata.get("source"))
        chunk = message[4 + size :]
        if not name or not chunk:
            return
        sample_rate = int(metadata["sampleRate"])
        duration = len(chunk) / 2 / sample_rate
        now = time.time()
        track = self.tracks.get(name)
        if track and (now - track.last_chunk_at > GAP_SECONDS or track.sample_rate != sample_rate):
            track.close()
            track = None
        if track is None:
            track = self.tracks[name] = _Track(self.folder, name, sample_rate, now - duration)
        track.add(chunk, now)
        self.seconds[name] += duration
        self.peaks[name] = max(self.peaks[name], int(np.abs(np.frombuffer(chunk, dtype=np.int16).astype(np.int32)).max()))

    def status(self) -> dict[str, Any]:
        """State for the page. `peaks` is the loudest sample since the last call (0 to 32768)."""
        now = time.time()
        status = {
            "type": "recording.status",
            "active": self.active,
            "elapsed": now - self.started_at if self.active else 0,
            "folder": str(self.folder or ""),
            "seconds": dict(self.seconds),
            "peaks": dict(self.peaks),
            "receiving": {
                name: name in self.tracks and now - self.tracks[name].last_chunk_at < GAP_SECONDS
                for name in SOURCES.values()
            },
        }
        self.peaks = {name: 0 for name in SOURCES.values()}
        return status
