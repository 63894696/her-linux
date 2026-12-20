from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_point_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_point(12, 34)
    assert "指针" in out or "移动" in out
    assert calls and "xdotool mousemove --sync 12 34" in calls[0]


def test_notify_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_notify("hello world")
    assert "通知" in out
    assert calls and "notify-send 'her desktop' 'hello world'" in calls[0]


def test_open_browser_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_open_browser("example.com")
    assert "lynx" in out
    assert calls and "xterm" in calls[0]
    assert "lynx https://example.com" in calls[0]


def test_web_fetch_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0, b"page text\n")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_web_fetch("https://example.com")
    assert "page text" in out
    assert calls and "lynx -dump -nolist https://example.com" in calls[0]


def test_file_list_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0, b"total 0\n")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_file_list("/tmp")
    assert "total" in out or out
    assert calls and "ls -la /tmp" in calls[0]


def test_file_read_command_syntax(monkeypatch):
    calls = []
    text = "hello"
    b64 = base64.b64encode(text.encode()).decode()

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0, (b64 + "\n").encode())

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_file_read("/tmp/a.txt")
    assert out == "hello"
    assert calls and "base64 -w0 /tmp/a.txt" in calls[0]


def test_file_write_command_syntax(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        if script.startswith("test -e"):
            return _result(1)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_file_write("/tmp/a.txt", "hi")
    assert "已写入" in out
    assert calls and calls[0].strip() == "test -e /tmp/a.txt"
    cmd = calls[-1]
    assert "mkdir -p $(dirname /tmp/a.txt)" in cmd
    assert "base64 -d > /tmp/a.txt" in cmd
    assert base64.b64encode(b"hi").decode() in cmd


def test_file_write_existing_requires_confirm(monkeypatch):
    calls = []

    def fake(script, timeout=15, connect_timeout=10):
        calls.append(script)
        return _result(0 if script.startswith("test -e") else 0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake)
    out = vo.t_her_computer_file_write("/tmp/a.txt", "new")
    assert "需要确认" in out
    assert calls == ["test -e /tmp/a.txt\n"]

    out = vo.t_her_computer_file_write("/tmp/a.txt", "new", confirm=True)
    assert "已写入" in out
    assert any("base64 -d > /tmp/a.txt" in c for c in calls)


def test_annotate_tool_returns_path(monkeypatch, tmp_path):
    from PIL import Image

    src = tmp_path / "src.png"
    Image.new("RGB", (20, 20), "white").save(src)
    out = vo.t_her_computer_annotate_tool(str(src), 5, 6, "click")
    assert out.endswith("_annotated.png")
    if os.path.isfile(out):
        os.remove(out)


def test_stop_resume_status_use_temp_file(monkeypatch, tmp_path):
    stop_file = tmp_path / "stop"
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(stop_file))
    monkeypatch.setattr(vo, "_HER_STOP_STATE", {"armed_at": 0.0})

    assert "停止" in vo.t_her_computer_stop("now")
    assert "停止" in vo.t_her_computer_stop("now")
    assert stop_file.exists()
    assert "是" in vo.t_her_computer_status()
    assert "清除" in vo.t_her_computer_resume()
    assert not stop_file.exists()
    assert "无待确认敏感动作" in vo.t_her_computer_status()


def test_memory_roundtrip_uses_temp_file(monkeypatch, tmp_path):
    mem_file = tmp_path / "memory.json"
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_file))
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))

    assert "已记住" in vo.t_her_computer_memory_set("browser", "lynx")
    assert "browser = lynx" == vo.t_her_computer_memory_get("browser")
    assert "偏好 1 条" in vo.t_her_computer_memory_list()
    assert "已删除" in vo.t_her_computer_memory_delete("browser")
    assert "未找到" in vo.t_her_computer_memory_get("browser")


