from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

import voice_orchestrator as vo


def test_find_window_prefers_visible_large_window(monkeypatch):
    import subprocess as sp

    def fake_run(cmd, *a, **k):
        joined = " ".join(str(c) for c in cmd)
        if "search" in joined and "--name" in joined:
            return sp.CompletedProcess(cmd, 0, stdout="101\n102\n", stderr="")
        if "getwindowname" in joined:
            return sp.CompletedProcess(cmd, 0, stdout="lx-music-desktop\n", stderr="")
        if "xwininfo" in joined and "101" in joined:
            return sp.CompletedProcess(
                cmd, 0,
                stdout=("Absolute upper-left X: 0\nAbsolute upper-left Y: 0\n"
                        "Width: 200\nHeight: 200\nMap State: IsViewable\n"),
                stderr="")
        if "xwininfo" in joined and "102" in joined:
            return sp.CompletedProcess(
                cmd, 0,
                stdout=("Absolute upper-left X: 155\nAbsolute upper-left Y: 149\n"
                        "Width: 1100\nHeight: 750\nMap State: IsUnMapped\n"),
                stderr="")
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_which(x):
        return ("/usr/bin/xdotool" if x == "xdotool"
                else "/usr/bin/xwininfo" if x == "xwininfo" else None)

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(sp, "run", fake_run)
    assert vo._find_window("lx") == ("102", "lx-music-desktop")


def test_xdotool_type_chinese_per_char(monkeypatch):
    import subprocess as sp

    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sp, "run", fake_run)
    monkeypatch.setattr(vo.time, "sleep", lambda s: None)
    vo._xdotool_type_text("/usr/bin/xdotool", "水手", {})
    assert len(calls) == 2
    assert calls[0][-1] == "水"
    assert calls[1][-1] == "手"


def test_computer_windows_lists_geometry(monkeypatch):
    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    monkeypatch.setattr(vo, "_linux_window_list", lambda: [{
        "id": "102", "title": "lx-music-desktop", "x": 155, "y": 149,
        "width": 1100, "height": 750, "visible": True, "area": 825000}])
    out = vo.t_computer_windows()
    assert "lx-music-desktop" in out
    assert "id=102" in out
    assert "位置(155,149)" in out
    assert "1100x750" in out


def test_screenshot_window_crop_origin_and_grid(monkeypatch, tmp_path):
    import subprocess as sp
    from PIL import Image

    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setattr(vo, "CUA_DIR", str(tmp_path / "cua"))
    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    monkeypatch.setattr(vo, "_find_window", lambda title: ("102", "lx-music-desktop"))
    monkeypatch.setattr(vo, "_window_geometry", lambda wid: (50, 40, 200, 150))
    monkeypatch.setattr(vo, "_activate_window", lambda wid: True)
    monkeypatch.setattr(vo.time, "sleep", lambda s: None)
    full = tmp_path / "full.png"
    Image.new("RGB", (400, 300), "white").save(full)

    def fake_run(cmd, *a, **k):
        if cmd and str(cmd[0]).endswith("scrot"):
            Image.open(full).save(cmd[-1])
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_which(x):
        return ("/usr/bin/scrot" if x == "scrot"
                else "/usr/bin/xdotool" if x == "xdotool" else None)

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(sp, "run", fake_run)
    out = vo.t_computer_screenshot(window="lx", grid=True)
    assert "带网格截图" in out
    assert "目标窗口" in out
    assert "窗口左上角屏幕坐标：(50, 40)" in out
    assert vo.LAST_SCREENSHOT_SIZE["origin_x"] == 50
    assert vo.LAST_SCREENSHOT_SIZE["origin_y"] == 40
    assert vo.LAST_SCREENSHOT_SIZE["width"] == 200
    assert vo.LAST_SCREENSHOT_SIZE["height"] == 150
    assert vo.LAST_SCREENSHOT_SIZE["window"] == "lx-music-desktop"
    grid_path = vo.LAST_SCREENSHOT_SIZE["path"]
    assert grid_path.endswith("_win_grid.png")
    assert os.path.isfile(grid_path)
    with Image.open(grid_path) as im:
        assert im.size == (200, 150)


def test_click_window_relative_converted(monkeypatch):
    import subprocess as sp

    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(sp, "run", fake_run)
    monkeypatch.setattr(vo, "_find_window", lambda title: ("102", "lx-music-desktop"))
    monkeypatch.setattr(vo, "_window_geometry", lambda wid: (155, 149, 1100, 750))
    monkeypatch.setattr(vo, "_activate_window", lambda wid: True)
    monkeypatch.setattr(vo, "_post_action_snapshot",
                        lambda window="": "\n操作后截图：/tmp/x.png")
    out = vo.execute_cua_draft({"kind": "click", "x": 100, "y": 50,
                                "window": "lx", "relative": True, "clicks": 2})
    move = [c for c in calls if "mousemove" in c]
    assert move and move[0][-2:] == ["255", "199"]
    click_cmd = [c for c in calls if "click" in c]
    assert click_cmd and "--repeat" in click_cmd[0] and "2" in click_cmd[0]
    assert "实际屏幕坐标 (255, 199)" in out
    assert "操作后截图" in out


