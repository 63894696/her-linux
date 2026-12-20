from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

import voice_orchestrator as vo


def test_normalize_tool_args_maps_aliases():
    args = {"content": "hello", "description": "detail", "kind": "projects"}
    out = vo._normalize_tool_args("remember", args)
    assert out["summary"] == "hello"
    assert out["detail"] == "detail"
    assert out["category"] == "projects"
    assert "content" not in out
    assert "text" not in out
    assert "kind" not in out


def test_normalize_tool_args_keeps_canonical():
    args = {"path": "/tmp/a", "file": "/tmp/b"}
    out = vo._normalize_tool_args("read_file", args)
    assert out["path"] == "/tmp/a"
    assert "file" not in out


def test_scan_tool_failures_counts(tmp_path):
    path = tmp_path / "events.jsonl"
    rows = [
        {"event": "tool_result", "tool": "remember", "ok": True},
        {"event": "tool_result", "tool": "remember", "ok": False},
        {"event": "tool_result", "tool": "run_command", "ok": False},
        {"event": "reply", "text": "hi"},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    out = vo.scan_tool_failures(str(path))
    assert "remember: 成功 1，失败 1" in out
    assert "run_command: 成功 0，失败 1" in out
    assert "失败最多：remember" in out


def test_run_command_blocks_rm():
    assert "拒绝执行" in vo.t_run_command("rm -rf /tmp/x")


def test_delete_file_requires_confirm():
    assert vo.t_delete_file("/tmp/does-not-matter", confirm=False) == "需要 confirm=true 才能删除"