from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def test_memory_nudge_empty_or_no_memories(monkeypatch):
    monkeypatch.setattr(vo, "load_memories", lambda: [])
    assert vo._her_memory_nudge("") == ""
    assert vo._her_memory_nudge("hello") == ""

    monkeypatch.setattr(vo, "load_memories", lambda: [
        {"id": "1", "category": "projects", "summary": "her desktop",
         "detail": "ssh", "last_used_at": 0, "use_count": 0,
         "created_at": 0}])
    # unrelated text yields no hit
    assert vo._her_memory_nudge("zzzz") == ""


def test_memory_nudge_returns_matching_memory(monkeypatch):
    monkeypatch.setattr(vo, "load_memories", lambda: [
        {"id": "1", "category": "projects", "summary": "her desktop",
         "detail": "ssh", "last_used_at": 0, "use_count": 0,
         "created_at": 0}])
    out = vo._her_memory_nudge("her")
    assert "相关记忆提示" in out
    assert "her desktop" in out


def test_memory_nudge_respects_limit(monkeypatch):
    items = [{"id": str(i), "category": "projects",
              "summary": f"item {i}", "detail": "", "last_used_at": 0,
              "use_count": 0, "created_at": 0} for i in range(10)]
    monkeypatch.setattr(vo, "load_memories", lambda: items)
    monkeypatch.setattr(vo, "load_assistant_profile", lambda: "")
    out = vo._her_memory_nudge("item", limit=2)
    assert out.count("- 项目：") == 2

def test_memory_nudge_recalls_history(monkeypatch):
    monkeypatch.setattr(vo, "load_memories", lambda: [
        {"id": "1", "category": "projects", "summary": "her desktop",
         "detail": "ssh", "last_used_at": 0, "use_count": 0,
         "created_at": 0}])
    monkeypatch.setattr(vo, "load_conversation_turns", lambda: [
        {"role": "user", "content": "her desktop setup", "ts": 0}])
    out = vo._her_memory_nudge("her")
    assert "历史用户" in out
