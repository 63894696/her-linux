"""her_computer_task 命令分支的聚焦回归测试。"""
from __future__ import annotations

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout,
                               stderr=stderr)


def _vision_done(prompt, image_path):
    if "验收员" in prompt:
        return json.dumps(
            {"done": True, "observation": "ok", "summary": "视觉完成"},
            ensure_ascii=False,
        )
    return json.dumps(
        {"observation": "obs", "plan": "done", "action": "done", "summary": "done"},
        ensure_ascii=False,
    )
