"""Voice memos: record from the microphone, transcribe on this computer, keep, search.

`voice_memo_start` opens the default microphone and writes a WAV file under data/voice_memos; `voice_memo_stop`
closes it and transcribes the recording with the local Whisper model (nothing is uploaded). Recording stops by
itself at the length limit so a forgotten memo cannot fill the disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

log = logging.getLogger(__name__)

_MEMO_DIR = DATA_DIR / "voice_memos"
SAMPLE_RATE = 16000
MAX_SECONDS = 30 * 60
_stt: Any = None
_stt_lock = threading.Lock()


def _memo_dir() -> Path:
    _MEMO_DIR.mkdir(parents=True, exist_ok=True)
    return _MEMO_DIR


class Recorder:
    """One recording at a time: a microphone stream whose blocks are appended to a WAV file."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stream: Any = None
        self._wav: wave.Wave_write | None = None
        self.path: Path | None = None
        self.title = ""
        self.started = 0.0
        self.frames = 0
        self.level = 0.0
        self.on_limit: Any = None  # called (from the audio thread) when the length limit stops a recording

    @property
    def active(self) -> bool:
        return self._stream is not None

    def status(self) -> dict[str, Any]:
        return {"recording": self.active, "title": self.title,
                "seconds": round(self.frames / SAMPLE_RATE, 1) if self.active else 0.0,
                "level": round(self.level, 3) if self.active else 0.0}

    def start(self, title: str = "") -> Path:
        import numpy as np
        import sounddevice as sd

        with self._lock:
            if self.active:
                raise ToolError("A voice memo is already being recorded. Stop it first.")
            path = _memo_dir() / f"memo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.wav"
            wav = wave.open(str(path), "wb")
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)

            def on_audio(indata: Any, frames: int, _time: Any, _status: Any) -> None:
                current = self._wav
                if current is None:
                    return
                current.writeframes(indata.tobytes())
                self.frames += frames
                peak = float(np.abs(indata).max()) / 32768.0
                self.level = max(peak, self.level * 0.8)
                if self.frames >= MAX_SECONDS * SAMPLE_RATE and self.on_limit:
                    callback, self.on_limit = self.on_limit, None
                    threading.Thread(target=callback, daemon=True).start()  # never stop a stream from its own callback

            try:
                stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", callback=on_audio)
                self._wav, self.path, self.title, self.started, self.frames = wav, path, title, time.time(), 0
                stream.start()
            except Exception as exc:
                wav.close()
                self._wav = None
                path.unlink(missing_ok=True)
                raise ToolError("The microphone could not be opened. Check the microphone privacy settings.") from exc
            self._stream = stream
            return path

    def stop(self) -> tuple[Path, float]:
        with self._lock:
            if not self.active or self.path is None:
                raise ToolError("No voice memo is being recorded.")
            stream, wav, path = self._stream, self._wav, self.path
            self._stream, self._wav = None, None
            try:
                stream.stop()
                stream.close()
            finally:
                if wav is not None:
                    wav.close()
            return path, self.frames / SAMPLE_RATE


recorder = Recorder()


def transcribe_file(path: Path) -> str:
    """Local Whisper over a whole recording (voice-activity filtering skips the silences). Blocking."""
    global _stt
    with _stt_lock:
        if _stt is None:
            from .. import wake

            _stt = wake.load_stt()
        segments, _info = _stt.transcribe(str(path), language="en", beam_size=2, vad_filter=True,
                                          condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segments).strip()


def save_memo(transcript: str, title: str = "", duration: float = 0.0, audio_path: str = "",
              tags: list[str] | None = None) -> dict[str, Any]:
    memo_id = f"memo_{int(time.time() * 1000)}"
    memo = {
        "id": memo_id,
        "title": (title or transcript[:60] or "Untitled memo").strip(),
        "transcript": transcript,
        "duration_seconds": round(duration, 1),
        "audio_path": audio_path,
        "tags": [t.lower() for t in (tags or [])][:10],
        "created": datetime.now().isoformat(timespec="seconds"),
        "word_count": len(transcript.split()),
    }
    path = _memo_dir() / f"{memo_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(memo, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, path)
    return memo


def all_memos() -> list[dict[str, Any]]:
    memos = []
    for f in sorted(_memo_dir().glob("memo_*.json"), reverse=True):
        try:
            memos.append(json.loads(f.read_text("utf-8")))
        except (OSError, ValueError):
            continue
    return memos


def _brief(m: dict[str, Any]) -> dict[str, Any]:
    return {"id": m["id"], "title": m["title"], "duration": m.get("duration_seconds", 0),
            "word_count": m.get("word_count", 0), "created": m["created"], "tags": m.get("tags", []),
            "has_audio": bool(m.get("audio_path"))}


def _load(memo_id: str) -> tuple[Path, dict[str, Any]]:
    if not memo_id.startswith("memo_") or not memo_id[5:].isdigit():
        raise ToolError(f"{memo_id} is not a memo id.")
    path = _memo_dir() / f"{memo_id}.json"
    if not path.exists():
        raise ToolError(f"Memo {memo_id} was not found.")
    return path, json.loads(path.read_text("utf-8"))


