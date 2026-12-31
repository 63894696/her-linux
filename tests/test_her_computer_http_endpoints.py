"""her computer HTTP 接口的聚焦回归测试。"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import types
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(port, path, token, body=None):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}?token={token}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _get(port, path, token=None):
    url = f"http://127.0.0.1:{port}{path}"
    if token is not None:
        url += f"?token={token}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_auto_mode_http_toggle_and_aliases(monkeypatch, tmp_path):
    token = "autotoken"
    port = _free_port()
    state_file = tmp_path / "access_state.json"
    monkeypatch.setattr(vo, "OS1_DIST", str(tmp_path / "no-dist"))
    monkeypatch.setattr(vo, "_access_state_path", lambda: str(state_file))
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    monkeypatch.setitem(vo.BUS, "full_access", False)
    for key in ("auto", "auto_mode", "cua_auto"):
        monkeypatch.setitem(vo.BUS, key, False)
    monkeypatch.setitem(vo.CUA_AUTO, "on", False)
    monkeypatch.setitem(vo.CUA_STATE, "auto", False)

    vo.start_ui(port, on_talk=lambda: None, token=token)
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            _get(port, "/os1/auto", token)
            break
        except Exception:
            time.sleep(0.1)
    else:
        raise AssertionError("ui server did not start")

    # 未授权
    status, _ = _get(port, "/os1/auto")
    assert status == 401

    # 默认关闭
    status, body = _get(port, "/os1/auto", token)
    assert status == 200
    assert body == {"auto": False, "auto_mode": False, "cua_auto": False}

    # POST 开启
    status, body = _post(port, "/os1/auto", token, {"on": True})
    assert status == 200
    assert body["ok"] is True
    assert body["auto"] is True
    assert body["auto_mode"] is True
    assert body["cua_auto"] is True
    assert "已开启全自动模式" in body["reply"]
    assert vo.CUA_AUTO["on"] is True
    assert vo.CUA_STATE["auto"] is True
    for key in ("auto", "auto_mode", "cua_auto"):
        assert vo.BUS[key] is True
    assert json.loads(state_file.read_text()) == {
        "cua_auto": True, "full_access": False}

    # GET 别名和尾斜杠
    for path in ("/os1/auto", "/os1/auto/", "/os1/auto_mode",
                 "/os1/cua_auto", "/os1/automatic"):
        status, body = _get(port, path, token)
        assert status == 200
        assert body["auto"] is True
        assert body["cua_auto"] is True

    # 前缀相似路径不应命中自动模式路由
    status, _ = _get(port, "/os1/autofoo", token)
    assert status == 404

    # 界面紧急停止（revoke）必须联动退出全自动
    status, body = _post(port, "/os1/your-computer/revoke", token, {})
    assert status == 200
    assert vo.CUA_STATE["connected"] is False
    assert vo.CUA_AUTO["on"] is False
    assert vo.CUA_STATE["auto"] is False
    status, body = _get(port, "/os1/auto", token)
    assert body["auto"] is False
    # 恢复电脑操作后保持有界模式，不静默回到免确认
    status, body = _post(port, "/os1/your-computer/enable", token, {})
    assert status == 200
    assert vo.CUA_STATE["connected"] is True
    assert vo.CUA_AUTO["on"] is False

    # 内存清空后从磁盘恢复——信任边界：全自动不跨重启恢复，每次会话从有界模式开始
    vo.CUA_AUTO["on"] = False
    vo.CUA_STATE["auto"] = False
    with vo.BUS_LOCK:
        for key in ("auto", "auto_mode", "cua_auto"):
            vo.BUS[key] = False
    vo.restore_access_state()
    assert vo.CUA_AUTO["on"] is False
    assert vo.CUA_STATE["auto"] is False
    assert vo.BUS["auto"] is False

    # POST 别名字段关闭
    status, body = _post(port, "/os1/cua_auto", token, {"auto": False})
    assert status == 200
    assert body["auto"] is False
    assert "已关闭全自动模式" in body["reply"]
    assert vo.CUA_AUTO["on"] is False
    assert json.loads(state_file.read_text()) == {
        "cua_auto": False, "full_access": False}


def test_her_computer_http_endpoints(monkeypatch, tmp_path):
    token = "testtoken123"
    port = _free_port()

    # 避免 observe 真正截图
    img = tmp_path / "shot.png"
    img.write_bytes(b"")
    monkeypatch.setattr(vo, "_her_computer_capture", lambda: (str(img), ""))
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p: p)

    vo.start_ui(port, on_talk=lambda: None, token=token)

    # 等待服务启动
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            _post(port, "/os1/her-computer/act", token, {"action": "wait", "seconds": 0.2})
            break
        except Exception:
            time.sleep(0.2)

    # observe
    status, body = _post(port, "/os1/her-computer/observe", token, {})
    assert status == 200
    assert body["ok"] is True
    assert "result" in body

    # run_task 缺少 goal
    status, body = _post(port, "/os1/her-computer/run_task", token, {})
    assert status == 400
    assert "需要任务目标" in body["error"]

    # act wait
    status, body = _post(port, "/os1/her-computer/act", token, {"action": "wait", "seconds": 0.2})
    assert status == 200
    assert "已等待" in body["result"]

    # 未授权
    status, body = _post(port, "/os1/her-computer/observe", "wrong", {})
    assert status == 401


def test_her_computer_task_stream(monkeypatch, tmp_path):
    token = "streamtoken"
    port = _free_port()
    vo.start_ui(port, on_talk=lambda: None, token=token)
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            _post(port, "/os1/her-computer/act", token, {"action": "wait", "seconds": 0.1})
            break
        except Exception:
            time.sleep(0.2)

    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/os1/her-computer/task-stream?token={token}",
        data=json.dumps({"goal": ""}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            pass
        assert False, "expected 400"
    except urllib.error.HTTPError as e:
        assert e.code == 400
        body = json.loads(e.read() or b"{}")
        assert "需要任务目标" in body.get("error", "")

def test_her_computer_background_http_endpoints(monkeypatch, tmp_path):
    token = "bgtoken"
    port = _free_port()
    monkeypatch.setattr(vo, "_UI_ACTIVE", {"on": False})
    monkeypatch.setattr(vo, "UI_STATE", {
        "status": "idle", "history": [], "agent_line": "", "user_line": ""})
    monkeypatch.setattr(vo, "CONVERSATION_TURNS_FILE",
                        str(tmp_path / "conversation_turns.json"))
    monkeypatch.setattr(vo, "ACTIVE_SPEAKER", None)
    stop_file = tmp_path / "her-task-stop"
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(stop_file))
    monkeypatch.setattr(vo, "_HER_STOP_STATE", {"armed_at": 0.0})
    monkeypatch.setattr(vo, "_HER_STOP_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_BG_TASKS", {})
    monkeypatch.setattr(vo, "_HER_BG_TASK_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_BG_JOB_SEQ", 0)
    monkeypatch.setattr(vo, "t_her_computer_task",
                        lambda goal, max_steps=8: "任务完成：ok")
    monkeypatch.setattr(vo, "_her_local_notify",
                        lambda text="": f"已发送本地通知：{text}")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": f"已发送远端通知：{text}")

    vo.start_ui(port, on_talk=lambda: None, token=token)
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            _post(port, "/os1/her-computer/act", token,
                  {"action": "wait", "seconds": 0.1})
            break
        except Exception:
            time.sleep(0.2)

    # task-start
    status, body = _post(port, "/os1/her-computer/task-start", token,
                         {"goal": "后台任务", "max_steps": 2})
    assert status == 200
    assert "已启动后台桌面任务" in body["result"]
    job_id = body["result"].split("已启动后台桌面任务 ", 1)[1].split("：", 1)[0]

    # task-status until done
    deadline = time.time() + 5
    last = ""
    while time.time() < deadline:
        status, body = _post(port, "/os1/her-computer/task-status", token,
                             {"job_id": job_id})
        assert status == 200
        last = body["result"]
        if "已完成" in last:
            break
        time.sleep(0.05)
    assert "已完成" in last
    assert "任务完成：ok" in last

    # unknown task
    status, body = _post(port, "/os1/her-computer/task-status", token,
                         {"job_id": "desk-missing"})
    assert status == 200
    assert "未找到后台桌面任务" in body["result"]

    # stop needs two calls
    status, body = _post(port, "/os1/her-computer/stop", token, {})
    assert status == 200
    assert "第一次停止请求" in body["result"] or "2 秒内" in body["result"]
    status, body = _post(port, "/os1/her-computer/stop", token, {})
    assert status == 200
    assert "已请求停止" in body["result"]

    # invalid bodies
    status, body = _post(port, "/os1/her-computer/task-start", token, {})
    assert status == 400
    assert "需要任务目标" in body["error"]


def test_her_computer_instant_command_http_endpoint(monkeypatch, tmp_path):
    token = "cmdtoken"
    port = _free_port()
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(vo, "HER_DESKTOP_STATE", {
        "connected": True, "status": "ready", "recent": [], "cache": {}})
    calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        calls.append(script.strip())
        return types.SimpleNamespace(returncode=0, stdout=b"hi\n", stderr=b"")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "her_desktop_activity", lambda *a, **k: None)

    vo.start_ui(port, on_talk=lambda: None, token=token)
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            _post(port, "/os1/her-computer/act", token,
                  {"action": "wait", "seconds": 0.1})
            break
        except Exception:
            time.sleep(0.2)

    status, body = _post(port, "/os1/her-computer/command", token,
                         {"command": "echo hi", "timeout": 5})
    assert status == 200
    assert "命令完成" in body["result"]
    assert "hi" in body["result"]
    assert calls == ["echo hi"]

    status, body = _post(port, "/os1/her-computer/command", token, {})
    assert status == 400
    assert "需要命令" in body["error"]

    status, body = _post(port, "/os1/her-computer/command", token,
                         {"command": "rm /tmp/old.txt"})
    assert status == 200
    assert "不能即时执行" in body["result"]