def test_click_cell_uses_capture_origin(monkeypatch):
    import subprocess as sp

    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(sp, "run", fake_run)
    monkeypatch.setattr(vo, "_find_window", lambda title: ("102", "lx"))
    monkeypatch.setattr(vo, "_activate_window", lambda wid: True)
    monkeypatch.setattr(vo, "_post_action_snapshot", lambda window="": "")
    out = vo.execute_cua_draft({"kind": "click", "x": 150, "y": 50,
                                "window": "lx", "relative": True, "cell": "B1",
                                "origin_x": 155, "origin_y": 149})
    assert "实际屏幕坐标 (305, 199)" in out


def test_computer_key_prepare_and_execute(monkeypatch):
    import subprocess as sp

    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setitem(vo.CUA_AUTO, "on", True)
    monkeypatch.setitem(vo.FULL_ACCESS, "on", False)
    monkeypatch.setattr("shutil.which", lambda x: "/usr/bin/xdotool" if x == "xdotool" else None)
    monkeypatch.setattr(sp, "run", fake_run)
    monkeypatch.setattr(vo, "_find_window", lambda title: ("102", "lx"))
    monkeypatch.setattr(vo, "_activate_window", lambda wid: True)
    monkeypatch.setattr(vo, "_post_action_snapshot", lambda window="": "")
    out = vo.t_computer_key("Return", window="lx")
    assert "已按键 Return" in out
    assert any("key" in c and "Return" in c for c in calls)
    assert "不合法" in vo.t_computer_key("Return; rm -rf /")


def test_prepare_click_window_relative_draft(monkeypatch):
    monkeypatch.setitem(vo.CUA_AUTO, "on", False)
    monkeypatch.setitem(vo.FULL_ACCESS, "on", False)
    vo.PENDING_CUA.clear()
    with vo.BUS_LOCK:
        vo.BUS["pendingAction"] = None
    try:
        out = vo.t_computer_click(x=10, y=20, window="lx", clicks=2)
        assert "已准备点击" in out
        draft = next(iter(vo.PENDING_CUA.values()))
        assert draft["relative"] is True
        assert draft["clicks"] == 2
        assert draft["window"] == "lx"
    finally:
        vo.PENDING_CUA.clear()
        with vo.BUS_LOCK:
            vo.BUS["pendingAction"] = None


def test_auto_on_executes_pending_cua(monkeypatch):
    monkeypatch.setitem(vo.CUA_AUTO, "on", False)
    monkeypatch.setitem(vo.CUA_STATE, "connected", True)
    monkeypatch.setattr(vo, "_save_access_state", lambda: None)
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    monkeypatch.setattr(vo, "execute_cua_draft", lambda d: "已点击 (1, 2)")
    vo.PENDING_CUA.clear()
    with vo.BUS_LOCK:
        vo.BUS["pendingAction"] = {"id": "cua_1", "source": "cua"}
    vo.PENDING_CUA["cua_1"] = {"kind": "click", "x": 1, "y": 2}
    out = vo.t_computer_control("auto_on")
    assert "已自动执行刚才待确认的操作" in out
    assert "已点击" in out
    assert vo.PENDING_CUA == {}
    with vo.BUS_LOCK:
        assert vo.BUS["pendingAction"] is None


def test_handle_cua_pending_confirm_and_cancel(monkeypatch):
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(vo, "execute_cua_draft", lambda d: f"已执行 {d['kind']}")
    vo.PENDING_CUA.clear()
    with vo.BUS_LOCK:
        vo.BUS["pendingAction"] = {"id": "c1", "source": "cua"}
    vo.PENDING_CUA["c1"] = {"kind": "key", "key": "Return"}
    assert vo.handle_cua_pending("确认") == "已执行 key"
    assert vo.PENDING_CUA == {}
    with vo.BUS_LOCK:
        vo.BUS["pendingAction"] = {"id": "c2", "source": "cua"}
    vo.PENDING_CUA["c2"] = {"kind": "click", "x": 1, "y": 2}
    assert vo.handle_cua_pending("取消") == "已取消电脑操作"
    assert vo.PENDING_CUA == {}
    with vo.BUS_LOCK:
        assert vo.BUS["pendingAction"] is None