def test_handoff_saves_state(monkeypatch, tmp_path):
    mem_file = tmp_path / "memory.json"
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_file))
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))

    out = vo.t_her_computer_handoff("需要登录")
    assert "交接" in out
    data = vo._her_memory_load()
    assert isinstance(data.get("handoff"), dict)
    assert "登录" in str(data["handoff"].get("reason", ""))


def test_handoff_recovery_uses_saved_goal(monkeypatch, tmp_path):
    mem_file = tmp_path / "memory.json"
    handoff = {"goal": "saved goal", "reason": "login", "remaining": 3,
               "history": []}
    mem_file.write_text(
        json.dumps({"preferences": {}, "history": [], "corrections": [],
                    "handoff": handoff}, ensure_ascii=False),
        encoding="utf-8")
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_file))
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    stop_file = tmp_path / "stop"
    stop_file.write_text("x")
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(stop_file))

    calls = {}

    def fake_task(goal, max_steps=8):
        calls["goal"] = goal
        calls["max_steps"] = max_steps
        return "任务完成：ok"

    monkeypatch.setattr(vo, "t_her_computer_task", fake_task)
    out = vo.t_her_computer_task_resume()
    assert out == "任务完成：ok"
    assert calls == {"goal": "saved goal", "max_steps": 3}
    assert not stop_file.exists()
    assert vo._her_memory_load().get("handoff") is None


def test_handoff_recovery_requires_goal(monkeypatch, tmp_path):
    mem_file = tmp_path / "memory.json"
    handoff = {"goal": "", "reason": "login", "remaining": 3,
               "history": []}
    mem_file.write_text(
        json.dumps({"preferences": {}, "history": [], "corrections": [],
                    "handoff": handoff}, ensure_ascii=False),
        encoding="utf-8")
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_file))
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    out = vo.t_her_computer_task_resume()
    assert "缺少任务目标" in out


def test_handoff_recovery_retryable_on_failure(monkeypatch, tmp_path):
    mem_file = tmp_path / "memory.json"
    handoff = {"goal": "saved goal", "reason": "login", "remaining": 2,
               "history": []}
    mem_file.write_text(
        json.dumps({"preferences": {}, "history": [], "corrections": [],
                    "handoff": handoff}, ensure_ascii=False),
        encoding="utf-8")
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_file))
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))

    monkeypatch.setattr(
        vo, "t_her_computer_task",
        lambda goal, max_steps=8: "任务中止：连续 2 步失败。\n历史：目标 任务完成 但未执行")
    out = vo.t_her_computer_task_resume()
    assert "任务中止" in out
    data = vo._her_memory_load()
    assert isinstance(data.get("handoff"), dict)
    assert "可重试" in str(data["handoff"].get("reason", ""))


def _reset_bg(monkeypatch):
    monkeypatch.setattr(vo, "_HER_BG_TASKS", {})
    monkeypatch.setattr(vo, "_HER_BG_TASK_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_BG_JOB_SEQ", 0)
    monkeypatch.setattr(vo, "_UI_ACTIVE", {"on": False})


def _job_id_from(out: str) -> str:
    assert "已启动后台桌面任务 " in out
    return out.split("已启动后台桌面任务 ", 1)[1].split("：", 1)[0]


def _wait_status(job_id: str, needle: str, timeout: float = 2.0) -> str:
    deadline = time.time() + timeout
    status_text = ""
    while time.time() < deadline:
        status_text = vo.t_her_computer_task_status(job_id)
        if needle in status_text:
            return status_text
        time.sleep(0.01)
    return status_text


def _mock_bg_local_notify(monkeypatch, notes):
    monkeypatch.setattr(
        vo, "_her_local_notify",
        lambda text="": notes.append(text) or f"已发送本地通知：{text}")
    monkeypatch.setattr(
        vo, "t_her_computer_notify",
        lambda text="": (_ for _ in ()).throw(
            AssertionError("remote notify should not be used when local works")))


