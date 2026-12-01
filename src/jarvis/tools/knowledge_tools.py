"""Knowledge base: personal wiki / second brain with linked entries and full-text search.

Entries are Markdown files stored in data/knowledge/.  Each entry has a title,
body, tags, and optional links to other entries — forming a personal knowledge
graph that Jarvis can search and reason over.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

log = logging.getLogger(__name__)

_KB_DIR = DATA_DIR / "knowledge"
_INDEX_FILE = DATA_DIR / "knowledge" / "_index.json"


def _kb_dir() -> Path:
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    return _KB_DIR


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80]


def _load_index() -> dict[str, dict[str, Any]]:
    if _INDEX_FILE.exists():
        try:
            return json.loads(_INDEX_FILE.read_text("utf-8"))
        except Exception:
            return {}
    return {}


def _save_index(idx: dict[str, dict[str, Any]]) -> None:
    _INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
    _INDEX_FILE.write_text(json.dumps(idx, ensure_ascii=False, indent=1), "utf-8")


# ---------------------------------------------------------------------------
# Add / update
# ---------------------------------------------------------------------------

class KBAddArgs(Args):
    title: str = Field(..., min_length=1, max_length=200, description="Entry title")
    body: str = Field(..., min_length=1, max_length=10000, description="Markdown content")
    tags: list[str] = Field(default_factory=list, description="Tags for categorisation")
    links: list[str] = Field(default_factory=list, description="Titles of related entries (creates links)")


@tool("kb_add", "Add or update a knowledge base entry (personal wiki / second brain).",
      KBAddArgs, Tier.T0, summary=lambda a: f"KB: {a.title}")
async def kb_add(a: KBAddArgs) -> dict:
    slug = _slug(a.title)
    path = _kb_dir() / f"{slug}.md"

    frontmatter = (
        f"---\ntitle: {a.title}\ntags: {json.dumps(a.tags)}\n"
        f"links: {json.dumps(a.links)}\n"
        f"updated: {time.strftime('%Y-%m-%d %H:%M:%S')}\n---\n\n"
    )
    path.write_text(frontmatter + a.body, "utf-8")

    idx = _load_index()
    idx[slug] = {
        "title": a.title,
        "tags": a.tags,
        "links": [_slug(l) for l in a.links],
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "words": len(a.body.split()),
    }
    _save_index(idx)
    return {"saved": a.title, "slug": slug, "linked_to": a.links}


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

class KBSearchArgs(Args):
    query: str = Field(..., min_length=1, max_length=200, description="Search query (matches title, tags, and body text)")
    tag: str | None = Field(None, description="Filter by tag")
    limit: int = Field(10, ge=1, le=50, description="Max results")


@tool("kb_search", "Search the knowledge base by keyword, tag, or full-text.",
      KBSearchArgs, Tier.T0, summary=lambda a: f"KB search: {a.query}")
async def kb_search(a: KBSearchArgs) -> dict:
    q = a.query.lower()
    idx = _load_index()
    results: list[dict[str, Any]] = []

    for slug, meta in idx.items():
        if a.tag and a.tag not in meta.get("tags", []):
            continue
        score = 0
        title = meta.get("title", "").lower()
        if q in title:
            score += 10
        if any(q in t.lower() for t in meta.get("tags", [])):
            score += 5
        path = _kb_dir() / f"{slug}.md"
        if path.exists():
            body = path.read_text("utf-8").lower()
            count = body.count(q)
            if count > 0:
                score += min(count, 20)
        if score > 0:
            results.append({
                "title": meta["title"],
                "slug": slug,
                "tags": meta.get("tags", []),
                "score": score,
                "words": meta.get("words", 0),
                "updated": meta.get("updated", ""),
            })

    results.sort(key=lambda r: r["score"], reverse=True)
    return {"results": results[: a.limit], "total_matches": len(results)}


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

class KBReadArgs(Args):
    title: str = Field(..., description="Entry title or slug")


@tool("kb_read", "Read a knowledge base entry in full.",
      KBReadArgs, Tier.T0, summary=lambda a: f"KB read: {a.title}")
async def kb_read(a: KBReadArgs) -> dict:
    slug = _slug(a.title)
    path = _kb_dir() / f"{slug}.md"
    if not path.exists():
        raise ToolError(f"Entry '{a.title}' not found in knowledge base.")
    content = path.read_text("utf-8")
    idx = _load_index()
    meta = idx.get(slug, {})
    linked_entries: list[str] = []
    for link_slug in meta.get("links", []):
        link_meta = idx.get(link_slug)
        if link_meta:
            linked_entries.append(link_meta["title"])
    return {
        "title": meta.get("title", a.title),
        "tags": meta.get("tags", []),
        "linked_to": linked_entries,
        "content": content,
    }


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

class KBListArgs(Args):
    tag: str | None = Field(None, description="Filter by tag")
    limit: int = Field(20, ge=1, le=100)


@tool("kb_list", "List all knowledge base entries.",
      KBListArgs, Tier.T0, summary=lambda a: f"KB list{f' tag:{a.tag}' if a.tag else ''}")
async def kb_list(a: KBListArgs) -> dict:
    idx = _load_index()
    entries: list[dict[str, Any]] = []
    for slug, meta in idx.items():
        if a.tag and a.tag not in meta.get("tags", []):
            continue
        entries.append({
            "title": meta["title"],
            "slug": slug,
            "tags": meta.get("tags", []),
            "words": meta.get("words", 0),
            "links": len(meta.get("links", [])),
            "updated": meta.get("updated", ""),
        })
    entries.sort(key=lambda e: e["updated"], reverse=True)
    return {"entries": entries[: a.limit], "total": len(entries)}


# ---------------------------------------------------------------------------
# Graph (show connections)
# ---------------------------------------------------------------------------

class KBGraphArgs(Args):
    title: str | None = Field(None, description="Centre the graph on this entry (shows its links and backlinks)")


@tool("kb_graph", "Show the knowledge graph — connections between entries.",
      KBGraphArgs, Tier.T0, summary=lambda a: f"KB graph{f': {a.title}' if a.title else ''}")
async def kb_graph(a: KBGraphArgs) -> dict:
    idx = _load_index()
    if a.title:
        slug = _slug(a.title)
        meta = idx.get(slug)
        if not meta:
            raise ToolError(f"Entry '{a.title}' not found.")
        forward = [idx[l]["title"] for l in meta.get("links", []) if l in idx]
        backlinks = [m["title"] for s, m in idx.items() if slug in m.get("links", []) and s != slug]
        return {"entry": meta["title"], "links_to": forward, "linked_from": backlinks}
    nodes = [{"title": m["title"], "slug": s, "links": len(m.get("links", []))}
             for s, m in idx.items()]
    edges = []
    for s, m in idx.items():
        for target in m.get("links", []):
            if target in idx:
                edges.append({"from": m["title"], "to": idx[target]["title"]})
    return {"nodes": len(nodes), "edges": len(edges), "graph": {"nodes": nodes, "edges": edges}}


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

class KBDeleteArgs(Args):
    title: str = Field(..., description="Entry title or slug to delete")


@tool("kb_delete", "Delete a knowledge base entry.",
      KBDeleteArgs, Tier.T1, sensitive=True,
      summary=lambda a: f"KB delete: {a.title}")
async def kb_delete(a: KBDeleteArgs) -> dict:
    slug = _slug(a.title)
    path = _kb_dir() / f"{slug}.md"
    if not path.exists():
        raise ToolError(f"Entry '{a.title}' not found.")
    path.unlink()
    idx = _load_index()
    idx.pop(slug, None)
    _save_index(idx)
    return {"deleted": a.title}
