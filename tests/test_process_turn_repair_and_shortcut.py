"""Focused tests for tool-call self-repair retry and skill approval shortcut."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


class _FakeBrain:
    def __init__(self):
        self.calls = 0

    @property
    def supports_tools(self):
        return True

    def chat(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return {"role": "assistant", "content": "",
                    "tool_calls": [{"id": "1",
                                    "function": {"name": "bad_tool",
                                                 "arguments": "{}"}}]}
        return {"role": "assistant", "content": "done"}


def test_tool_call_self_repair_retry(monkeypatch):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)
    brain = _FakeBrain()
    messages = [{"role": "system", "content": "sys"}]
    out = vo.process_turn(brain, messages, "do it", tts=False)
    assert out == "done"
    assert brain.calls == 2


def test_skill_approval_voice_shortcut(monkeypatch):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)
    monkeypatch.setattr(vo, "t_assistant_skill_approve_formal",
                        lambda cid="": "已批准技能卡 x")
    brain = _FakeBrain()
    brain.chat = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("brain should not be called"))
    messages = [{"role": "system", "content": "sys"}]
    out = vo.process_turn(brain, messages, "批准技能卡", tts=False)
    assert out == "已批准技能卡 x"


def test_candidate_skill_approval_voice_shortcut(monkeypatch):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)
    monkeypatch.setattr(vo, "t_assistant_skill_approve",
                        lambda cid="": "已批准候选技能卡 x")
    brain = _FakeBrain()
    brain.chat = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("brain should not be called"))
    messages = [{"role": "system", "content": "sys"}]
    out = vo.process_turn(brain, messages, "批准候选技能", tts=False)
    assert out == "已批准候选技能卡 x"

def test_repeated_tool_failures_do_not_loop(monkeypatch):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)

    class _AlwaysBadBrain:
        def __init__(self):
            self.calls = 0

        @property
        def supports_tools(self):
            return True

        def chat(self, messages, tools):
            self.calls += 1
            if tools:
                return {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "1",
                                        "function": {"name": "bad_tool",
                                                     "arguments": "{}"}}]}
            return {"role": "assistant", "content": "fallback"}

    brain = _AlwaysBadBrain()
    messages = [{"role": "system", "content": "sys"}]
    out = vo.process_turn(brain, messages, "do it", tts=False)
    assert out == "fallback"
    assert brain.calls <= 4

def test_multi_round_tool_loop(monkeypatch):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)
    monkeypatch.setitem(vo.TOOL_RUNNERS, "web_search", lambda query, count=5: "SEARCH OK")
    monkeypatch.setitem(vo.TOOL_RUNNERS, "read_file", lambda path: "FILE OK")

    class _TwoRoundBrain:
        def __init__(self):
            self.calls = 0

        @property
        def supports_tools(self):
            return True

        def chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "1", "function": {
                            "name": "web_search", "arguments": "{\"query\": \"x\"}"}}]}
            if self.calls == 2:
                return {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "2", "function": {
                            "name": "read_file", "arguments": "{\"path\": \"/tmp/x\"}"}}]}
            return {"role": "assistant", "content": "查完了"}

    brain = _TwoRoundBrain()
    messages = [{"role": "system", "content": "sys"}]
    out = vo.process_turn(brain, messages, "查一下", tts=False)
    assert out == "查完了"
    assert brain.calls == 3
    assert len([m for m in messages if m.get("role") == "tool"]) == 2
