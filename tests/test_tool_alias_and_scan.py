from __future__ import annotations

import json
import os
import sys
import tempfile

import pytest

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


def test_cell_to_xy_basic():
    assert vo._cell_to_xy("A1", 1920, 1080) == (50, 50)
    assert vo._cell_to_xy("B3", 1920, 1080) == (150, 250)


def test_cell_to_xy_invalid():
    assert vo._cell_to_xy("", 1920, 1080) is None
    assert vo._cell_to_xy("1A", 1920, 1080) is None


def test_coerce_tool_args_converts_strings():
    out = vo._coerce_tool_args("computer_click", {"x": "5", "y": "6"})
    assert out["x"] == 5 and out["y"] == 6
    out2 = vo._coerce_tool_args("computer_screenshot", {"grid": "true"})
    assert out2["grid"] is True


def test_maximize_window_no_tools(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    vo._maximize_window("Some Window")


def test_her_maximize_window_calls_ssh(monkeypatch):
    calls = []
    monkeypatch.setattr(vo, "_her_desktop_ssh", lambda script, timeout=10: calls.append(script))
    vo._her_maximize_window("App")
    assert calls and "App" in calls[0]


@pytest.mark.skipif(os.name == "nt",
                    reason="Linux xdotool 路径，Windows 走 win_cua 真实点击")
def test_execute_cua_draft_click_smoke(monkeypatch):
    import subprocess as _sp
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _sp.CompletedProcess(
        a[0] if a else [], 0, stdout="", stderr=""))
    out = vo.execute_cua_draft({"kind": "click", "x": 10, "y": 20})
    assert "已点击" in out


@pytest.mark.skipif(os.name == "nt",
                    reason="Linux xdotool/AT-SPI 路径，Windows 走 win_cua")
def test_execute_cua_draft_element_click_smoke(monkeypatch):
    import subprocess as _sp

    def fake_run(cmd, *a, **k):
        joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "search" in joined and "Save" in joined:
            return _sp.CompletedProcess(cmd, 0, stdout="123\n", stderr="")
        if "getwindowgeometry" in joined:
            return _sp.CompletedProcess(
                cmd, 0, stdout="Position: 10,20\nGeometry: 30x40\n",
                stderr="")
        if "getwindowname" in joined:
            return _sp.CompletedProcess(cmd, 0, stdout="Save\n", stderr="")
        return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x in ("xdotool", "xwininfo") else None)
    monkeypatch.setattr(_sp, "run", fake_run)
    out = vo.execute_cua_draft({"kind": "click", "element": "Save"})
    assert "已点击" in out


