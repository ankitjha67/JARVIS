"""Voice memo tools: record, transcribe, store, and search voice memos.

Inspired by K.A.R.A's voice recording feature visible in the radial menu.
Handles the metadata and storage side — actual audio capture and transcription
are delegated to the platform audio APIs and Whisper/STT services.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, tool

log = logging.getLogger(__name__)

_MEMO_DIR = DATA_DIR / "voice_memos"


def _memo_dir() -> Path:
    _MEMO_DIR.mkdir(parents=True, exist_ok=True)
    return _MEMO_DIR


# ---------------------------------------------------------------------------
# Save a voice memo (after transcription)
# ---------------------------------------------------------------------------

class MemoSaveArgs(Args):
    title: str = Field("", max_length=200, description="Optional title for the memo")
    transcript: str = Field(..., min_length=1, max_length=50000, description="Transcribed text of the voice memo")
    duration_seconds: float = Field(0, ge=0, description="Audio duration in seconds")
    audio_path: str = Field("", description="Path to the audio file on disk (if saved)")
    tags: list[str] = Field(default_factory=list, description="Searchable tags")


@tool("voice_memo_save", "Save a voice memo with its transcript for later search and retrieval.",
      MemoSaveArgs, Tier.T1,
      summary=lambda a: f"Save memo: {a.title or a.transcript[:40]}")
async def voice_memo_save(a: MemoSaveArgs) -> dict:
    memo_id = f"memo_{int(time.time() * 1000)}"
    memo = {
        "id": memo_id,
        "title": a.title or a.transcript[:60].strip(),
        "transcript": a.transcript,
        "duration_seconds": a.duration_seconds,
        "audio_path": a.audio_path,
        "tags": a.tags,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "word_count": len(a.transcript.split()),
    }
    path = _memo_dir() / f"{memo_id}.json"
    path.write_text(json.dumps(memo, ensure_ascii=False, indent=2), "utf-8")
    return {"saved": memo_id, "title": memo["title"], "word_count": memo["word_count"]}


# ---------------------------------------------------------------------------
# List memos
# ---------------------------------------------------------------------------

class MemoListArgs(Args):
    limit: int = Field(20, ge=1, le=100)
    tag: str | None = Field(None, description="Filter by tag")


@tool("voice_memo_list", "List saved voice memos, newest first.",
      MemoListArgs, Tier.T0,
      summary=lambda a: f"List voice memos (limit {a.limit})")
async def voice_memo_list(a: MemoListArgs) -> dict:
    memos = []
    for f in sorted(_memo_dir().glob("memo_*.json"), reverse=True):
        if len(memos) >= a.limit:
            break
        try:
            m = json.loads(f.read_text("utf-8"))
            if a.tag and a.tag not in m.get("tags", []):
                continue
            memos.append({
                "id": m["id"],
                "title": m["title"],
                "duration": m.get("duration_seconds", 0),
                "word_count": m.get("word_count", 0),
                "created": m["created"],
                "tags": m.get("tags", []),
            })
        except Exception:
            continue
    return {"memos": memos, "count": len(memos)}


# ---------------------------------------------------------------------------
# Search memos
# ---------------------------------------------------------------------------

class MemoSearchArgs(Args):
    query: str = Field(..., min_length=1, max_length=200, description="Text to search in transcripts")
    limit: int = Field(10, ge=1, le=50)


@tool("voice_memo_search", "Search voice memo transcripts for a keyword or phrase.",
      MemoSearchArgs, Tier.T0,
      summary=lambda a: f"Search memos: {a.query[:40]}")
async def voice_memo_search(a: MemoSearchArgs) -> dict:
    query_lower = a.query.lower()
    results = []
    for f in sorted(_memo_dir().glob("memo_*.json"), reverse=True):
        if len(results) >= a.limit:
            break
        try:
            m = json.loads(f.read_text("utf-8"))
            transcript = m.get("transcript", "")
            if query_lower in transcript.lower():
                idx = transcript.lower().index(query_lower)
                start = max(0, idx - 60)
                end = min(len(transcript), idx + len(a.query) + 60)
                results.append({
                    "id": m["id"],
                    "title": m["title"],
                    "excerpt": f"...{transcript[start:end]}...",
                    "created": m["created"],
                })
        except Exception:
            continue
    return {"results": results, "count": len(results), "query": a.query}


# ---------------------------------------------------------------------------
# Get full memo
# ---------------------------------------------------------------------------

class MemoGetArgs(Args):
    memo_id: str = Field(..., description="Memo ID to retrieve")


@tool("voice_memo_get", "Retrieve a full voice memo by ID.",
      MemoGetArgs, Tier.T0,
      summary=lambda a: f"Get memo: {a.memo_id}")
async def voice_memo_get(a: MemoGetArgs) -> dict:
    path = _memo_dir() / f"{a.memo_id}.json"
    if not path.exists():
        return {"error": f"Memo {a.memo_id} not found"}
    return json.loads(path.read_text("utf-8"))


# ---------------------------------------------------------------------------
# Delete memo
# ---------------------------------------------------------------------------

class MemoDeleteArgs(Args):
    memo_id: str = Field(..., description="Memo ID to delete")


@tool("voice_memo_delete", "Delete a voice memo.",
      MemoDeleteArgs, Tier.T1,
      summary=lambda a: f"Delete memo: {a.memo_id}")
async def voice_memo_delete(a: MemoDeleteArgs) -> dict:
    path = _memo_dir() / f"{a.memo_id}.json"
    if not path.exists():
        return {"error": f"Memo {a.memo_id} not found"}
    memo = json.loads(path.read_text("utf-8"))
    path.unlink()
    return {"deleted": a.memo_id, "title": memo.get("title", "")}
