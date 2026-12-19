"""End-to-end-ish tests for her task branch and skill-card reuse."""
from __future__ import annotations

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


CMD_PLAN = {
    "mode": "command",
    "reason": "稳定完成",
    "commands": ["echo hi > /tmp/her_ok"],
    "checks": ["test -f /tmp/her_ok"],
    "summary": "命令完成",
}


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_skill_hint_injected_into_task_history(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(CMD_PLAN, ensure_ascii=False),
    )

    def fake_ssh(script, timeout=30, connect_timeout=10):
        if script.strip() == "test -e /tmp/her_ok":
            return _result(1)
        raise AssertionError("dry-run must not execute commands")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)

    import assistant_skills as a
    monkeypatch.setattr(a, "skill_hint", lambda goal: "SKILL_REUSE_HINT")

    out = vo.t_her_computer_task("dry run task", 4, dry_run=True)
    assert "预演结果" in out
    hist = getattr(vo, "_HER_LAST_TASK_HISTORY", [])
    assert any("SKILL_REUSE_HINT" in str(x) for x in hist)