@pytest.mark.skipif(os.name == "nt", reason="Windows 不检查 xdotool")
def test_execute_cua_draft_requires_xdotool(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    try:
        vo.execute_cua_draft({"kind": "click", "x": 1, "y": 2})
    except RuntimeError as exc:
        assert "xdotool" in str(exc)


def test_arrange_windows_left_right_smoke(monkeypatch):
    import subprocess as _sp

    def fake_run(cmd, *a, **k):
        joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "getdisplaygeometry" in joined:
            return _sp.CompletedProcess(cmd, 0, stdout="1000 800\n", stderr="")
        if "search" in joined:
            return _sp.CompletedProcess(cmd, 0, stdout="1\n2\n", stderr="")
        if "getwindowname" in joined:
            return _sp.CompletedProcess(cmd, 0, stdout="App\n", stderr="")
        return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(_sp, "run", fake_run)
    out = vo.t_arrange_windows("left-right")
    assert "已按" in out


def test_her_computer_arrange_windows_smoke(monkeypatch):
    import subprocess as _sp

    calls = {"n": 0}

    def fake_ssh(script, timeout=30, connect_timeout=10):
        calls["n"] += 1
        if calls["n"] == 1:
            return _sp.CompletedProcess([], 0, stdout=b"1000 800\n", stderr=b"")
        if calls["n"] == 2:
            return _sp.CompletedProcess([], 0, stdout=b"1 Name\n2 Name2\n", stderr=b"")
        return _sp.CompletedProcess([], 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(vo, "_her_permission_allowed", lambda scope: True)
    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    out = vo.t_her_computer_arrange_windows("grid")
    assert "远端桌面" in out


def test_find_element_center_ocr_fallback(monkeypatch):
    monkeypatch.setattr(vo, "_find_window", lambda title: (None, "") if title == "missing" else ("1", "Parent"))
    monkeypatch.setattr(vo, "_window_child_ids", lambda wid: [])
    monkeypatch.setattr(vo, "_ocr_find_element_center", lambda window, element: (10, 20))
    assert vo._find_element_center("Parent", "missing") == (10, 20)


def test_migrate_ui_user_to_ui(tmp_path, monkeypatch):
    monkeypatch.setattr(vo, "RUN_DIR", str(tmp_path))
    ui = tmp_path / "ui"
    user = tmp_path / "ui_user"
    ui.mkdir()
    user.mkdir()
    (ui / "memory.json").write_text(json.dumps([{"id": "m1", "summary": "old"}]))
    (user / "memory.json").write_text(
        json.dumps([{"id": "m2", "summary": "new"}]))
    (user / "note.txt").write_text("hello")
    vo._migrate_ui_user_to_ui()
    merged = json.loads((ui / "memory.json").read_text())
    assert {m["id"] for m in merged} == {"m1", "m2"}
    assert (ui / "note.txt").read_text() == "hello"


@pytest.mark.skipif(os.name == "nt", reason="AT-SPI 是 Linux 辅助技术栈")
def test_execute_cua_draft_atspi_native_click(monkeypatch):
    monkeypatch.setattr(vo, "_atspi_click_native", lambda window, element: True)
    out = vo.execute_cua_draft({"kind": "click", "element": "Save", "window": "Editor"})
    assert "已点击控件" in out


@pytest.mark.skipif(os.name == "nt", reason="AT-SPI 是 Linux 辅助技术栈")
def test_execute_cua_draft_atspi_click_fallback(monkeypatch):
    import subprocess as _sp

    def fake_run(cmd, *a, **k):
        joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "getwindowgeometry" in joined:
            return _sp.CompletedProcess(
                cmd, 0, stdout="Position: 1,2\nGeometry: 3x4\n", stderr="")
        return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(vo, "_atspi_click_native", lambda window, element: False)
    monkeypatch.setattr(vo, "_find_element_center", lambda window, element: (5, 6))
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(_sp, "run", fake_run)
    out = vo.execute_cua_draft({"kind": "click", "element": "Save"})
    assert "已点击" in out


@pytest.mark.skipif(os.name == "nt", reason="AT-SPI 是 Linux 辅助技术栈")
def test_execute_cua_draft_atspi_native_type(monkeypatch):
    monkeypatch.setattr(vo, "_atspi_type_native",
                        lambda window, element, text, replace=False: True)
    out = vo.execute_cua_draft({"kind": "type", "text": "hi", "element": "Input",
                                "window": "Editor"})
    assert "已输入" in out


@pytest.mark.skipif(os.name == "nt", reason="AT-SPI 是 Linux 辅助技术栈")
def test_execute_cua_draft_atspi_type_fallback(monkeypatch):
    import subprocess as _sp

    def fake_run(cmd, *a, **k):
        return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(vo, "_atspi_type_native",
                        lambda window, element, text, replace=False: False)
    monkeypatch.setattr(vo, "_find_element_center", lambda window, element: (5, 6))
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(_sp, "run", fake_run)
    out = vo.execute_cua_draft({"kind": "type", "text": "hi", "element": "Input"})
    assert "已输入" in out


def test_migrate_ui_user_to_ui_conversation_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(vo, "RUN_DIR", str(tmp_path))
    ui = tmp_path / "ui"
    user = tmp_path / "ui_user"
    ui.mkdir()
    user.mkdir()
    ui_turns = [{"role": "user", "content": "hello ui", "ts": 10.0},
                {"role": "assistant", "content": "hi ui", "ts": 11.0}]
    user_turns = [{"role": "user", "content": "hello user", "ts": 12.0},
                  {"role": "assistant", "content": "hi user", "ts": 13.0},
                  {"role": "user", "content": "hello ui", "ts": 10.0}]  # dup
    (ui / "conversation_turns.json").write_text(json.dumps(ui_turns))
    (user / "conversation_turns.json").write_text(json.dumps(user_turns))
    vo._migrate_ui_user_to_ui()
    merged_ui = json.loads((ui / "conversation_turns.json").read_text())
    merged_user = json.loads((user / "conversation_turns.json").read_text())
    contents = [t["content"] for t in merged_ui]
    assert "hello ui" in contents
    assert "hello user" in contents
    assert "hi ui" in contents
    assert "hi user" in contents
    # dup removed
    assert contents.count("hello ui") == 1
    # sorted by ts
    ts = [t.get("ts") for t in merged_ui]
    assert ts == sorted(ts)
    # both dirs synced
    assert merged_ui == merged_user
    # capped at 80 (here small)
    assert len(merged_ui) == 4


def test_migrate_ui_user_to_ui_no_user_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vo, "RUN_DIR", str(tmp_path))
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "memory.json").write_text(json.dumps([{"id": "m1"}]))
    vo._migrate_ui_user_to_ui()
    # nothing crashes; memory unchanged
    assert json.loads((ui / "memory.json").read_text()) == [{"id": "m1"}]