def delete_memo(memo_id: str) -> str:
    path, memo = _load(memo_id)
    audio = Path(memo.get("audio_path") or "")
    # Only ever remove audio that lives in the memo folder, whatever the record says.
    if audio.name and audio.parent.resolve() == _memo_dir().resolve():
        audio.unlink(missing_ok=True)
    path.unlink()
    return memo.get("title", "")


async def finish_recording(title: str = "", tags: list[str] | None = None) -> dict[str, Any]:
    """Stop the recorder, transcribe and store the memo."""
    path, seconds = await asyncio.to_thread(recorder.stop)
    if seconds < 0.5:
        path.unlink(missing_ok=True)
        raise ToolError("Nothing was recorded.")
    try:
        transcript = await asyncio.to_thread(transcribe_file, path)
        note = ""
    except Exception as exc:  # noqa: BLE001 - the audio is kept even when the speech model cannot run
        log.warning("memo transcription failed: %s", exc)
        transcript, note = "", "The recording was saved but could not be transcribed."
    memo = save_memo(transcript, title or recorder.title, seconds, str(path), tags)
    return {**_brief(memo), "transcript": transcript[:2000], "note": note}


def _notify() -> None:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is not None and hasattr(hub, "desk_changed"):
        hub.desk_changed()


class MemoStartArgs(Args):
    title: str = Field("", max_length=200, description="Optional title for the memo")


@tool("voice_memo_start", "Start recording a voice memo from the microphone. Recording continues until "
      "voice_memo_stop (30 minutes at most).", MemoStartArgs, Tier.T1,
      summary=lambda a: f"Record memo{': ' + a.title[:40] if a.title else ''}")
async def voice_memo_start(a: MemoStartArgs) -> dict:
    await asyncio.to_thread(recorder.start, a.title)
    _notify()
    return {"recording": True, "limit_minutes": MAX_SECONDS // 60, "note": "Tell the user it is recording."}


class MemoStopArgs(Args):
    title: str = Field("", max_length=200, description="Title to file it under (defaults to its first words)")
    tags: list[str] = Field(default_factory=list)


@tool("voice_memo_stop", "Stop the recording, transcribe it locally and save the memo.",
      MemoStopArgs, Tier.T1, taints=True, summary=lambda a: "Stop and save memo")
async def voice_memo_stop(a: MemoStopArgs) -> dict:
    memo = await finish_recording(a.title, a.tags)
    _notify()
    return memo


class MemoSaveArgs(Args):
    title: str = Field("", max_length=200, description="Optional title for the memo")
    transcript: str = Field(..., min_length=1, max_length=50000, description="The text to keep")
    tags: list[str] = Field(default_factory=list, description="Searchable tags")


@tool("voice_memo_save", "Save dictated text as a memo without recording audio.",
      MemoSaveArgs, Tier.T1, summary=lambda a: f"Save memo: {a.title or a.transcript[:40]}")
async def voice_memo_save(a: MemoSaveArgs) -> dict:
    memo = save_memo(a.transcript, a.title, tags=a.tags)
    _notify()
    return _brief(memo)


class MemoListArgs(Args):
    limit: int = Field(20, ge=1, le=100)
    tag: str | None = Field(None, description="Filter by tag")


@tool("voice_memo_list", "List saved voice memos, newest first.",
      MemoListArgs, Tier.T0, taints=True, summary=lambda a: f"List voice memos (limit {a.limit})")
async def voice_memo_list(a: MemoListArgs) -> dict:
    memos = [m for m in all_memos() if not a.tag or a.tag.lower() in m.get("tags", [])][: a.limit]
    return {"memos": [_brief(m) for m in memos], "count": len(memos), **recorder.status()}


class MemoSearchArgs(Args):
    query: str = Field(..., min_length=1, max_length=200, description="Words to look for in titles and transcripts")
    limit: int = Field(10, ge=1, le=50)


@tool("voice_memo_search", "Search voice memo titles and transcripts; every word must appear.",
      MemoSearchArgs, Tier.T0, taints=True, summary=lambda a: f"Search memos: {a.query[:40]}")
async def voice_memo_search(a: MemoSearchArgs) -> dict:
    words = a.query.lower().split()
    results = []
    for m in all_memos():
        text = m.get("transcript", "")
        haystack = f"{m.get('title', '')} {text}".lower()
        if not all(w in haystack for w in words):
            continue
        at = max(0, text.lower().find(words[0]))
        start, end = max(0, at - 60), min(len(text), at + 120)
        results.append({**_brief(m), "excerpt": ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")})
        if len(results) >= a.limit:
            break
    return {"results": results, "count": len(results), "query": a.query}


class MemoGetArgs(Args):
    memo_id: str = Field(..., description="Memo ID to retrieve")


@tool("voice_memo_get", "Retrieve a full voice memo by ID.",
      MemoGetArgs, Tier.T0, taints=True, summary=lambda a: f"Get memo: {a.memo_id}")
async def voice_memo_get(a: MemoGetArgs) -> dict:
    return _load(a.memo_id)[1]


class MemoDeleteArgs(Args):
    memo_id: str = Field(..., description="Memo ID to delete")


@tool("voice_memo_delete", "Delete a voice memo and its recording.",
      MemoDeleteArgs, Tier.T1, summary=lambda a: f"Delete memo: {a.memo_id}")
async def voice_memo_delete(a: MemoDeleteArgs) -> dict:
    title = delete_memo(a.memo_id)
    _notify()
    return {"deleted": a.memo_id, "title": title}
