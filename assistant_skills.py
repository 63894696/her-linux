from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

SKILLS_DIR = Path.home() / ".local" / "share" / "assistant" / "skills"


def _ensure_dir() -> Path:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    return SKILLS_DIR


def _skill_id(scenario: str) -> str:
    return hashlib.sha256(scenario.strip().encode("utf-8")).hexdigest()[:16]


def _path(skill_id: str) -> Path:
    return _ensure_dir() / f"{skill_id}.json"


def load_skills() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        for p in _ensure_dir().glob("*.json"):
            try:
                with p.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    out.append(data)
            except (OSError, json.JSONDecodeError):
                continue
    except OSError:
        pass
    return out


def _terms(text: str) -> set[str]:
    return {w.lower() for w in str(text or "").split() if len(w) > 2}


def _triggers_for(scenario: str) -> list[str]:
    words = [w.strip(".,:;!?()[]{}\"'").lower()
             for w in str(scenario or "").split()]
    return [w for w in words if len(w) > 2][:12]


def find_skills(goal: str, limit: int = 3) -> list[dict[str, Any]]:
    terms = _terms(goal)
    scored = []
    for skill in load_skills():
        if not skill.get("passed"):
            continue
        triggers = [str(t).lower() for t in (skill.get("triggers") or [])]
        text = " ".join(str(skill.get(k, "")) for k in ("scenario", "steps", "pitfalls", "verify"))
        score = sum(2 for t in terms if t in triggers)
        score += sum(1 for t in terms if t in text.lower())
        if score or not terms:
            scored.append((score, skill))
    scored.sort(reverse=True)
    return [s for _, s in scored[:limit]]


def skill_hint(goal: str, limit: int = 3) -> str:
    chosen = find_skills(goal, limit)
    if not chosen:
        return ""
    # bump usage for chosen
    for skill in chosen:
        try:
            skill["usage"] = int(skill.get("usage", 0)) + 1
            skill["last_used"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _path(str(skill.get("id", ""))).write_text(
                json.dumps(skill, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    lines = ["可复用技能卡："]
    for skill in chosen:
        lines.append("- " + str(skill.get("scenario", ""))[:120])
        steps = skill.get("steps") or []
        if isinstance(steps, list) and steps:
            lines.append("  步骤：" + " -> ".join(str(s)[:80] for s in steps[:5]))
        pitfalls = skill.get("pitfalls")
        if pitfalls:
            lines.append("  踩坑：" + str(pitfalls)[:160])
    return "\n".join(lines)


def record_task_skill(goal: str, status: str, steps: int = 0,
                     note: str = "", history: list[str] | None = None) -> None:
    scenario = str(goal or "").strip()[:200]
    if not scenario:
        return
    sid = _skill_id(scenario)
    p = _path(sid)
    existing = {}
    try:
        if p.exists():
            with p.open("r", encoding="utf-8") as fh:
                existing = json.load(fh)
            if not isinstance(existing, dict):
                existing = {}
    except (OSError, json.JSONDecodeError):
        existing = {}

    passed = str(status or "").strip().lower() == "done"
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    step_list = []
    if history:
        step_list = [str(h)[:200] for h in history[-12:]]
    card = {
        "id": sid,
        "scenario": scenario,
        "triggers": existing.get("triggers") or _triggers_for(scenario),
        "tools": existing.get("tools", []),
        "version": int(existing.get("version", 1)),
        "preconditions": existing.get("preconditions", ""),
        "steps": step_list if step_list else existing.get("steps", []),
        "pitfalls": (note[:500] if not passed else existing.get("pitfalls", "")),
        "verify": existing.get("verify", ""),
        "usage": int(existing.get("usage", 0)),
        "last_result": str(status or "")[:80],
        "last_note": str(note or "")[:500],
        "passed": bool(passed if "passed" not in existing else (existing.get("passed") or passed)),
        "last_updated": now,
        "created": existing.get("created", now),
        "step_count": int(steps or 0),
    }
    # keep passed true once any success
    if passed:
        card["passed"] = True
    try:
        with p.open("w", encoding="utf-8") as fh:
            json.dump(card, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def failure_hint(goal: str, limit: int = 3) -> str:
    terms = _terms(goal)
    matches = []
    for skill in load_skills():
        if skill.get("passed"):
            continue
        text = str(skill.get("scenario", "")) + " " + str(skill.get("last_note", ""))
        score = sum(1 for t in terms if t in text.lower())
        if score or not terms:
            matches.append((score, skill))
    matches.sort(reverse=True)
    chosen = [s for _, s in matches[:limit]]
    if not chosen:
        return ""
    lines = ["历史失败教训："]
    for skill in chosen:
        lesson = str(skill.get("last_note") or "")[:240]
        if lesson:
            lines.append("- " + lesson)
    return "\n".join(lines) if len(lines) > 1 else ""