def test_background_task_success_notifies_and_status(monkeypatch):
    _reset_bg(monkeypatch)
    notes = []
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务完成（1步）：后台完成")
    _mock_bg_local_notify(monkeypatch, notes)

    out = vo.t_her_computer_task_start("后台任务", 3)
    job_id = _job_id_from(out)
    status_text = _wait_status(job_id, "已发送本地通知")
    assert "已完成" in status_text
    assert "任务完成（1步）：后台完成" in status_text
    assert "已发送本地通知" in status_text
    assert notes and "桌面任务完成" in notes[0] and "后台任务" in notes[0]
    assert job_id in vo.t_her_computer_task_status()


def test_background_task_failure_notifies_and_status(monkeypatch):
    _reset_bg(monkeypatch)
    notes = []
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务中止：连续 2 步失败。")
    _mock_bg_local_notify(monkeypatch, notes)

    out = vo.t_her_computer_task_start("失败任务", 2)
    job_id = _job_id_from(out)
    status_text = _wait_status(job_id, "已发送本地通知")
    assert "状态：未完成" in status_text
    assert "任务中止" in status_text
    assert notes and "桌面任务未完成" in notes[0]


def test_background_task_paused_status(monkeypatch):
    _reset_bg(monkeypatch)
    notes = []
    monkeypatch.setattr(
        vo, "t_her_computer_task",
        lambda goal, max_steps=8: "任务待确认（敏感动作）：敏感命令 rm")
    _mock_bg_local_notify(monkeypatch, notes)

    out = vo.t_her_computer_task_start("敏感任务", 2)
    job_id = _job_id_from(out)
    status_text = _wait_status(job_id, "已发送本地通知")
    assert "状态：待处理" in status_text
    assert "敏感命令 rm" in status_text
    assert notes and "桌面任务待处理" in notes[0]


def test_background_task_rejects_second_while_running(monkeypatch):
    _reset_bg(monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def fake_task(goal, max_steps=8):
        started.set()
        release.wait(2)
        return "任务完成：ok"

    monkeypatch.setattr(vo, "t_her_computer_task", fake_task)
    monkeypatch.setattr(vo, "_her_local_notify", lambda text="": "已发送本地通知")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": (_ for _ in ()).throw(
                            AssertionError("remote notify should not be used")))
    out = vo.t_her_computer_task_start("第一次", 2)
    job_id = _job_id_from(out)
    assert started.wait(1)
    assert "运行中" in vo.t_her_computer_task_status(job_id)
    second = vo.t_her_computer_task_start("第二次", 2)
    assert "已有后台桌面任务正在运行" in second
    release.set()
    status_text = _wait_status(job_id, "已发送本地通知")
    assert "已完成" in status_text
    assert "任务完成：ok" in status_text


def test_background_notify_falls_back_to_remote(monkeypatch):
    _reset_bg(monkeypatch)
    notes = []
    monkeypatch.setattr(vo, "_her_local_notify",
                        lambda text="": "FAIL 本地通知失败：no bus")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": notes.append(text) or f"已发送远端通知：{text}")
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务完成：ok")

    out = vo.t_her_computer_task_start("回退通知", 2)
    job_id = _job_id_from(out)
    status_text = _wait_status(job_id, "已发送远端通知")
    assert "已发送远端通知" in status_text
    assert notes and "桌面任务完成" in notes[0]


def test_background_notify_failure_is_recorded(monkeypatch):
    _reset_bg(monkeypatch)
    monkeypatch.setattr(vo, "_her_local_notify",
                        lambda text="": "FAIL 本地通知失败：no bus")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": "FAIL 远端通知失败：no service")
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务完成：ok")

    out = vo.t_her_computer_task_start("通知失败", 2)
    job_id = _job_id_from(out)
    status_text = _wait_status(job_id, "通知失败")
    assert "状态：已完成" in status_text
    assert "通知失败" in status_text
    assert "本地通知失败" in status_text
    assert "远端通知失败" in status_text


