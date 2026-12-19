"""her 确认倒计时与隐私单应用截屏聚焦测试。"""
from __future__ import annotations

import base64
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout,
                               stderr=stderr)


def test_confirm_expired_cancels_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))

    vo._her_memory_save({
        "pending_confirm": {
            "goal": "g",
            "plan": {},
            "reason": "敏感命令 rm",
            "remaining": 4,
            "expires_at": 0.0,
            "countdown": 60,
        }
    })

    out = vo.t_her_computer_confirm(True)

    assert "已过期" in out
    assert vo._her_memory_load().get("pending_confirm") is None
