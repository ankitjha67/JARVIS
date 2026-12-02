"""Offer the model only the tools a request is likely to need (FR-A8).

Sending every tool definition with every request costs about 27 000 tokens per model call, which is most of
the wait before a reply starts. A request is matched against tool names and descriptions; the matches, their
sibling tools, a small always-on set and anything already used in the conversation are offered. `tool_search`
is always offered, so a tool that was left out can still be found and used in the same run.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import Field

from ..policy import Tier
from .registry import REGISTRY, Args, Tool, tool

SMALL_REGISTRY = 60  # at or below this many tools, selection is not worth the risk of leaving one out
MAX_OFFERED = 70
TOP_MATCHES = 12

CORE: frozenset[str] = frozenset({
    "tool_search", "shell_run", "system_status",
    "files_list", "files_read", "files_write", "files_search", "files_open",
    "apps_open", "apps_search", "windows_list", "window_focus", "window_close", "web_open",
    "clipboard_read", "clipboard_write", "volume_set", "media_control", "screen_capture",
    "ui_snapshot", "ui_click", "ui_type", "ui_hotkey",
    "browser_open", "browser_snapshot", "browser_read", "browser_click", "browser_type",
    "weather_get", "timer_set", "reminder_set", "memory_remember", "memory_recall", "note_add",
    "model_switch", "model_current",
})

_STOP = frozenset("""a an the to of in on at for from with by and or is are was be it this that these those my me
i you your we our can could would should will please do does did have has had what which who how when where
why some any all get set make show tell give want need like just now up out about into over there here then
jarvis hey hi ok okay""".split())

# What people say → words that appear in tool names and descriptions.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "mail": ("email",), "inbox": ("email", "inbox"), "song": ("music",), "track": ("music", "media"),
    "playlist": ("music",), "alarm": ("timer", "reminder"), "remind": ("reminder",), "meeting": ("schedule",),
    "calendar": ("schedule",), "light": ("ha", "brightness"), "lamp": ("ha",), "thermostat": ("ha", "temperature"),
    "photo": ("image", "screenshot"), "picture": ("image", "screenshot"), "draw": ("image",),
    "pdf": ("file", "extract", "document"), "message": ("telegram", "whatsapp", "inbox"),
    "text": ("whatsapp", "telegram"), "news": ("situation", "research", "briefing"),
    "morning": ("briefing",), "aqi": ("weather", "air"), "air": ("weather",), "pollution": ("weather", "air"),
    "rain": ("weather",), "forecast": ("weather",), "temperature": ("weather",), "humidity": ("weather",),
    "video": ("youtube",), "watch": ("youtube",), "fly": ("flight",), "repo": ("git",), "commit": ("git",),
    "branch": ("git",), "password": ("credential",), "bill": ("invoice",), "phone": ("call", "voice"),
    "ring": ("call",), "todo": ("note", "reminder"), "task": ("bg", "note", "reminder"), "memo": ("voice", "memo", "note"),
    "record": ("memo", "workflow", "clip"), "feed": ("situation",), "alert": ("situation", "sentinel"),
    "avatar": ("avatar",), "dashboard": ("dashboard",), "widget": ("dashboard",), "wifi": ("wifi",),
    "bluetooth": ("bluetooth",), "bright": ("brightness",), "dim": ("brightness",), "kill": ("process", "security"),
    "site": ("browser", "web"), "website": ("browser", "web"), "page": ("browser", "chrome"), "tab": ("browser", "chrome"),
    "google": ("browser", "web", "research"), "search": ("search", "research"), "find": ("search", "file"),
    "remember": ("memory",), "forget": ("memory",), "focus": ("focus",), "pomodoro": ("focus",),
    "screen": ("screen", "screenshot"), "summarise": ("research", "digest"), "summarize": ("research", "digest"),
    "miss": ("inbox", "briefing"), "unread": ("inbox", "email"), "brief": ("briefing",), "day": ("briefing", "todo"),
    "llm": ("model",), "faster": ("model", "switch"), "smarter": ("model", "switch"), "opus": ("model",),
    "claude": ("model",), "gpt": ("model",), "gemini": ("model",), "llama": ("model",), "groq": ("model",),
    "home": ("ha",), "post": ("buffer",), "tweet": ("buffer",), "skill": ("skill", "community"),
    "undo": ("undo",), "schedule": ("schedule", "routine"), "every": ("schedule", "routine"),
    "daily": ("routine", "schedule", "note"), "health": ("fitness",), "water": ("fitness",), "steps": ("fitness",),
}

_WORD = re.compile(r"[a-z][a-z0-9]+")


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _tokens(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP}


def family(t: Tool) -> str:
    """Tools that are used together: one connected server, or one tool module."""
    if t.name.startswith("mcp__"):
        return "__".join(t.name.split("__")[:2])
    return getattr(t.handler, "__module__", "") or t.name


_INDEX: dict[str, tuple[Tool, set[str], set[str]]] = {}


def _indexed(t: Tool) -> tuple[set[str], set[str]]:
    cached = _INDEX.get(t.name)
    if cached is not None and cached[0] is t:
        return cached[1], cached[2]
    module = family(t).rsplit(".", 1)[-1].replace("_tools", "")
    name_words = _tokens(t.name.replace("_", " ") + " " + module.replace("_", " "))
    desc_words = _tokens(t.description)
    _INDEX[t.name] = (t, name_words, desc_words)
    return name_words, desc_words


def _query_words(text: str) -> set[str]:
    words = _tokens(text)
    for raw in _WORD.findall(text.lower()):
        for key in (raw, _stem(raw)):
            words.update(_stem(s) for s in _SYNONYMS.get(key, ()))
    return words


def score(query: str) -> list[tuple[float, Tool]]:
    """Every tool with a non-zero match for the query, best first."""
    words = _query_words(query)
    if not words:
        return []
    out: list[tuple[float, Tool]] = []
    for t in REGISTRY.values():
        name_words, desc_words = _indexed(t)
        value = 3.0 * len(words & name_words) + 1.0 * len(words & desc_words)
        if value:
            out.append((value, t))
    out.sort(key=lambda pair: (-pair[0], pair[1].name))
    return out


def _used_in(messages: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for m in messages[-24:]:
        for call in m.get("tool_calls") or ():
            names.add(str(call.get("name", "")))
    return names


def with_family(names: set[str]) -> set[str]:
    families = {family(REGISTRY[n]) for n in names if n in REGISTRY}
    return {t.name for t in REGISTRY.values() if family(t) in families}


def select(text: str, messages: list[dict[str, Any]] | None = None, mode: str = "auto") -> set[str]:
    """Names of the tools to offer for this request."""
    if mode == "all" or len(REGISTRY) <= SMALL_REGISTRY:
        return set(REGISTRY)
    # Earlier user turns matter too: "do the same for tomorrow" names nothing by itself.
    recent_user = [str(m.get("content") or "") for m in (messages or [])[-8:] if m.get("role") == "user"][-3:]
    matched = [t.name for _, t in score(" ".join([*recent_user, text]))[:TOP_MATCHES]]
    chosen = {n for n in CORE if n in REGISTRY}
    for group in (with_family(_used_in(messages or [])), with_family(set(matched))):
        for name in sorted(group):
            if len(chosen) >= MAX_OFFERED:
                break
            chosen.add(name)
    chosen.update(matched)  # a direct match is offered even when its siblings did not fit
    return chosen


class ToolSearchArgs(Args):
    query: str = Field(..., min_length=2, max_length=200,
                       description="What you need to do, in a few words, e.g. 'send whatsapp message' or 'create invoice'.")


@tool("tool_search",
      "Find tools that are not currently listed. Call this before saying something cannot be done: only the "
      "tools likely to be needed are listed for each request. Matching tools become available on the next step.",
      ToolSearchArgs, Tier.T0, summary=lambda a: f"Find tools: {a.query[:60]}")
async def tool_search(a: ToolSearchArgs) -> dict:
    found = score(a.query)[:10]
    return {"tools": [{"name": t.name, "description": t.description[:200]} for _, t in found],
            "count": len(found), "note": "These tools can be called from the next step." if found else
            "No tool matches. Try other words, or use shell_run or the browser."}


def after_search(query: str) -> set[str]:
    """The tools a `tool_search` call makes available: its matches and their siblings."""
    return with_family({t.name for _, t in score(query)[:10]})