def test_background_task_tools_registered_and_offline_status(monkeypatch):
    _reset_bg(monkeypatch)
    assert "her_computer_task_start" in vo.TOOL_RUNNERS
    assert "her_computer_task_status" in vo.TOOL_RUNNERS
    assert "her_computer_task_start" in vo.CLOUD_TOOLS
    assert "her_computer_task_status" not in vo.CLOUD_TOOLS
    monkeypatch.setattr(vo, "MODE", {"name": "offline"})
    assert "暂无后台桌面任务" in vo.t_call_tool("her_computer_task_status")
    assert "离线模式" in vo.t_call_tool(
        "her_computer_task_start", {"goal": "x"})


def test_background_task_status_empty_and_unknown(monkeypatch):
    _reset_bg(monkeypatch)
    assert "暂无后台桌面任务" in vo.t_her_computer_task_status()
    assert "未找到后台桌面任务" in vo.t_her_computer_task_status("desk-missing")
    assert "需要任务目标" in vo.t_her_computer_task_start("")


def _timing_entries(tmp_path):
    path = tmp_path / "her_task_timings.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _fake_timing_clock(monkeypatch):
    clock = {"t": 10.0}

    def fake_clock():
        clock["t"] += 0.125
        return clock["t"]

    monkeypatch.setattr(vo, "_her_task_clock", fake_clock)


