"""Unified inbox: aggregate messages from Mail, Telegram, Slack, Discord,
WhatsApp, and other channels into one prioritised stream.

Inspired by K.A.R.A's unified Communications tab that shows all messages
across platforms in a single view with filtering and priority sorting.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, tool

log = logging.getLogger(__name__)

_INBOX_DIR = DATA_DIR / "inbox"

CHANNELS = ("email", "telegram", "slack", "discord", "whatsapp", "sms", "line", "other")


def _inbox_dir() -> Path:
    _INBOX_DIR.mkdir(parents=True, exist_ok=True)
    return _INBOX_DIR


# ---------------------------------------------------------------------------
# Ingest a message into the unified inbox
# ---------------------------------------------------------------------------

class InboxIngestArgs(Args):
    channel: str = Field(..., description=f"Source channel: {', '.join(CHANNELS)}")
    sender: str = Field(..., min_length=1, max_length=200, description="Sender name or identifier")
    subject: str = Field("", max_length=300, description="Subject or first line")
    body: str = Field("", max_length=5000, description="Message body (truncated if long)")
    priority: Literal["high", "normal", "low"] = Field("normal")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Channel-specific metadata")


@tool("inbox_ingest", "Add a message to the unified inbox from any channel.",
      InboxIngestArgs, Tier.T1,
      summary=lambda a: f"Ingest {a.channel} msg from {a.sender}")
async def inbox_ingest(a: InboxIngestArgs) -> dict:
    msg_id = f"{a.channel}_{int(time.time() * 1000)}"
    entry = {
        "id": msg_id,
        "channel": a.channel,
        "sender": a.sender,
        "subject": a.subject,
        "body": a.body[:5000],
        "priority": a.priority,
        "read": False,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "metadata": a.metadata,
    }
    path = _inbox_dir() / f"{msg_id}.json"
    path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), "utf-8")
    return {"ingested": msg_id, "channel": a.channel, "sender": a.sender}


# ---------------------------------------------------------------------------
# List / filter inbox
# ---------------------------------------------------------------------------

class InboxListArgs(Args):
    channel: str | None = Field(None, description="Filter by channel")
    unread_only: bool = Field(False, description="Show only unread messages")
    priority: str | None = Field(None, description="Filter by priority: high, normal, low")
    limit: int = Field(20, ge=1, le=100)


@tool("inbox_list", "List messages in the unified inbox with optional filters.",
      InboxListArgs, Tier.T0,
      summary=lambda a: f"Inbox: {a.channel or 'all'} ({'unread' if a.unread_only else 'all'})")
async def inbox_list(a: InboxListArgs) -> dict:
    messages = []
    for f in sorted(_inbox_dir().glob("*.json"), reverse=True):
        try:
            msg = json.loads(f.read_text("utf-8"))
        except Exception:
            continue
        if a.channel and msg.get("channel") != a.channel:
            continue
        if a.unread_only and msg.get("read"):
            continue
        if a.priority and msg.get("priority") != a.priority:
            continue
        messages.append({
            "id": msg["id"],
            "channel": msg["channel"],
            "sender": msg["sender"],
            "subject": msg.get("subject", ""),
            "priority": msg["priority"],
            "read": msg["read"],
            "timestamp": msg["timestamp"],
        })
        if len(messages) >= a.limit:
            break
    return {"messages": messages, "count": len(messages)}


# ---------------------------------------------------------------------------
# Mark read / archive
# ---------------------------------------------------------------------------

class InboxMarkArgs(Args):
    msg_id: str = Field(..., description="Message ID to mark")
    action: Literal["read", "unread", "archive"] = Field("read")


@tool("inbox_mark", "Mark an inbox message as read, unread, or archive it.",
      InboxMarkArgs, Tier.T1,
      summary=lambda a: f"Inbox {a.action}: {a.msg_id}")
async def inbox_mark(a: InboxMarkArgs) -> dict:
    path = _inbox_dir() / f"{a.msg_id}.json"
    if not path.exists():
        return {"error": f"Message {a.msg_id} not found"}
    if a.action == "archive":
        archive_dir = _inbox_dir() / "archive"
        archive_dir.mkdir(exist_ok=True)
        path.rename(archive_dir / path.name)
        return {"archived": a.msg_id}
    msg = json.loads(path.read_text("utf-8"))
    msg["read"] = a.action == "read"
    path.write_text(json.dumps(msg, ensure_ascii=False, indent=2), "utf-8")
    return {"marked": a.action, "id": a.msg_id}


# ---------------------------------------------------------------------------
# Unread counts per channel
# ---------------------------------------------------------------------------

class InboxCountArgs(Args):
    pass


@tool("inbox_counts", "Get unread message counts per channel.",
      InboxCountArgs, Tier.T0,
      summary=lambda a: "Inbox unread counts")
async def inbox_counts(a: InboxCountArgs) -> dict:
    counts: dict[str, int] = {}
    total = 0
    for f in _inbox_dir().glob("*.json"):
        try:
            msg = json.loads(f.read_text("utf-8"))
            if not msg.get("read"):
                ch = msg.get("channel", "other")
                counts[ch] = counts.get(ch, 0) + 1
                total += 1
        except Exception:
            continue
    return {"unread_by_channel": counts, "total_unread": total}