def test_migrate_ui_user_to_ui_empty_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(vo, "RUN_DIR", str(tmp_path))
    ui = tmp_path / "ui"
    user = tmp_path / "ui_user"
    ui.mkdir()
    user.mkdir()
    (ui / "conversation_turns.json").write_text(json.dumps([]))
    (user / "conversation_turns.json").write_text(json.dumps([{"role": "user", "content": "x", "ts": 1.0}]))
    vo._migrate_ui_user_to_ui()
    merged = json.loads((ui / "conversation_turns.json").read_text())
    assert len(merged) == 1
    assert merged[0]["content"] == "x"



def test_t_blackboard_smoke(monkeypatch, tmp_path):
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/python3" if x == "python3" else None)
    monkeypatch.setattr(vo, "CUA_DIR", str(tmp_path / "cua"))
    import subprocess as _sp
    monkeypatch.setattr(_sp, "Popen", lambda *a, **k: None)
    out = vo.t_blackboard("hello", shapes=["rect:10,10,20,20"], duration=3, background="black")
    assert "已打开黑板" in out
    assert "3 秒" in out


def test_t_blackboard_screen_overlay_payload(monkeypatch, tmp_path):
    import ast
    import re
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/python3" if x == "python3" else None)
    monkeypatch.setattr(vo, "CUA_DIR", str(tmp_path / "cua"))
    import subprocess as _sp
    monkeypatch.setattr(_sp, "Popen", lambda *a, **k: None)
    out = vo.t_blackboard("标注", shapes=["rect:1,2,3,4,#ffcc00", "arrow:5,6,7,8"],
                          duration=4, background="overlay")
    assert "当前屏幕背景" in out
    scripts = list((tmp_path / "cua").glob("blackboard_*.py"))
    assert len(scripts) == 1
    code = scripts[0].read_text(encoding="utf-8")
    assert "grabWindow(0)" in code
    m = re.search(r"data = json\.loads\((.+)\)", code)
    assert m
    payload = json.loads(ast.literal_eval(m.group(1)))
    assert payload["bg"] == "screen"
    assert payload["fg"] == "#ff3b30"
    assert payload["shapes"] == ["rect:1,2,3,4,#ffcc00", "arrow:5,6,7,8"]