def test_task_timing_log_command_stages_and_no_secrets(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    _fake_timing_clock(monkeypatch)
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({
            "mode": "command", "reason": "命令完成",
            "commands": ["echo secret-token"],
            "checks": ["test -f /tmp/her_ok"], "summary": "命令完成",
        }, ensure_ascii=False),
    )

    def fake_ssh(script, timeout=30, connect_timeout=10):
        return _result(0, b"hi\n")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture",
                        lambda: (_ for _ in ()).throw(AssertionError("no capture")))
    monkeypatch.setattr(vo, "_her_desktop_vision_call",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no vision")))

    out = vo.t_her_computer_task("耗时命令任务", 3)

    assert "命令模式" in out
    entries = _timing_entries(tmp_path)
    stages = [e["stage"] for e in entries]
    assert {"route", "normalize", "confirm", "command", "check", "total"} <= set(stages)
    assert all(isinstance(e["wall_ms"], int) and e["wall_ms"] >= 0
               for e in entries)
    assert entries[-1]["stage"] == "total"
    assert entries[-1]["outcome"] == "done"
    assert entries[-1]["mode"] == "command"
    assert entries[-1]["wall_ms"] > 0
    cmd_entry = next(e for e in entries if e["stage"] == "command")
    assert cmd_entry["action"] == "echo"
    assert cmd_entry["outcome"] == "rc=0"
    raw = (tmp_path / "her_task_timings.jsonl").read_text(encoding="utf-8")
    assert "secret-token" not in raw


def test_task_timing_log_vision_stages(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    _fake_timing_clock(monkeypatch)
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({"mode": "vision", "reason": "看屏幕",
                                   "commands": [], "checks": []},
                                  ensure_ascii=False),
    )
    shot = str(tmp_path / "shot.png")
    monkeypatch.setattr(vo, "_her_computer_capture", lambda: (shot, ""))
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p, *a, **k: p)

    def fake_vision(prompt, image_path):
        if "验收员" in prompt:
            return json.dumps({"done": True, "observation": "ok",
                               "summary": "视觉完成"}, ensure_ascii=False)
        return json.dumps({"observation": "obs", "plan": "done",
                           "action": "done", "summary": "done"},
                          ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("看屏幕任务", 2)

    assert "视觉完成" in out
    entries = _timing_entries(tmp_path)
    stages = {e["stage"] for e in entries}
    assert {"route", "capture", "annotate", "vision", "verify", "total"} <= stages
    assert entries[-1]["stage"] == "total"
    assert entries[-1]["outcome"] == "done"
    assert entries[-1]["mode"] == "vision"
    steps = {e.get("step") for e in entries if e["stage"] == "vision"}
    assert steps == {1}


def test_task_timing_log_pending_confirm_keeps_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    _fake_timing_clock(monkeypatch)
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({
            "mode": "command", "reason": "删除",
            "commands": ["rm /tmp/her-x"],
            "checks": ["test -e /tmp/her-x"], "summary": "删除",
        }, ensure_ascii=False),
    )
    monkeypatch.setattr(vo, "_her_desktop_ssh",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh")))

    out = vo.t_her_computer_task("删除任务", 2)

    assert "任务待确认" in out
    entries = _timing_entries(tmp_path)
    assert any(e["stage"] == "confirm" and e["outcome"] == "pending"
               for e in entries)
    assert not any(e["stage"] in ("command", "check") for e in entries)
    assert entries[-1]["stage"] == "total"
    assert entries[-1]["outcome"] == "confirm"
    data = vo._her_memory_load()
    assert isinstance(data.get("pending_confirm"), dict)


def test_task_timing_log_rotates(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_TASK_TIMING_MAX_BYTES", 200)
    monkeypatch.setattr(vo, "_HER_TASK_TIMING_KEEP_LINES", 3)
    for i in range(10):
        vo._her_task_timing_log("t1", "目标", "stage", i)
    entries = _timing_entries(tmp_path)
    assert len(entries) == 3
    assert [e["wall_ms"] for e in entries] == [7, 8, 9]


def test_background_task_status_shows_elapsed(monkeypatch):
    _reset_bg(monkeypatch)
    notes = []
    seen_jobs = []

    def fake_task(goal, max_steps=8):
        seen_jobs.append(vo._her_task_local_job_id())
        time.sleep(0.02)
        return "任务完成（1步）：后台完成"

    monkeypatch.setattr(vo, "t_her_computer_task", fake_task)
    _mock_bg_local_notify(monkeypatch, notes)

    out = vo.t_her_computer_task_start("耗时后台任务", 2)
    job_id = _job_id_from(out)
    assert "耗时：" in vo.t_her_computer_task_status(job_id)
    status_text = _wait_status(job_id, "已发送本地通知")
    job = vo._HER_BG_TASKS[job_id]
    assert seen_jobs == [job_id]
    assert job["elapsed_ms"] >= 10
    assert f"耗时：{vo._her_format_ms(job['elapsed_ms'])}" in status_text
    assert vo._her_format_ms(999) == "999ms"
    assert vo._her_format_ms(1500) == "1.50s"
    assert vo._her_format_ms(65000) == "1m5.0s"


def test_background_task_idempotency_key(monkeypatch):
    _reset_bg(monkeypatch)
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务完成：ok")
    monkeypatch.setattr(vo, "_her_local_notify",
                        lambda text="": "已发送本地通知")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": "已发送远端通知")

    out1 = vo.t_her_computer_task_start("任务", 2, idempotency_key="key1")
    out2 = vo.t_her_computer_task_start("任务2", 2, idempotency_key="key1")

    assert "已启动后台桌面任务" in out1
    assert "已存在后台桌面任务" in out2
    assert "幂等" in out2


def test_background_task_cancel_without_stop_file(monkeypatch, tmp_path):
    _reset_bg(monkeypatch)
    stop_file = tmp_path / "stop"
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(stop_file))
    started = threading.Event()

    def fake_task(goal, max_steps=8):
        started.set()
        job_id = vo._her_task_local_job_id()
        while not vo._HER_BG_TASKS[job_id].get("cancel_requested"):
            time.sleep(0.01)
        return "任务已停止：用户请求取消。"

    monkeypatch.setattr(vo, "t_her_computer_task", fake_task)
    monkeypatch.setattr(vo, "_her_local_notify", lambda text="": "已发送本地通知")
    monkeypatch.setattr(vo, "t_her_computer_notify", lambda text="": "已发送远端通知")

    out = vo.t_her_computer_task_start("取消任务", 2)
    job_id = _job_id_from(out)
    assert started.wait(1)
    assert not stop_file.exists()

    cancel_out = vo.t_her_computer_task_cancel(job_id)
    assert "已请求取消" in cancel_out
    assert not stop_file.exists()

    status_text = _wait_status(job_id, "已停止")
    assert "状态：已停止" in status_text
    assert not stop_file.exists()


def test_background_task_cancel_missing_job(monkeypatch):
    _reset_bg(monkeypatch)
    assert "未找到" in vo.t_her_computer_task_cancel("nope")


def test_permission_scopes_guard_and_setter(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH",
                        str(tmp_path / "her_permission_scopes.json"))
    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        assert "observe" in vo.t_her_computer_permission_scopes(action="get")
        assert "无效" in vo.t_her_computer_permission_scopes(scopes="nope", action="set")
        vo.t_her_computer_permission_scopes(scopes=[], action="set")
        assert "权限不足" in vo.t_her_computer_act(
            {"action": "click", "x": 1, "y": 2})
        assert "权限不足" in vo.t_her_computer_act(
            {"action": "windows"})
        assert "权限不足" in vo.t_her_computer_instant_command("echo hi")
        assert "权限不足" in vo.t_her_computer_task("目标")
        assert "权限不足" in vo.t_her_computer_task_start("目标")
        assert "权限不足" in vo.t_her_computer_file_read("/tmp/x")
        assert "权限不足" in vo.t_her_computer_file_write("/tmp/x", "a")
        vo.t_her_computer_permission_scopes(scopes="act task file observe system", action="set")
        assert "act" in vo.t_her_computer_permission_scopes(action="get")
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)


