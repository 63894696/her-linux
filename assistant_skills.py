from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

SKILLS_DIR = Path.home() / ".local" / "share" / "assistant" / "skills"
CANDIDATES_DIR = SKILLS_DIR / "candidates"
INDEX_FILE = SKILLS_DIR / "index.json"


def _ensure_dir() -> Path:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    CANDIDATES_DIR.mkdir(parents=True, exist_ok=True)
    return SKILLS_DIR


def _skill_id(scenario: str) -> str:
    return hashlib.sha256(scenario.strip().encode("utf-8")).hexdigest()[:16]


def _path(skill_id: str, candidate: bool = False) -> Path:
    base = CANDIDATES_DIR if candidate else _ensure_dir()
    return base / f"{skill_id}.md"


def _terms(text: str) -> set[str]:
    return {w.lower() for w in str(text or "").split() if len(w) > 2}


def _triggers_for(scenario: str) -> list[str]:
    stop = {"the", "and", "for", "with", "this", "that", "use", "using"}
    out = []
    for raw in str(scenario or "").split():
        w = raw.strip(".,:;!?()[]{}\"'/\\").lower()
        if len(w) < 3:
            continue
        if any(ch.isdigit() for ch in w):
            continue
        if "/" in w or "\\" in w:
            continue
        if w in stop:
            continue
        if w not in out:
            out.append(w)
    return out[:12]


def _parse_frontmatter(text: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            front, body = parts[1], parts[2]
            for line in front.splitlines():
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip()
                if value.startswith("[") and value.endswith("]"):
                    inner = value[1:-1].strip()
                    value = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]
                elif value.lower() in ("true", "false"):
                    value = value.lower() == "true"
                else:
                    try:
                        value = int(value)
                    except ValueError:
                        pass
                if key:
                    meta[key] = value
    # body sections
    sections: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        if line.startswith("# "):
            current = line[2:].strip().lower()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    meta.setdefault("steps", [])
    if "steps" in sections:
        meta["steps"] = [ln.strip().lstrip("- ").strip()
                         for ln in sections["steps"] if ln.strip()]
    if "pitfalls" in sections:
        meta["pitfalls"] = "\n".join(sections["pitfalls"]).strip()
    if "verify" in sections:
        meta["verify"] = "\n".join(sections["verify"]).strip()
    meta.setdefault("scenario", str(meta.get("scenario", "") or ""))
    meta.setdefault("name", str(meta.get("name", "") or meta.get("scenario", "") or meta.get("id", "")))
    meta.setdefault("triggers", _triggers_for(meta["scenario"]))
    meta.setdefault("tools", [])
    meta.setdefault("version", 1)
    meta.setdefault("usage", 0)
    meta.setdefault("passed", False)
    return meta


def _dump_markdown(card: dict[str, Any]) -> str:
    front = ["---"]
    for key in ("id", "name", "scenario", "triggers", "tools", "version", "usage",
                "last_result", "last_note", "passed", "last_updated", "created"):
        value = card.get(key)
        if isinstance(value, list):
            front.append(f"{key}: [{', '.join(str(v) for v in value)}]")
        elif isinstance(value, bool):
            front.append(f"{key}: {'true' if value else 'false'}")
        else:
            front.append(f"{key}: {value}")
    front.append("---")
    body = ["", "# Steps"]
    for step in (card.get("steps") or []):
        body.append(f"- {step}")
    body += ["", "# Pitfalls", str(card.get("pitfalls", "") or "")]
    body += ["", "# Verify", str(card.get("verify", "") or "")]
    return "\n".join(front + body) + "\n"


def _migrate_json(directory: Path) -> None:
    for p in directory.glob("*.json"):
        if p.name == "index.json":
            continue
        try:
            with p.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                continue
            card = data
            card.setdefault("id", p.stem)
            target = directory / f"{card['id']}.md"
            if not target.exists():
                target.write_text(_dump_markdown(card), encoding="utf-8")
            p.unlink()
        except (OSError, json.JSONDecodeError, KeyError):
            continue


