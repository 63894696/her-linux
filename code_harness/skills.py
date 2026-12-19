from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any


def _store_path() -> Path:
    path = Path.home() / ".config" / "prisiragent" / "code_harness_skills.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_skills() -> list[dict[str, Any]]:
    try:
        with _store_path().open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_skill(entry: dict[str, Any]) -> None:
    skills = load_skills()
    key = str(entry.get("prompt_hash") or "")
    if key and any(s.get("prompt_hash") == key for s in skills):
        return
    skills.append(entry)
    skills = skills[-50:]
    with _store_path().open("w", encoding="utf-8") as fh:
        json.dump(skills, fh, ensure_ascii=False, indent=2)


def skill_hint(prompt: str, limit: int = 3) -> str:
    if not prompt.strip():
        return ""
    terms = {w.lower() for w in prompt.split() if len(w) > 3}
    matches = []
    for skill in reversed(load_skills()):
        if not skill.get("passed"):
            continue
        text = " ".join(str(skill.get(k, "")) for k in ("prompt", "tools", "files"))
        score = sum(1 for t in terms if t in text.lower())
        if score:
            matches.append((score, skill))
    matches.sort(reverse=True)
    chosen = [s for _, s in matches[:limit]]
    if not chosen:
        return ""
    lines = ["Reusable skills from previous successful runs:"]
    for skill in chosen:
        lines.append("- " + str(skill.get("summary") or skill.get("prompt", ""))[:240])
    return "\n".join(lines)


def ingest_resource(title: str, content: str) -> None:
    """Store an external resource as a reusable skill (Resource2Skill-lite)."""
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "prompt": title[:500],
        "prompt_hash": hashlib.sha256(title.encode("utf-8")).hexdigest()[:16],
        "passed": True,
        "files": [],
        "tools": [],
        "summary": content[:1000],
        "failure": "",
        "kind": "resource",
    }
    save_skill(entry)


def record_run(prompt: str, passed: bool, touched_files: list[str],
               tool_sequence: list[str], summary: str = "",
               failure: str = "") -> None:
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "prompt": prompt[:500],
        "prompt_hash": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
        "passed": bool(passed),
        "files": touched_files[:20],
        "tools": tool_sequence[:40],
        "summary": (summary or "")[:500],
        "failure": (failure or "")[:1000],
    }
    save_skill(entry)


def failure_hint(prompt: str, limit: int = 3) -> str:
    terms = {w.lower() for w in prompt.split() if len(w) > 3}
    matches = []
    for skill in reversed(load_skills()):
        if skill.get("passed"):
            continue
        text = " ".join(str(skill.get(k, "")) for k in ("prompt", "failure"))
        score = sum(1 for t in terms if t in text.lower())
        if score or not terms:
            matches.append((score, skill))
    matches.sort(reverse=True)
    chosen = [s for _, s in matches[:limit]]
    if not chosen:
        return ""
    lines = ["Previous failure lessons:"]
    for skill in chosen:
        lesson = str(skill.get("failure") or "")[:240]
        if lesson:
            lines.append("- " + lesson)
    return "\n".join(lines) if len(lines) > 1 else ""
