"""her computer 新增辅助工具的聚焦回归测试。"""
from __future__ import annotations

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_her_computer_ui_returns_details(monkeypatch):
    monkeypatch.setattr(
        vo,
        "_her_desktop_ssh",
        lambda script, timeout=15, connect_timeout=10: _result(
            0, b"123 | Terminal | Position: 10,20 Geometry: 100x50\n"
        ),
    )
    out = vo.t_her_computer_ui()
    assert "Terminal" in out
    assert "123 |" in out


def test_her_computer_ui_filters_and_handles_failure(monkeypatch):
    monkeypatch.setattr(
        vo,
        "_her_desktop_ssh",
        lambda script, timeout=15, connect_timeout=10: _result(
            0, b"1 | A |\n2 | B |\n"
        ),
    )
    assert "2 | B" in vo.t_her_computer_ui("b")
    assert "1 | A" not in vo.t_her_computer_ui("b")

    monkeypatch.setattr(
        vo,
        "_her_desktop_ssh",
        lambda *a, **k: _result(1, stderr=b"boom"),
    )
    assert "失败" in vo.t_her_computer_ui()


def test_her_computer_scroll_valid_and_invalid(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_scroll("down", 2, x=10, y=20)
    assert "滚动 down 2" in out
    assert calls and "click --repeat 2" in calls[0]
    assert "mousemove --sync 10 20" in calls[0]

    monkeypatch.setattr(
        vo, "_her_desktop_ssh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh"))
    )
    assert "方向" in vo.t_her_computer_scroll("sideways")


def test_her_computer_drag_valid_and_invalid(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_drag(1, 2, 3, 4, button=1)
    assert "拖拽" in out
    assert calls and "mousedown 1" in calls[0] and "mouseup 1" in calls[0]

    assert "需要整数坐标" in vo.t_her_computer_drag(1, 2, 3, None)
    assert "超出范围" in vo.t_her_computer_drag(1, 2, 5000, 4)


def test_her_computer_annotate_creates_and_cleans(monkeypatch, tmp_path):
    from PIL import Image

    src = tmp_path / "src.png"
    Image.new("RGB", (40, 30), "white").save(src)
    out = vo._her_computer_annotate(str(src))
    assert out and os.path.isfile(out)
    os.remove(out)
    assert vo._her_computer_annotate("/no/such/file.png") == ""


def test_her_computer_task_supports_new_actions(monkeypatch):
    monkeypatch.setattr(
        vo,
        "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {"mode": "vision", "reason": "need screen", "commands": [], "checks": []},
            ensure_ascii=False,
        ),
    )

    captures = []

    def fake_capture():
        captures.append(f"/tmp/newact_{len(captures) + 1}.png")
        return captures[-1], ""

    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(0, b"ok\n")

    visions = iter(
        [
            json.dumps(
                {"observation": "o", "plan": "scroll", "action": "scroll",
                 "direction": "down", "amount": 2, "x": 5, "y": 6},
                ensure_ascii=False,
            ),
            json.dumps(
                {"observation": "o", "plan": "drag", "action": "drag",
                 "x1": 1, "y1": 2, "x2": 3, "y2": 4},
                ensure_ascii=False,
            ),
            json.dumps(
                {"observation": "o", "plan": "ui", "action": "ui", "window": ""},
                ensure_ascii=False,
            ),
            json.dumps(
                {"observation": "o", "plan": "done", "action": "done", "summary": "done"},
                ensure_ascii=False,
            ),
        ]
    )

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return json.dumps(
                {"done": True, "observation": "ok", "summary": "视觉完成"},
                ensure_ascii=False,
            )
        return next(visions)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("新动作", 4)
    assert "视觉完成" in out
    assert any("click --repeat 2" in c for c in ssh_calls)
    assert any("mousedown" in c for c in ssh_calls)
    assert any("getwindowname" in c for c in ssh_calls)


def test_her_computer_rollback_success_and_failure(monkeypatch):
    monkeypatch.setattr(
        vo, "_her_desktop_ssh",
        lambda script, timeout=15, connect_timeout=10: _result(0),
    )
    assert "回滚" in vo.t_her_computer_rollback()

    monkeypatch.setattr(
        vo, "_her_desktop_ssh", lambda *a, **k: _result(1, stderr=b"boom")
    )
    assert "失败" in vo.t_her_computer_rollback()


def test_her_computer_rollback_granular(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)

    vo.t_her_computer_rollback("scroll", {"direction": "up", "amount": 3})
    assert calls and "click --repeat 3 5" in calls[-1]
    assert "Escape" in calls[-1]

    vo.t_her_computer_rollback("type")
    assert "ctrl+BackSpace" in calls[-1]

    vo.t_her_computer_rollback()
    assert "Escape" in calls[-1]
    assert "ctrl+BackSpace" not in calls[-1]


def test_her_computer_task_cleans_temp_files(monkeypatch, tmp_path):
    monkeypatch.setattr(
        vo,
        "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {"mode": "vision", "reason": "need screen", "commands": [], "checks": []},
            ensure_ascii=False,
        ),
    )

    created = []

    def fake_capture():
        p = tmp_path / f"shot_{len(created) + 1}.png"
        p.write_bytes(b"x")
        created.append(str(p))
        return str(p), ""

    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(0, b"ok\n")

    visions = iter(
        [
            json.dumps(
                {"observation": "o", "plan": "done", "action": "done", "summary": "done"},
                ensure_ascii=False,
            ),
        ]
    )

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return json.dumps(
                {"done": True, "observation": "ok", "summary": "视觉完成"},
                ensure_ascii=False,
            )
        return next(visions)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p: "")
    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("清理测试", 2)
    assert "视觉完成" in out
    for p in created:
        assert not os.path.exists(p), p
