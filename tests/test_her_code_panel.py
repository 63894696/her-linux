"""代码面板总线状态的针对性测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _reset_panel():
    with vo.BUS_LOCK:
        vo.BUS["codePanel"] = None


def test_code_panel_helper_roundtrip():
    _reset_panel()
    vo._her_code_panel_set("/tmp/a.py", "print(1)", [{"old": "x", "new": "y"}], "edit")
    panel = vo._her_code_panel_get()
    assert isinstance(panel, dict)
    assert panel["path"] == "/tmp/a.py"
    assert panel["mode"] == "edit"
    assert panel["diff"] == [{"old": "x", "new": "y"}]
    snap = vo.bus_snapshot()
    assert snap["codePanel"]["path"] == "/tmp/a.py"


def test_code_panel_empty_default():
    _reset_panel()
    snap = vo.bus_snapshot()
    assert snap["codePanel"] is None


def test_edit_file_sets_code_panel(tmp_path):
    _reset_panel()
    path = tmp_path / "e.txt"
    path.write_text("a\nb\n", encoding="utf-8")
    import json
    out = vo.t_edit_file(str(path), json.dumps([{"old": "b", "new": "B"}]))
    assert "已编辑 1 处" in out
    panel = vo._her_code_panel_get()
    assert panel is not None
    assert panel["path"] == str(path)
    assert panel["mode"] == "edit"
    assert panel["diff"][0]["old"] == "b"
    assert panel["diff"][0]["old_line"] == 2
    assert panel["diff"][0]["new_line"] == 2


def test_edit_file_real_line_numbers(tmp_path):
    _reset_panel()
    path = tmp_path / "multi.txt"
    path.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    import json
    edits = json.dumps([
        {"old": "two\nthree", "new": "TWO\nTHREE\nEXTRA"},
        {"old": "four", "new": "FOUR"},
    ])
    out = vo.t_edit_file(str(path), edits)
    assert "已编辑 2 处" in out
    panel = vo._her_code_panel_get()
    d0, d1 = panel["diff"]
    assert d0["old_line"] == 2 and d0["new_line"] == 2
    assert d1["old_line"] == 4 and d1["new_line"] == 5


def test_edit_file_all_occurrences_line_number_offset(tmp_path):
    _reset_panel()
    path = tmp_path / "all.txt"
    path.write_text("foo\nmid\nbar\nbaz\nfoo\n", encoding="utf-8")
    import json
    edits = json.dumps([
        {"old": "foo", "new": "foo\nX", "all": True},
        {"old": "mid", "new": "MID\nMORE"},
    ])
    out = vo.t_edit_file(str(path), edits)
    assert "已编辑 2 处" in out
    panel = vo._her_code_panel_get()
    d0, d1 = panel["diff"]
    assert d0["occurrences"] == 2
    assert d0["old_line"] == 1 and d0["new_line"] == 1
    assert d1["old_line"] == 2 and d1["new_line"] == 3
    assert path.read_text(encoding="utf-8") == "foo\nX\nMID\nMORE\nbar\nbaz\nfoo\nX\n"


def test_read_file_sets_code_panel(tmp_path):
    _reset_panel()
    path = tmp_path / "r.txt"
    path.write_text("hello", encoding="utf-8")
    out = vo.t_read_file(str(path))
    assert out == "hello"
    panel = vo._her_code_panel_get()
    assert panel is not None
    assert panel["path"] == str(path)
    assert panel["mode"] == "read"
    assert "hello" in panel["content"]


def test_index_patch_is_idempotent(tmp_path):
    from code_panel_ui_patch import patch_index

    path = tmp_path / "index.html"
    path.write_text("<html><body><div id=\"root\"></div></body></html>", encoding="utf-8")
    assert patch_index(str(path)) is True
    once = path.read_text(encoding="utf-8")
    assert once.count("her-code-panel-injected") == 2
    assert once.count("id=\"her-code-panel\"") == 1
    assert "/os1/events" in once
    assert "WebSocket" in once
    assert "fetch('/os1/state'" not in once
    assert "id=\"her-code-panel-open\"" in once
    assert "bottom:224px" in once and "right:64px" in once
    assert "diff-line" in once and "diff-no" in once
    assert "old_line" in once and "new_line" in once
    assert "slice(0,200)" not in once
    assert patch_index(str(path)) is False
    assert path.read_text(encoding="utf-8") == once