# ---------------------------------------------------------- Windows CUA（win_cua）
@pytest.mark.skipif(os.name != "nt", reason="Windows win_cua 执行路径")
class TestExecuteCuaDraftWin:
    def _fake_wc(self, monkeypatch, calls):
        import types

        wc = types.SimpleNamespace(
            _find_window=lambda w: ((123, "记事本") if w == "记事本"
                                    else (0, "")),
            list_windows=lambda limit=60: [
                {"title": "记事本", "id": "123", "x": 0, "y": 0,
                 "width": 800, "height": 600}],
            maximize_window=lambda w: calls.setdefault("maximize", []).append(w),
            _focus_window=lambda w: calls.setdefault("focus", []).append(w),
            window_rect=lambda w: (10, 20, 800, 600),
            _screen_click=lambda x, y: calls.setdefault("click", []).append((x, y)),
            _click_control=lambda w, e, clicks=1, already_focused=False:
                calls.setdefault("clickctl", []).append((w, e)) or f"{e}",
            _type_into_control=lambda w, e, t, replace=False,
                already_focused=False:
                calls.setdefault("typectl", []).append((w, e, t, replace)) or f"{e}",
            _type_text=lambda t, w="": calls.setdefault("type", []).append((t, w)),
            _send_keys=lambda k, w="": calls.setdefault("keys", []).append((k, w)),
            send_key=lambda k, w="", repeat=1:
                calls.setdefault("sendkey", []).append((k, w, repeat)),
        )
        monkeypatch.setattr(vo, "WC", wc)
        monkeypatch.setattr(vo, "CUA_STATE", {"connected": True, "auto": True,
                                              "mode": "her"})
        monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
        monkeypatch.setattr(vo, "_post_action_snapshot", lambda w="": " [截图]")
        return wc

    def test_click_cell_converts_to_screen(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        out = vo.execute_cua_draft(
            {"kind": "click", "x": 10, "y": 20, "relative": True,
             "origin_x": 100, "origin_y": 50, "cell": "B3"})
        assert "已点击格子 B3" in out and "110, 70" in out
        assert calls["click"] == [(110, 70)]

    def test_click_window_uses_window_origin(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        out = vo.execute_cua_draft(
            {"kind": "click", "x": 5, "y": 6, "relative": True,
             "window": "记事本"})
        assert calls["focus"] == ["记事本"]
        assert calls["click"] == [(15, 26)]
        assert "实际屏幕坐标" in out

    def test_type_plain_and_replace(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        out = vo.execute_cua_draft({"kind": "type", "text": "你好"})
        assert "已输入 2 个字符" in out
        assert calls["type"] == [("你好", "")]
        vo.execute_cua_draft({"kind": "type", "text": "替换", "replace": True})
        assert ("^a", "") in calls["keys"]

    def test_type_into_control(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        out = vo.execute_cua_draft(
            {"kind": "type", "text": "hello", "element": "搜索框",
             "window": "记事本", "replace": True})
        assert "已在控件「搜索框」输入 5 个字符" in out
        assert calls["typectl"] == [("记事本", "搜索框", "hello", True)]

    def test_key_sends_and_repeat(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        out = vo.execute_cua_draft({"kind": "key", "key": "ctrl+a"})
        assert "已按键 ctrl+a" in out
        assert calls["sendkey"] == [("ctrl+a", "", 1)]
        vo.execute_cua_draft({"kind": "key", "key": "Return", "repeat": 3})
        assert calls["sendkey"][-1] == ("Return", "", 3)

    def test_missing_window_lists_alternatives(self, monkeypatch):
        calls = {}
        self._fake_wc(monkeypatch, calls)
        with pytest.raises(RuntimeError, match="没找到窗口.*记事本不存在"):
            vo.execute_cua_draft(
                {"kind": "type", "text": "x", "window": "记事本不存在"})