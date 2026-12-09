#!/usr/bin/env python3
"""Translate agentskills.io skills → Claude Code SKILL.md and Jarvis native format.

Usage:
    python tools/skill_translator.py clone-and-translate
    python tools/skill_translator.py translate <path-to-repo>
    python tools/skill_translator.py list <path-to-repo>
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPOS = [
    ("open-jarvis/openjarvis", "https://github.com/open-jarvis/openjarvis.git"),
    ("NousResearch/hermes-agent", "https://github.com/NousResearch/hermes-agent.git"),
    ("VoltAgent/awesome-openclaw-skills", "https://github.com/VoltAgent/awesome-openclaw-skills.git"),
]

CLAUDE_SKILLS_DIR = Path.home() / ".claude" / "skills"
JARVIS_SKILLS_DIR = Path(__file__).resolve().parent.parent / "data" / "skills"

# Fields that exist in agentskills.io but not in Claude Code — drop them
DROP_FIELDS = {"compatibility", "allowed-tools"}
# Fields to pass through as-is
PASSTHROUGH = {"name", "description", "license", "metadata"}


def parse_agentskills_md(text: str) -> tuple[dict, str]:
    """Parse a SKILL.md with YAML frontmatter into (frontmatter_dict, body)."""
    if not text.startswith("---"):
        return {}, text

    end = text.find("---", 3)
    if end == -1:
        return {}, text

    fm_text = text[3:end].strip()
    body = text[end + 3:].strip()

    fm: dict = {}
    current_key = ""
    current_val_lines: list[str] = []

    def flush():
        nonlocal current_key, current_val_lines
        if current_key:
            val = "\n".join(current_val_lines).strip()
            if current_key == "metadata":
                meta = {}
                for line in current_val_lines:
                    line = line.strip()
                    if ":" in line:
                        k, v = line.split(":", 1)
                        meta[k.strip()] = v.strip()
                fm[current_key] = meta
            else:
                fm[current_key] = val
            current_key = ""
            current_val_lines = []

    for line in fm_text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Top-level key: value
        if re.match(r"^[a-z][a-z0-9_-]*\s*:", line) and not line.startswith("  "):
            flush()
            k, v = line.split(":", 1)
            current_key = k.strip()
            v = v.strip()
            if v and v not in (">", "|", ">-", "|-"):
                current_val_lines = [v]
            else:
                current_val_lines = []
        else:
            current_val_lines.append(line)

    flush()
    return fm, body


def parse_jarvis_native_md(text: str) -> tuple[dict, str]:
    """Parse Jarvis's simpler format (no YAML frontmatter)."""
    meta: dict = {}
    for line in text.split("\n"):
        line_s = line.strip()
        if line_s.startswith("# "):
            meta["name"] = line_s[2:].strip()
        elif line_s.lower().startswith("trigger:"):
            meta["triggers"] = [t.strip() for t in line_s.split(":", 1)[1].split(",")]
        elif line_s.lower().startswith("description:"):
            meta["description"] = line_s.split(":", 1)[1].strip()
        elif line_s.lower().startswith("auto:"):
            meta["auto"] = line_s.split(":", 1)[1].strip()
    return meta, text


def to_claude_code(fm: dict, body: str) -> str:
    """Convert parsed agentskills.io frontmatter + body → Claude Code SKILL.md."""
    lines = ["---"]
    if "name" in fm:
        lines.append(f"name: {fm['name']}")
    if "description" in fm:
        desc = fm["description"]
        if "\n" in desc:
            lines.append("description: >")
            for dl in desc.split("\n"):
                lines.append(f"  {dl.strip()}")
        else:
            lines.append(f'description: "{desc}"')
    if "license" in fm:
        lines.append(f"license: {fm['license']}")
    if "metadata" in fm and isinstance(fm["metadata"], dict):
        lines.append("metadata:")
        for k, v in fm["metadata"].items():
            lines.append(f"  {k}: {v}")
    lines.append("---")
    lines.append("")
    lines.append(body)
    return "\n".join(lines)


def to_jarvis_native(fm: dict, body: str) -> str:
    """Convert parsed agentskills.io frontmatter + body → Jarvis native SKILL.md."""
    name = fm.get("name", "unnamed")
    desc = fm.get("description", "").replace("\n", " ").strip()

    # Extract trigger keywords from name and description
    words = set(re.findall(r"[a-z]{3,}", f"{name} {desc}".lower()))
    stop = {"the", "and", "for", "that", "this", "with", "from", "are", "was", "has",
            "use", "when", "can", "not", "also", "any", "its", "your", "you", "all"}
    triggers = sorted(words - stop)[:8]

    lines = [
        f"# {name.replace('-', ' ').title()}",
        f"Description: {desc[:200]}",
        f"Trigger: {', '.join(triggers)}",
        "Auto: false",
        "",
        body,
    ]
    return "\n".join(lines)


