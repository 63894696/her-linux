"""her 桌面任务变化驱动截图的聚焦测试。"""
from __future__ import annotations

import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


ROUTER_VISION = json.dumps(
    {"mode": "vision", "reason": "需要看屏幕", "commands": [], "checks": []},
    ensure_ascii=False,
)


def _make_png(path, color):
    from PIL import Image
    Image.new("RGB", (200, 100), color).save(path)
    return str(path)


def _install_router(monkeypatch):
    monkeypatch.setattr(vo, "_her_desktop_text_call",
                        lambda prompt: ROUTER_VISION)


def _plan_json(action="wait", **extra):
    body = {"observation": "o", "plan": action, "action": action}
    body.update(extra)
    return json.dumps(body, ensure_ascii=False)


def _verify_json(done, observation="ok", summary="完成"):
    return json.dumps(
        {"done": done, "observation": observation, "summary": summary},
        ensure_ascii=False,
    )


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH",
                        str(tmp_path / "cfg" / "her_memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(vo, "_HER_SCREEN_POLL_INTERVAL", 0.0)
    monkeypatch.setattr(vo, "_HER_SCREEN_POLL_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(vo.time, "sleep", lambda _s: None)


def test_screen_fingerprint_same_and_different(tmp_path):
    a = _make_png(tmp_path / "a.png", "white")
    b = _make_png(tmp_path / "b.png", "white")
    c = _make_png(tmp_path / "c.png", "black")
    fp_a = vo._her_screen_fingerprint(a)
    fp_b = vo._her_screen_fingerprint(b)
    fp_c = vo._her_screen_fingerprint(c)

    assert fp_a[0] == "thumb"
    assert len(fp_a[1]) == 64 * 36
    assert vo._her_screen_changed(fp_a, fp_b) is False
    assert vo._her_screen_changed(fp_a, fp_c) is True
    assert vo._her_screen_fingerprint(str(tmp_path / "missing.png")) == ("", None)
    assert vo._her_screen_changed(("", None), fp_a) is None


def test_screen_fingerprint_threshold_is_configurable(tmp_path):
    from PIL import Image, ImageDraw

    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    Image.new("RGB", (200, 100), "white").save(a)
    im = Image.new("RGB", (200, 100), "white")
    ImageDraw.Draw(im).rectangle([0, 0, 60, 60], fill="black")
    im.save(b)
    fp_a = vo._her_screen_fingerprint(str(a))
    fp_b = vo._her_screen_fingerprint(str(b))

    assert vo._her_screen_changed(fp_a, fp_b) is True
    assert vo._her_screen_changed(fp_a, fp_b, threshold=95.0) is False


def test_screen_fingerprint_hash_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_her_screen_thumb", lambda path: None)
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p3 = tmp_path / "c.bin"
    p1.write_bytes(b"one")
    p2.write_bytes(b"one")
    p3.write_bytes(b"two")

    f1 = vo._her_screen_fingerprint(str(p1))
    f2 = vo._her_screen_fingerprint(str(p2))
    f3 = vo._her_screen_fingerprint(str(p3))

    assert f1[0] == "hash"
    assert vo._her_screen_changed(f1, f2) is False
    assert vo._her_screen_changed(f1, f3) is True


def test_unchanged_screen_reuses_frame_and_continues_planning(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    annotate_calls = []

    def fake_annotate(path, *a, **k):
        annotate_calls.append(path)
        return ""

    monkeypatch.setattr(vo, "_her_computer_annotate", fake_annotate)
    plans = []
    prompts = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return _verify_json(True, summary="未变完成")
        prompts.append(prompt)
        plans.append(image_path)
        if len(plans) < 3:
            return _plan_json("wait", seconds=0.2)
        return _plan_json("done", summary="done")

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("屏幕不变的等待任务", 3)

    assert "任务完成" in out
    assert len(plans) == 3
    assert len(annotate_calls) == 1
    assert plans == [frames[0]] * 3
    assert "屏幕无变化" in prompts[1]
    assert "屏幕无变化" in prompts[2]
    assert len(frames) == 5
    assert all(not os.path.exists(p) for p in frames)


def test_unchanged_hint_reaches_next_vlm_prompt(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    colors = ["white", "white", "white", "black"]
    frames = []

    def fake_capture():
        color = colors[min(len(frames), len(colors) - 1)]
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", color)
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    prompts = []
    verify_images = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            verify_images.append(image_path)
            return _verify_json(True, summary="变化完成")
        prompts.append(prompt)
        return _plan_json("wait", seconds=0.2)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("延迟变化任务", 2)

    assert "任务完成" in out
    assert len(prompts) == 2
    assert "屏幕无变化" in prompts[1]
    assert len(frames) == 4
    assert verify_images == [frames[3]]
    assert all(not os.path.exists(p) for p in frames)


def test_changed_screen_calls_vlm_each_step(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    colors = ["white", "black"]
    frames = []

    def fake_capture():
        color = colors[min(len(frames), len(colors) - 1)]
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", color)
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    plans = []
    verify_images = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            verify_images.append(image_path)
            return _verify_json(True, summary="变化完成")
        plans.append(image_path)
        if len(plans) == 1:
            return _plan_json("wait", seconds=0.2)
        return _plan_json("done", summary="done")

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("屏幕变化任务", 2)

    assert "任务完成（2步）" in out
    assert len(plans) == 2
    assert plans == [frames[0], frames[1]]
    assert verify_images == [frames[1]]
    assert all(not os.path.exists(p) for p in frames)


def test_final_acceptance_rejects_old_frame(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    plans = []
    verify_calls = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            verify_calls.append(image_path)
            return _verify_json(False, observation="还没完成", summary="")
        plans.append(image_path)
        return _plan_json("done", summary="done")

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("拒绝旧帧", 2)

    assert "尚未确认完成" in out
    assert "屏幕自上次验收未变化" in out
    assert len(plans) == 2
    assert len(verify_calls) == 1
    assert all(not os.path.exists(p) for p in frames)


def test_capture_count_is_capped(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    monkeypatch.setattr(vo, "_HER_SCREEN_MAX_CAPTURES", 3)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    plans = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return _verify_json(True, summary="x")
        plans.append(image_path)
        return _plan_json("wait", seconds=0.2)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("截屏上限", 5)

    assert "截屏次数达到上限" in out
    assert len(frames) == 3
    assert len(plans) == 2
    assert all(not os.path.exists(p) for p in frames)


def test_unchanged_skip_does_not_bypass_stop(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    stop_file = tmp_path / "stop"
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script)
        stop_file.write_text("stop")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    plans = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return _verify_json(True, summary="x")
        plans.append(image_path)
        return _plan_json("ui")

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("停止测试", 4)

    assert "任务已停止" in out
    assert len(plans) == 1
    assert len(ssh_calls) == 1
    assert not stop_file.exists()
    assert all(not os.path.exists(p) for p in frames)


def test_handoff_still_pauses_visual_loop(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    monkeypatch.setattr(
        vo, "_her_desktop_vision_call",
        lambda prompt, image_path: _plan_json("handoff", text="需要登录"),
    )

    out = vo.t_her_computer_task("交接测试", 3)

    assert "任务暂停（交接）" in out
    assert len(frames) == 1
    assert all(not os.path.exists(p) for p in frames)


def test_failed_action_still_triggers_rollback(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    rollbacks = []
    monkeypatch.setattr(
        vo, "t_her_computer_rollback",
        lambda action=None, details=None: rollbacks.append(action) or "已回滚",
    )

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return _verify_json(False, observation="未完成", summary="")
        return _plan_json("click", x=9999, y=0)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("失败回滚", 1)

    assert rollbacks == ["click"]
    assert "已回滚" in out
    assert all(not os.path.exists(p) for p in frames)


def test_adaptive_poll_interval_grows_and_caps(monkeypatch):
    monkeypatch.setattr(vo, "_HER_SCREEN_POLL_INTERVAL", 0.5)
    assert vo._her_screen_adaptive_poll_interval(0) == 0.5
    assert vo._her_screen_adaptive_poll_interval(3) > 0.5
    assert vo._her_screen_adaptive_poll_interval(100) <= 2.0


def test_force_recapture_threshold():
    assert vo._her_screen_force_recapture(0) is False
    assert vo._her_screen_force_recapture(2) is False
    assert vo._her_screen_force_recapture(3) is True


def test_force_recapture_triggers_extra_capture(monkeypatch, tmp_path):
    _install_router(monkeypatch)
    monkeypatch.setattr(vo, "_HER_SCREEN_MAX_CAPTURES", 50)
    monkeypatch.setattr(vo, "_HER_SCREEN_UNCHANGED_STREAK_LIMIT", 2)
    frames = []

    def fake_capture():
        p = _make_png(tmp_path / f"shot_{len(frames) + 1}.png", "white")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda path, *a, **k: "")
    plans = []

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return _verify_json(True, summary="x")
        plans.append(image_path)
        return _plan_json("wait", seconds=0.2)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("强制重截", 4)

    assert "任务完成" in out
    # 4 步：初始 1 + 强制重截至少 1 次，总截屏多于 4
    assert len(frames) >= 8
    assert all(not os.path.exists(p) for p in frames)