def _read_cards(directory: Path) -> list[dict[str, Any]]:
    _ensure_dir()
    _migrate_json(directory)
    out: list[dict[str, Any]] = []
    try:
        for p in directory.glob("*.md"):
            try:
                meta = _parse_frontmatter(p.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and meta.get("id"):
                    meta.setdefault("path", str(p))
                    out.append(meta)
            except OSError:
                continue
    except OSError:
        pass
    return out


def load_skills() -> list[dict[str, Any]]:
    return _read_cards(SKILLS_DIR)


def load_candidates() -> list[dict[str, Any]]:
    return _read_cards(CANDIDATES_DIR)


def _write_card(card: dict[str, Any], candidate: bool = False) -> None:
    _ensure_dir()
    directory = CANDIDATES_DIR if candidate else SKILLS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{card['id']}.md").write_text(
        _dump_markdown(card), encoding="utf-8")


def rebuild_index() -> None:
    _ensure_dir()
    index: dict[str, list[str]] = {}
    for skill in load_skills():
        for trigger in (skill.get("triggers") or []):
            index.setdefault(str(trigger).lower(), []).append(str(skill.get("id")))
    try:
        INDEX_FILE.write_text(json.dumps(index, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    except OSError:
        pass


def _normalize_name(name: str) -> str:
    s = str(name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def _jaccard(a: list, b: list) -> float:
    sa, sb = set(a or []), set(b or [])
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _write_skill(path, meta: dict, body: str) -> None:
    lines = ["---"]
    for key in ("id", "name", "scenario", "triggers", "tools", "version", "usage", "last_result", "last_note", "passed", "preconditions", "last_used", "last_updated", "created"):
        if key in meta:
            val = meta[key]
            if isinstance(val, list):
                lines.append(f"{key}: [{', '.join(str(x) for x in val)}]")
            elif isinstance(val, bool):
                lines.append(f"{key}: {'true' if val else 'false'}")
            else:
                lines.append(f"{key}: {val}")
    lines.append("---")
    lines.append("")
    lines.append(body.strip())
    lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def _has_steps(card: dict[str, Any]) -> bool:
    steps = card.get("steps") or []
    if isinstance(steps, str):
        steps = [steps]
    return any(str(s).strip() for s in steps)


def _merge_in(skill_ids: list[str], candidate: bool = False) -> str | None:
    loader = load_candidates if candidate else load_skills
    directory = CANDIDATES_DIR if candidate else SKILLS_DIR
    skills = {s["id"]: s for s in loader()}
    picked = [skills[i] for i in skill_ids if i in skills]
    if len(picked) < 2:
        return None
    bodies = []
    for s in picked:
        try:
            text = Path(s["path"]).read_text(encoding="utf-8")
            parts = text.split("---", 2)
            body = parts[2] if len(parts) >= 3 else text
            bodies.append(body.strip())
        except OSError:
            bodies.append("")
    triggers = []
    for s in picked:
        for t in s.get("triggers", []):
            if t not in triggers:
                triggers.append(t)
    tools = []
    for s in picked:
        for t in s.get("tools", []):
            if t not in tools:
                tools.append(t)
    passed_picked = [s for s in picked if s.get("passed")]
    last_picked = passed_picked[-1] if passed_picked else picked[-1]
    new_id = picked[0]["id"]
    new_meta = {
        "id": new_id,
        "name": picked[0].get("name") or picked[0].get("scenario") or new_id,
        "scenario": picked[0].get("scenario") or picked[0].get("name") or new_id,
        "triggers": triggers,
        "tools": tools,
        "version": max((int(s.get("version", 1) or 1) for s in picked), default=1),
        "usage": sum(int(s.get("usage", 0) or 0) for s in picked),
        "last_result": last_picked.get("last_result", ""),
        "passed": all(bool(s.get("passed")) for s in picked),
    }
    body = "\n\n".join(b for b in bodies if b)
    target = directory / f"{new_id}.md"
    _write_skill(target, new_meta, body)
    for s in picked[1:]:
        try:
            p = Path(s["path"])
            if p != target:
                p.unlink(missing_ok=True)
        except OSError:
            pass
    if not candidate:
        rebuild_index()
    return new_id


def merge_skills(skill_ids: list[str]) -> str | None:
    return _merge_in(skill_ids, candidate=False)


def _dedupe_dir(candidate: bool) -> list[str]:
    loader = load_candidates if candidate else load_skills
    merged_ids: list[str] = []
    skills = loader()
    groups: dict[str, list[str]] = {}
    for s in skills:
        key = _normalize_name(s.get("name") or s["id"])
        if not key:
            continue
        groups.setdefault(key, []).append(s["id"])
    for ids in groups.values():
        if len(ids) > 1:
            new_id = _merge_in(ids, candidate=candidate)
            if new_id:
                merged_ids.append(new_id)
    restarted = True
    while restarted:
        restarted = False
        skills = loader()
        for i in range(len(skills)):
            for j in range(i + 1, len(skills)):
                a, b = skills[i], skills[j]
                if _jaccard(a.get("triggers", []), b.get("triggers", [])) < 0.6:
                    continue
                ta, tb = set(a.get("tools") or []), set(b.get("tools") or [])
                if ta and tb and not (ta & tb):
                    continue
                new_id = _merge_in([a["id"], b["id"]], candidate=candidate)
                if new_id:
                    merged_ids.append(new_id)
                    restarted = True
                    break
            if restarted:
                break
    return merged_ids


def dedupe_skills() -> list[str]:
    return _dedupe_dir(False) + _dedupe_dir(True)


def load_index() -> dict[str, list[str]]:
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def find_skills(goal: str, limit: int = 3) -> list[dict[str, Any]]:
    terms = _terms(goal)
    skills = load_skills()
    index = load_index()
    if index and terms:
        ids = set()
        for term in terms:
            for sid in index.get(term, []):
                ids.add(sid)
        if ids:
            skills = [s for s in skills if str(s.get("id")) in ids]
    scored = []
    for skill in skills:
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
    for skill in chosen:
        try:
            skill["usage"] = int(skill.get("usage", 0)) + 1
            skill["last_used"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _write_card(skill)
        except OSError:
            pass
    rebuild_index()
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
    existing = {}
    candidate_path = _path(sid, candidate=True)
    formal_path = _path(sid)
    try:
        if candidate_path.exists():
            existing = _parse_frontmatter(candidate_path.read_text(encoding="utf-8"))
        elif formal_path.exists():
            existing = _parse_frontmatter(formal_path.read_text(encoding="utf-8"))
    except OSError:
        existing = {}

    passed = str(status or "").strip().lower() == "done"
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    step_list = [str(h)[:200] for h in (history or [])[-12:]]
    card = {
        "id": sid,
        "name": existing.get("name") or scenario,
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
        "passed": bool(passed),
        "last_updated": now,
        "created": existing.get("created", now),
        "step_count": int(steps or 0),
    }
    # Candidate review gate: new/updated skills go to candidates first.
    _write_card(card, candidate=True)


def approve_skill(candidate_id: str) -> bool:
    src = _path(candidate_id, candidate=True)
    if not src.exists():
        return False
    try:
        card = _parse_frontmatter(src.read_text(encoding="utf-8"))
    except OSError:
        return False
    if not isinstance(card, dict) or not card.get("id"):
        return False
    if not card.get("passed") or not _has_steps(card):
        return False
    card["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_card(card, candidate=False)
    try:
        src.unlink()
    except OSError:
        pass
    dedupe_skills()
    rebuild_index()
    return True


def reject_skill(candidate_id: str) -> bool:
    src = _path(candidate_id, candidate=True)
    try:
        if src.exists():
            src.unlink()
            return True
    except OSError:
        pass
    return False


def set_formal_skill_passed(skill_id: str, passed: bool) -> bool:
    """Set the passed flag on a formal skill card."""
    path = _path(skill_id, candidate=False)
    if not path.exists():
        return False
    try:
        card = _parse_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return False
    if not isinstance(card, dict) or not card.get("id"):
        return False
    if passed and not _has_steps(card):
        return False
    card["passed"] = bool(passed)
    card["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_card(card, candidate=False)
    rebuild_index()
    return True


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