def safe_dirname(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", name.lower())[:48]


def find_skills(repo_path: Path) -> list[Path]:
    """Find all SKILL.md files in a repo."""
    return sorted(repo_path.rglob("SKILL.md"))


def clone_repo(url: str, dest: Path) -> bool:
    """Shallow clone a repo."""
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", "--single-branch", url, str(dest)],
            check=True, capture_output=True, text=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        print(f"  Failed to clone {url}: {e.stderr[:200]}", file=sys.stderr)
        return False


def translate_and_install(skill_md: Path, source_repo: str, dry_run: bool = False) -> dict:
    """Translate one SKILL.md and install to both targets."""
    text = skill_md.read_text(encoding="utf-8", errors="replace")

    # Detect format
    if text.strip().startswith("---"):
        fm, body = parse_agentskills_md(text)
        fmt = "agentskills.io"
    else:
        fm, body = parse_jarvis_native_md(text)
        fmt = "jarvis-native"

    name = fm.get("name", skill_md.parent.name)
    dirname = safe_dirname(name)

    result = {"name": name, "source": str(skill_md), "format": fmt, "installed": []}

    if not fm.get("description") and not body.strip():
        result["skipped"] = "no description or body"
        return result

    # Claude Code output
    claude_dir = CLAUDE_SKILLS_DIR / dirname
    claude_file = claude_dir / "SKILL.md"
    if not dry_run:
        claude_dir.mkdir(parents=True, exist_ok=True)
        claude_file.write_text(to_claude_code(fm, body), encoding="utf-8")
        # Copy references/ and scripts/ if they exist
        for subdir in ("references", "scripts", "assets", "templates"):
            src = skill_md.parent / subdir
            if src.is_dir():
                dst = claude_dir / subdir
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
    result["installed"].append(f"claude: {claude_dir}")

    # Jarvis native output
    jarvis_dir = JARVIS_SKILLS_DIR / dirname
    jarvis_file = jarvis_dir / "SKILL.md"
    if not dry_run:
        jarvis_dir.mkdir(parents=True, exist_ok=True)
        jarvis_file.write_text(to_jarvis_native(fm, body), encoding="utf-8")
    result["installed"].append(f"jarvis: {jarvis_dir}")

    return result


def cmd_list(args):
    repo_path = Path(args.path)
    skills = find_skills(repo_path)
    print(f"Found {len(skills)} SKILL.md files in {repo_path}:")
    for s in skills:
        rel = s.relative_to(repo_path)
        text = s.read_text(encoding="utf-8", errors="replace")
        fm, _ = (parse_agentskills_md(text) if text.strip().startswith("---") else parse_jarvis_native_md(text))
        name = fm.get("name", s.parent.name)
        desc = fm.get("description", "")[:80]
        print(f"  {rel}  ->  {name}: {desc}")


def cmd_translate(args):
    repo_path = Path(args.path)
    skills = find_skills(repo_path)
    print(f"Translating {len(skills)} skills from {repo_path}...")
    for s in skills:
        result = translate_and_install(s, str(repo_path), dry_run=args.dry_run)
        status = "SKIP" if "skipped" in result else "OK"
        print(f"  [{status}] {result['name']} ({result['format']})")
        if "skipped" in result:
            print(f"       reason: {result['skipped']}")
        for loc in result.get("installed", []):
            print(f"       -> {loc}")


def cmd_clone_and_translate(args):
    with tempfile.TemporaryDirectory(prefix="skill_translate_") as tmp:
        tmp_path = Path(tmp)
        for repo_name, url in REPOS:
            safe = repo_name.replace("/", "_")
            dest = tmp_path / safe
            print(f"\nCloning {repo_name}...")
            if not clone_repo(url, dest):
                continue
            skills = find_skills(dest)
            print(f"  Found {len(skills)} SKILL.md files")
            for s in skills:
                result = translate_and_install(s, repo_name, dry_run=args.dry_run)
                status = "SKIP" if "skipped" in result else "OK"
                print(f"  [{status}] {result['name']} ({result['format']})")
                for loc in result.get("installed", []):
                    print(f"       -> {loc}")
    print("\nDone.")


def main():
    parser = argparse.ArgumentParser(description="Translate agentskills.io skills → Claude Code + Jarvis format")
    sub = parser.add_subparsers(dest="command")

    p_cat = sub.add_parser("clone-and-translate", help="Clone all repos and translate")
    p_cat.add_argument("--dry-run", action="store_true", help="Don't write files")

    p_tr = sub.add_parser("translate", help="Translate skills from a local repo")
    p_tr.add_argument("path", help="Path to repo")
    p_tr.add_argument("--dry-run", action="store_true", help="Don't write files")

    p_ls = sub.add_parser("list", help="List skills in a repo")
    p_ls.add_argument("path", help="Path to repo")

    args = parser.parse_args()
    if args.command == "clone-and-translate":
        cmd_clone_and_translate(args)
    elif args.command == "translate":
        cmd_translate(args)
    elif args.command == "list":
        cmd_list(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