def test_permission_scope_lock_exists():
    import threading
    assert isinstance(vo._HER_PERMISSION_LOCK, type(threading.Lock()))


def test_stop_resume_guard_without_system_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH",
                        str(tmp_path / "her_permission_scopes.json"))
    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        vo.t_her_computer_permission_scopes(
            scopes=[s for s in original if s != "system"], action="set")
        assert "权限不足" in vo.t_her_computer_stop("test")
        assert "权限不足" in vo.t_her_computer_resume()
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)


def test_permission_scopes_persistence_round_trip(monkeypatch, tmp_path):
    path = tmp_path / "her_permission_scopes.json"
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH", str(path))
    original = set(vo._HER_PERMISSION_SCOPES)
    original_audit = list(vo._HER_PERMISSION_AUDIT)
    try:
        assert "已设置" in vo.t_her_computer_permission_scopes(scopes="observe act", action="set")
        assert path.exists()
        saved = json.load(open(path, encoding="utf-8"))
        assert set(saved["permission_scopes"]) == {"observe", "act"}

        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)
        vo._HER_PERMISSION_AUDIT.clear()
        vo._her_permission_scopes_load()
        assert vo.t_her_computer_permission_scopes(action="get") == "当前权限范围：act, observe"
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)
        vo._HER_PERMISSION_AUDIT[:] = original_audit


def test_permission_profile_apply_and_list(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH",
                        str(tmp_path / "her_permission_scopes.json"))
    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        out = vo.t_her_computer_permission_scopes(action="profile", profile="")
        assert "readonly" in out
        assert "已应用" in vo.t_her_computer_permission_scopes(action="profile", profile="operator")
        assert "act" in vo.t_her_computer_permission_scopes(action="get")
        assert "FAIL" in vo.t_her_computer_permission_scopes(action="profile", profile="nope")
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)


def test_search_conversation_recent_and_keyword(monkeypatch):
    turns = [
        {"role": "user", "content": "hello world"},
        {"role": "assistant", "content": "hi there"},
        {"role": "user", "content": "goodbye"},
    ]
    monkeypatch.setattr(vo, "load_conversation_turns", lambda: list(turns))

    out = vo.t_search_conversation()
    assert "最近 3 条对话" in out
    assert "hello world" in out

    out2 = vo.t_search_conversation("hello")
    assert "有关" in out2
    assert "用户" in out2
    assert "hello world" in out2

    out3 = vo.t_search_conversation("zzz")
    assert "没找到" in out3

    out4 = vo.t_search_conversation("", limit=2)
    assert "最近 2 条对话" in out4

    # limit clamp
    out5 = vo.t_search_conversation("hello", limit=0)
    assert "有关" in out5


