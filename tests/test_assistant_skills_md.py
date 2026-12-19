"""Focused tests for Markdown skill-card flow."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import assistant_skills as a


def test_record_creates_candidate_md(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    a.record_task_skill("创建文本文件并写入 hello", "done", 1, "ok", ["write_file"])
    cands = a.load_candidates()
    assert len(cands) == 1
    assert cands[0]["passed"] is True
    # frontmatter file exists
    md = (tmp_path / "skills" / "candidates" / f"{cands[0]['id']}.md")
    assert md.exists()
    text = md.read_text(encoding="utf-8")
    assert text.startswith("---")
    # triggers should not contain path-like tokens
    for t in cands[0].get("triggers", []):
        assert "/" not in t
        assert not any(ch.isdigit() for ch in t)


def test_approve_moves_to_formal(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    a.record_task_skill("创建文本文件并写入 hello", "done", 1, "ok", ["write_file"])
    cid = a.load_candidates()[0]["id"]
    assert a.approve_skill(cid) is True
    assert len(a.load_candidates()) == 0
    assert len(a.load_skills()) == 1
    hint = a.skill_hint("创建文本文件")
    assert "可复用技能卡" in hint


def test_reject_removes_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    a._ensure_dir()
    a.record_task_skill("创建文本文件并写入 hello", "done", 1, "ok", ["write_file"])
    cid = a.load_candidates()[0]["id"]
    assert a.reject_skill(cid) is True
    assert len(a.load_candidates()) == 0