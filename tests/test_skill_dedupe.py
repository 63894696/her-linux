"""Focused tests for skill deduplication and merging."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import assistant_skills as a


def _write_skill(path, name, triggers, tools):
    a._ensure_dir()
    sid = path.stem
    lines = [
        "---",
        f"id: {sid}",
        f"name: {name}",
        "triggers: [" + ", ".join(triggers) + "]",
        "tools: [" + ", ".join(tools) + "]",
        "version: 1",
        "usage: 1",
        "passed: true",
        "---",
        "",
        "body",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def test_dedupe_merges_same_name(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    _write_skill(tmp_path / "skills" / "a.md", "write file", ["write", "file"], ["write_file"])
    _write_skill(tmp_path / "skills" / "b.md", "write file", ["save", "text"], ["write_file"])
    merged = a.dedupe_skills()
    assert len(a.load_skills()) == 1
    assert len(merged) >= 1

def test_dedupe_merges_empty_tools_and_all_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    _write_skill(tmp_path / "skills" / "a.md", "bench", ["bench"], [])
    _write_skill(tmp_path / "skills" / "b.md", "other", ["bench"], [])
    merged = a.dedupe_skills()
    assert len(a.load_skills()) == 1
    assert len(merged) >= 1

def test_dedupe_does_not_group_chinese_scenarios(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    a.record_task_skill("失败回滚", "not_done", 1, "失败", ["step1"])
    a.record_task_skill("清理测试", "done", 1, "ok", ["step2"])
    a.dedupe_skills()
    assert len(a.load_candidates()) == 2
