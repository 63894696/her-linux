"""her 桌面任务 Dry-run/Guide 与离线 replay/FixtureApp 聚焦测试。"""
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


CMD_PLAN = {
    "mode": "command",
    "reason": "稳定完成",
    "commands": ["echo hi > /tmp/her_ok"],
    "checks": ["test -f /tmp/her_ok"],
    "summary": "命令完成",
}


def test_dry_run_command_previews_without_executing(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(CMD_PLAN, ensure_ascii=False),
    )
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        if script.strip() == "test -e /tmp/her_ok":
            return _result(1)
        raise AssertionError("dry-run must not execute commands")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(
        vo, "_her_computer_capture",
        lambda: (_ for _ in ()).throw(AssertionError("no capture")),
    )
    monkeypatch.setattr(
        vo, "_her_desktop_vision_call",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no vision")),
    )

    out = vo.t_her_computer_task("dry run task", 4, dry_run=True)

    assert "预演结果" in out
    assert "echo hi > /tmp/her_ok" in out
    assert "test -f /tmp/her_ok" in out
    assert "未执行任何命令" in out
    assert vo._her_memory_load().get("pending_confirm") is None
    assert "plan_cache" not in vo._her_memory_load()


def test_guide_command_returns_operation_steps(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(CMD_PLAN, ensure_ascii=False),
    )
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        if script.strip() == "test -e /tmp/her_ok":
            return _result(1)
        raise AssertionError("guide must not execute commands")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(
        vo, "_her_computer_capture",
        lambda: (_ for _ in ()).throw(AssertionError("no capture")),
    )

    out = vo.t_her_computer_task("guide task", 4, guide=True)

    assert "操作引导" in out
    assert "echo hi > /tmp/her_ok" in out
    assert "test -f /tmp/her_ok" in out
    assert "未执行任何命令" in out


def test_dry_run_vision_previews_next_action(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {"mode": "vision", "reason": "需要看屏幕", "commands": [],
             "checks": []},
            ensure_ascii=False,
        ),
    )
    frames = []

    def fake_capture():
        p = str(tmp_path / f"shot_{len(frames) + 1}.png")
        frames.append(p)
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda *a, **k: "")
    monkeypatch.setattr(
        vo, "_her_desktop_vision_call",
        lambda prompt, image_path: json.dumps(
            {"observation": "屏幕就绪", "plan": "点击按钮", "action": "click",
             "x": 12, "y": 34},
            ensure_ascii=False,
        ),
    )
    monkeypatch.setattr(
        vo, "_her_desktop_ssh",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh")),
    )

    out = vo.t_her_computer_task("vision dry run", 3, dry_run=True)

    assert "预演结果" in out
    assert "视觉模式" in out
    assert "屏幕就绪" in out
    assert "click" in out
    assert "未执行任何操作" in out
    assert len(frames) == 1
    assert all(not os.path.exists(p) for p in frames)


def test_guide_vision_multi_step_repeat_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {"mode": "vision", "reason": "需要看屏幕", "commands": [],
             "checks": []},
            ensure_ascii=False,
        ),
    )
    frames = []

    def fake_capture():
        p = str(tmp_path / f"shot_{len(frames) + 1}.png")
        frames.append(p)
        open(p, "wb").close()
        return p, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda *a, **k: "")
    calls = {"n": 0}

    def fake_vision(prompt, image_path):
        calls["n"] += 1
        return json.dumps(
            {"observation": "same", "plan": "same", "action": "click",
             "x": 1, "y": 2},
            ensure_ascii=False,
        )

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)
    monkeypatch.setattr(
        vo, "_her_desktop_ssh",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh")),
    )

    out = vo.t_her_computer_task("guide repeat", 5, guide=True)

    assert "第 1 步" in out
    assert "检测到重复步骤" in out
    assert "未执行任何操作" in out
    assert calls["n"] == 2
    assert len(frames) == 1


def test_fixture_app_restores_hooks_and_isolates_memory(tmp_path):
    orig_capture = vo._her_computer_capture
    fx = {"goal": "fixture task", "max_steps": 1,
          "vision": [{"observation": "o", "plan": "p", "action": "done",
                     "summary": "ok"}]}
    with vo._HerFixtureApp(fx) as app:
        assert vo._her_computer_capture.__self__ is app
        assert vo._HER_MEMORY_DIR == app.memory_dir
        assert vo._HER_MEMORY_PATH == os.path.join(app.memory_dir, "memory.json")
    assert vo._her_computer_capture is orig_capture


def test_replay_vision_returns_result_and_stats(tmp_path):
    fx = {"goal": "replay vision", "max_steps": 2,
          "vision": [{"observation": "o", "plan": "p", "action": "done",
                     "summary": "ok"}]}
    path = tmp_path / "vision.json"
    path.write_text(json.dumps(fx, ensure_ascii=False), encoding="utf-8")

    out = vo.t_her_computer_replay(str(path))

    assert "任务完成" in out
    assert "调用统计" in out
    assert "vision=" in out


def test_fixture_app_counts_calls(tmp_path):
    fx = {"goal": "count task", "max_steps": 2,
          "vision": [{"observation": "o", "plan": "click", "action": "click",
                     "x": 1, "y": 2},
                    {"observation": "o", "plan": "done", "action": "done",
                     "summary": "ok"}]}
    with vo._HerFixtureApp(fx, ssh=[{"returncode": 0, "stdout": "", "stderr": ""}]) as app:
        out = vo.t_her_computer_task("count task", 2)

    assert "任务完成" in out
    assert app.calls["vision"] >= 2
    assert app.calls["capture"] >= 1
    assert app.calls["ssh"] >= 1


def test_fixture_app_accepts_keyword_scripts(tmp_path):
    with vo._HerFixtureApp(
            goal="kw task", max_steps=1,
            vision={"observation": "o", "plan": "p", "action": "done",
                    "summary": "ok"},
            memory_dir=str(tmp_path / "mem")) as app:
        out = vo.t_her_computer_task("kw task", 1)

    assert "任务完成" in out
    assert os.path.isdir(app.memory_dir)


def test_replay_bench_directory(tmp_path):
    d = tmp_path / "fixtures"
    d.mkdir()
    for i in range(2):
        fx = {"goal": f"bench {i}", "max_steps": 1,
              "vision": [{"observation": "o", "plan": "p", "action": "done",
                         "summary": "ok"}]}
        (d / f"case{i}.json").write_text(json.dumps(fx), encoding="utf-8")

    out = vo.t_her_computer_replay(str(d), bench=True)

    assert "回放基准" in out
    assert "2/2 通过" in out
    assert "case0.json" in out
    assert "case1.json" in out