def test_search_conversation_empty_turns(monkeypatch):
    monkeypatch.setattr(vo, "load_conversation_turns", lambda: [])
    assert "暂无对话记录" in vo.t_search_conversation()
    assert "没找到" in vo.t_search_conversation("x")


def test_permission_audit_empty_and_records(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH",
                        str(tmp_path / "her_permission_scopes.json"))
    original = set(vo._HER_PERMISSION_SCOPES)
    original_audit = list(vo._HER_PERMISSION_AUDIT)
    try:
        vo._HER_PERMISSION_AUDIT.clear()
        assert "无权限范围变更记录" in vo.t_her_computer_permission_scopes(action="audit", audit=True)
        vo.t_her_computer_permission_scopes(scopes="observe act", action="set")
        out = vo.t_her_computer_permission_scopes(action="audit", audit=True)
        assert "act, observe" in out
        out2 = vo.t_her_computer_permission_scopes(action="audit", audit=True, limit=1)
        assert "act, observe" in out2
        # limit clamp (0 -> default 20, still contains record)
        assert "act, observe" in vo.t_her_computer_permission_scopes(action="audit", audit=True, limit=0)
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)
        vo._HER_PERMISSION_AUDIT[:] = original_audit


def test_replay_error_paths(tmp_path):
    assert "FAIL 无法读取夹具" in vo.t_her_computer_replay(
        str(tmp_path / "nope.json"))

    path = tmp_path / "x.json"
    path.write_text(json.dumps({"max_steps": 1}), encoding="utf-8")
    assert "FAIL 夹具缺少 goal" in vo.t_her_computer_replay(str(path))

    path2 = tmp_path / "y.json"
    path2.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert "FAIL 夹具必须是 JSON 对象" in vo.t_her_computer_replay(str(path2))


def test_replay_bench_paths(tmp_path):
    import json
    fx = {"goal": "bench", "max_steps": 1,
         "vision": [{"observation": "o", "plan": "p", "action": "done",
                    "summary": "ok"}]}
    path = tmp_path / "one.json"
    path.write_text(json.dumps(fx), encoding="utf-8")
    out = vo.t_her_computer_replay(str(path), bench=True)
    assert "回放基准（1 个夹具）" in out
    assert "1/1 通过" in out
    assert "one.json" in out

    assert "FAIL 路径不存在" in vo.t_her_computer_replay(
        str(tmp_path / "nope"), bench=True)

    d = tmp_path / "empty"
    d.mkdir()
    assert "FAIL 未找到 JSON 夹具" in vo.t_her_computer_replay(str(d), bench=True)

    assert "需要夹具文件或目录路径" in vo.t_her_computer_replay("", bench=True)


def test_new_tools_registered():
    assert "search_conversation" in vo.TOOL_RUNNERS
    assert "her_computer_replay" in vo.TOOL_RUNNERS
    assert "her_computer_permission_scopes" in vo.TOOL_RUNNERS
    assert "her_computer_replay_bench" not in vo.TOOL_RUNNERS
    assert "her_computer_permission_profile" not in vo.TOOL_RUNNERS
    assert "her_computer_permission_audit" not in vo.TOOL_RUNNERS


def test_permission_profile_invalid_and_list(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_PERMISSION_PATH",
                        str(tmp_path / "her_permission_scopes.json"))
    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        out = vo.t_her_computer_permission_scopes(action="profile", profile="")
        assert "readonly" in out
        assert "operator" in out
        assert "admin" in out
        assert "FAIL" in vo.t_her_computer_permission_scopes(action="profile", profile="nope")
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)
