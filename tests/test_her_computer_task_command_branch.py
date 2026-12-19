"""her_computer_task 命令分支的聚焦回归测试。"""
from __future__ import annotations

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def _result(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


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


def test_her_computer_task_command_mode_success(monkeypatch):
    """命令模式成功时执行命令与校验命令，不截图、不调视觉模型。"""
    monkeypatch.setattr(
        vo,
        "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "用 shell 稳定完成",
                "commands": ["echo hi"],
                "checks": ["test -f /tmp/her_ok"],
                "summary": "命令完成",
            },
            ensure_ascii=False,
        ),
    )

    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(0, b"hi\n")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(
        vo, "_her_computer_capture", lambda: (_ for _ in ()).throw(AssertionError("no capture"))
    )
    monkeypatch.setattr(
        vo, "_her_desktop_vision_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no vision"))
    )

    out = vo.t_her_computer_task("稳定命令任务", 4)

    assert "命令模式" in out
    assert "命令完成" in out
    assert ssh_calls == ["echo hi", "test -f /tmp/her_ok"]


def test_her_computer_task_command_check_failure_falls_back_to_visual(monkeypatch):
    """命令执行成功但校验失败时，转入视觉循环并重新截图。"""
    monkeypatch.setattr(
        vo,
        "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "校验失败",
                "commands": ["echo hi"],
                "checks": ["false"],
                "summary": "x",
            },
            ensure_ascii=False,
        ),
    )

    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        if script.strip() == "echo hi":
            return _result(0, b"hi\n")
        return _result(1, b"")

    captures = []

    def fake_capture():
        captures.append(f"/tmp/fallback_{len(captures) + 1}.png")
        return captures[-1], ""

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_desktop_vision_call", _vision_done)

    out = vo.t_her_computer_task("校验失败回退", 2)

    assert "转入视觉循环" in out
    assert "视觉完成" in out
    assert captures == ["/tmp/fallback_1.png"]
    assert ssh_calls == ["echo hi", "false"]


def test_her_computer_task_vision_routing(monkeypatch):
    """规划器选择 vision 时，不执行命令分支，直接走视觉循环。"""
    monkeypatch.setattr(
        vo,
        "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {"mode": "vision", "reason": "需要看屏幕", "commands": [], "checks": []},
            ensure_ascii=False,
        ),
    )

    captures = []

    def fake_capture():
        captures.append(f"/tmp/vision_{len(captures) + 1}.png")
        return captures[-1], ""

    monkeypatch.setattr(
        vo, "_her_desktop_ssh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh"))
    )
    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_desktop_vision_call", _vision_done)

    out = vo.t_her_computer_task("需要看屏幕", 1)

    assert "视觉完成" in out
    assert captures == ["/tmp/vision_1.png"]


def test_her_task_command_ok_blocks_obfuscation():
    """常见绕过写法都应被命令安全过滤器拦截。"""
    blocked = [
        "a=rm; $a -rf /",
        r"r\m -rf /",
        "bash -c 'rm -rf /'",
        "python3 -c 'import os; os.system(\"rm -rf /\")'",
        "eval rm -rf /",
        "env rm -rf /",
        "xargs rm -rf",
        "find / -delete",
        "echo $HOME",
        "echo ${PATH}",
        "rm -r -f /",
        "echo ok && rm -rf /",
        "echo `rm -rf /`",
        "echo $(rm -rf /)",
    ]
    for cmd in blocked:
        assert vo._her_task_command_ok(cmd), cmd


def test_her_task_command_ok_allows_safe_commands():
    """正常命令和校验命令不应被误拦。"""
    allowed = [
        "echo hi",
        "printf 'ok' > /tmp/x",
        'test "$(cat /tmp/x)" = "ok"',
        "wc -c < /tmp/x",
    ]
    for cmd in allowed:
        assert not vo._her_task_command_ok(cmd), cmd


def test_her_task_command_ok_blocks_nested_shell_bypasses():
    """嵌套在命令替换或反引号里的非允许命令也必须被拦截。"""
    blocked = [
        "echo $(bash -c 'rm -rf /')",
        "echo `python3 -c 'print(1)'`",
        "echo $(eval rm -rf /)",
        "echo $(rm -rf /)",
        "echo `rm -rf /`",
    ]
    for cmd in blocked:
        assert vo._her_task_command_ok(cmd), cmd

    # cat 在允许列表内，因此嵌套 cat 不应被误拦。
    assert not vo._her_task_command_ok("printf '%s' $(cat /etc/passwd)")


def test_her_task_command_ok_allowlist_rejects_unknown_commands():
    """不在允许列表里的命令应转视觉循环，而不是执行。"""
    assert vo._her_task_command_ok("curl https://example.com")
    assert vo._her_task_command_ok("wget https://example.com")
    assert vo._her_task_command_ok("systemctl restart ssh")


def test_her_task_command_ok_handles_timeout_prefix():
    """只解包 timeout N command，并继续校验内部命令。"""
    assert not vo._her_task_command_ok("timeout 30 lynx -dump https://example.com")
    assert not vo._her_task_command_ok("timeout 30s echo ok")
    assert vo._her_task_command_ok("timeout 30 curl https://example.com")
    assert vo._her_task_command_ok("timeout -s KILL 30 lynx https://example.com")
    assert vo._her_task_command_ok("timeout 30")


def test_her_task_command_risk_detection():
    for cmd in [
        "rm /tmp/x",
        "timeout 30 rm /tmp/x",
        "nohup rm /tmp/x",
        "setsid rm /tmp/x",
        "setsid -f rm /tmp/x",
        "nohup timeout 30 rm /tmp/x",
        "nohup timeout 30 setsid xterm -e rm /tmp/x",
        "xterm -e rm /tmp/x",
        "xterm -e'rm /tmp/x'",
        "xterm -title test -e rm /tmp/x",
        "tilix -e rm /tmp/x",
        "tilix -e'rm /tmp/x'",
        "tilix --command='rm /tmp/x'",
        "scrot -e 'rm /tmp/x' /tmp/a.png",
        "scrot -S 'rm /tmp/x' /tmp/a.png",
        "scrot -e'rm /tmp/x' /tmp/a.png",
        "cat <(rm /tmp/x)",
        "echo new > /tmp/existing",
        "echo new >| /tmp/existing",
        "echo new &>/tmp/existing",
        "echo new 2>/tmp/existing",
        "awk 'BEGIN{system(\"rm /tmp/x\")}'",
        "sed '1e rm /tmp/x'",
        "sed -i 's/a/b/' /tmp/x",
        "cp /tmp/a /tmp/b",
        "tee /tmp/x",
        "chmod 600 /tmp/x",
    ]:
        assert vo._her_task_command_risk(cmd), cmd
    for cmd in [
        "cat /tmp/x",
        "test -e /tmp/x",
        "echo hi >/dev/null",
        "echo hi 2>/dev/null",
        "echo hi >> /tmp/x",
        "nohup echo ok",
        "setsid -f echo ok",
        "xterm -title test",
        "xterm -e echo ok",
        "xterm -e'echo ok'",
        "tilix -e echo ok",
        "tilix -e'echo ok'",
        "tilix --command='echo ok'",
        "scrot /tmp/a.png",
        "scrot -e 'echo ok' /tmp/a.png",
    ]:
        assert not vo._her_task_command_risk(cmd), cmd


def test_her_task_redirection_risk_only_existing_or_sensitive():
    assert not vo._her_task_command_risk(
        "echo hi > /tmp/new.txt", lambda p: False)
    assert vo._her_task_command_risk(
        "echo hi > /tmp/old.txt", lambda p: True)
    assert vo._her_task_command_risk(
        "echo hi > /usr/local/new.txt", lambda p: False)
    assert vo._her_task_command_risk(
        "echo hi > ~/new.txt", lambda p: False)
    assert vo._her_task_command_risk(
        "echo hi > ../etc/passwd", lambda p: False)
    assert not vo._her_task_command_risk(
        "echo hi > /dev/null", lambda p: True)
    assert not vo._her_task_command_risk(
        "echo hi >> /tmp/old.txt", lambda p: True)


def test_command_mode_redirection_new_file_no_confirm(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "写新文件",
                "commands": ["echo hi > /tmp/her_new.txt"],
                "checks": ["test -f /tmp/her_new.txt"],
                "summary": "已写入新文件",
            },
            ensure_ascii=False,
        ),
    )
    calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        calls.append(script.strip())
        if script.strip() == "test -e /tmp/her_new.txt":
            return _result(1)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(
        vo, "_her_computer_capture",
        lambda: (_ for _ in ()).throw(AssertionError("no capture")),
    )
    out = vo.t_her_computer_task("写新文件", 4)
    assert "任务完成（命令模式" in out
    assert "任务待确认" not in out
    assert vo._her_memory_load().get("pending_confirm") is None
    assert calls[0] == "test -e /tmp/her_new.txt"
    assert "echo hi > /tmp/her_new.txt" in calls


def test_command_mode_redirection_existing_requires_confirm(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "覆盖旧文件",
                "commands": ["echo hi > /tmp/her_old.txt"],
                "checks": ["test -f /tmp/her_old.txt"],
                "summary": "已覆盖",
            },
            ensure_ascii=False,
        ),
    )
    calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        calls.append(script.strip())
        if script.strip() == "test -e /tmp/her_old.txt":
            return _result(0)
        raise AssertionError("must not execute before confirm")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    out = vo.t_her_computer_task("覆盖旧文件", 4)
    assert "任务待确认（敏感动作）：输出重定向覆盖" in out
    assert isinstance(vo._her_memory_load().get("pending_confirm"), dict)
    assert calls == ["test -e /tmp/her_old.txt"]
    assert "取消" in vo.t_her_computer_confirm(False)


def test_command_mode_redirection_sensitive_path_requires_confirm(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "写系统路径",
                "commands": ["echo hi > /usr/local/her_test.txt"],
                "checks": ["test -f /usr/local/her_test.txt"],
                "summary": "已写入",
            },
            ensure_ascii=False,
        ),
    )
    calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        calls.append(script.strip())
        raise AssertionError("sensitive path should not need existence check")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    out = vo.t_her_computer_task("写系统路径", 4)
    assert "任务待确认（敏感动作）：输出重定向到敏感路径" in out
    assert "/usr/local/her_test.txt" in out
    assert isinstance(vo._her_memory_load().get("pending_confirm"), dict)
    assert calls == []
    assert "取消" in vo.t_her_computer_confirm(False)


def test_her_task_command_ok_unwraps_wrappers():
    """nohup/setsid 包装或 xterm/tilix -e 里的非允许命令必须拦截。"""
    blocked = [
        "nohup bash -c 'rm -rf /'",
        "setsid sh -c 'rm -rf /'",
        "nohup rm -rf /",
        "nohup timeout 30 curl https://example.com",
        "xterm -e bash -c 'rm -rf /'",
        "xterm -e curl https://example.com",
        "xterm -e",
        "tilix -e python3 -c 'print(1)'",
        "tilix -e'curl https://example.com'",
        "tilix -e",
        "tilix --command='bash -c id'",
        "scrot -e 'bash -c id'",
        "scrot -S 'curl https://example.com'",
        "scrot -e",
        "sort --compress-program='bash -c id' /tmp/a",
        "cat <(bash -c id)",
        "find /tmp -okdir id",
        "echo x &>/etc/passwd",
        "echo x 2>/etc/passwd",
        "echo x >|/etc/passwd",
    ]
    for cmd in blocked:
        assert vo._her_task_command_ok(cmd), cmd
    allowed = [
        "nohup echo ok",
        "setsid -f echo ok",
        "xterm -title test",
        "xterm -e echo ok",
        "xterm -e'echo ok'",
        "tilix -e echo ok",
        "tilix -e'echo ok'",
        "tilix --command='echo ok'",
        "scrot /tmp/a.png",
        "scrot -e 'echo ok' /tmp/a.png",
        "echo hi >/dev/null",
    ]
    for cmd in allowed:
        assert not vo._her_task_command_ok(cmd), cmd


def test_command_mode_wrapped_sensitive_requires_confirm(monkeypatch, tmp_path):
    """nohup/setsid 包装或 xterm/tilix -e 执行敏感命令也不能绕过确认门。"""
    mem_path = tmp_path / "memory.json"
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(mem_path))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    ssh_calls = []

    def fail_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script)
        raise AssertionError("pending confirm must not execute commands")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fail_ssh)
    for cmd in [
        "nohup rm /tmp/old.txt",
        "setsid -f rm /tmp/old.txt",
        "xterm -e rm /tmp/old.txt",
        "xterm -e'rm /tmp/old.txt'",
        "tilix --command='rm /tmp/old.txt'",
        "tilix -e'rm /tmp/old.txt'",
        "scrot -e 'rm /tmp/old.txt' /tmp/a.png",
        "cat <(rm /tmp/old.txt)",
        "nohup timeout 30 setsid xterm -e rm /tmp/old.txt",
    ]:
        if mem_path.exists():
            mem_path.unlink()
        monkeypatch.setattr(
            vo,
            "_her_desktop_text_call",
            lambda prompt, cmd=cmd: json.dumps(
                {
                    "mode": "command",
                    "reason": "删除临时文件",
                    "commands": [cmd],
                    "checks": ["test ! -e /tmp/old.txt"],
                    "summary": "已删除",
                },
                ensure_ascii=False,
            ),
        )
        out = vo.t_her_computer_task("删除临时文件", 4)
        assert "任务待确认（敏感动作）" in out, cmd
        assert "敏感命令 rm" in out, cmd
        assert isinstance(vo._her_memory_load().get("pending_confirm"), dict), cmd
        assert ssh_calls == [], cmd
        assert "取消" in vo.t_her_computer_confirm(False), cmd
        assert vo._her_memory_load().get("pending_confirm") is None, cmd


def test_command_mode_sensitive_requires_confirm_and_cancel(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "删除临时文件",
                "commands": ["rm /tmp/old.txt"],
                "checks": ["test ! -e /tmp/old.txt"],
                "summary": "已删除",
            },
            ensure_ascii=False,
        ),
    )
    ssh_calls = []

    def fail_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script)
        raise AssertionError("pending confirm must not execute commands")

    monkeypatch.setattr(vo, "_her_desktop_ssh", fail_ssh)
    out = vo.t_her_computer_task("删除临时文件", 4)
    assert "任务待确认（敏感动作）" in out
    assert "敏感命令 rm" in out
    assert ssh_calls == []
    assert isinstance(vo._her_memory_load().get("pending_confirm"), dict)
    assert "待确认敏感动作" in vo.t_her_computer_status()

    out = vo.t_her_computer_confirm(False)
    assert "取消" in out
    assert vo._her_memory_load().get("pending_confirm") is None
    assert ssh_calls == []


def test_command_mode_sensitive_confirm_executes_saved_plan(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps(
            {
                "mode": "command",
                "reason": "删除临时文件",
                "commands": ["rm /tmp/old.txt"],
                "checks": ["test ! -e /tmp/old.txt"],
                "summary": "已删除",
            },
            ensure_ascii=False,
        ),
    )
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    out = vo.t_her_computer_task("删除临时文件", 4)
    assert "任务待确认" in out
    assert ssh_calls == []

    out = vo.t_her_computer_confirm(True)
    assert "任务完成（命令模式，1条命令）" in out
    assert "已删除" in out
    assert ssh_calls == ["rm /tmp/old.txt", "test ! -e /tmp/old.txt"]
    data = vo._her_memory_load()
    assert data.get("pending_confirm") is None
    assert data["history"][-1]["status"] == "done"


def test_her_computer_confirm_without_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    assert "没有待确认" in vo.t_her_computer_confirm(True)


def _make_task_png(path, color="white"):
    from PIL import Image

    Image.new("RGB", (32, 18), color).save(path)
    return str(path)


def test_normalize_plan_rejects_bad_checks_duplicates_and_empty_summary():
    base = {"commands": ["echo hi"], "checks": ["test -f /tmp/her_ok"],
            "summary": "完成", "reason": "测试"}
    norm, bad = vo._her_task_normalize_plan(dict(base), 4)
    assert bad == ""
    assert norm["summary"] == "完成"

    for check in ["true", ":", "echo ok", "printf ok",
                  "test 1 -eq 1", "[ 1 = 1 ]", "timeout 5 true",
                  "test -z ''"]:
        _, bad = vo._her_task_normalize_plan(
            {"commands": ["echo hi"], "checks": [check], "summary": "完成"}, 4)
        assert "恒真校验" in bad, check

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["echo hi"],
         "checks": ["test -f /tmp/her_ok -a 1 -eq 1"],
         "summary": "完成"}, 4)
    assert bad == ""

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["echo hi", "echo  hi"],
         "checks": ["test -f /tmp/her_ok"], "summary": "完成"}, 4)
    assert "重复" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["echo hi"],
         "checks": ["test -f /tmp/her_ok", "test -f /tmp/her_ok"],
         "summary": "完成"}, 4)
    assert "重复" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["test -f /tmp/x"], "checks": ["test -f /tmp/x"],
         "summary": "完成"}, 4)
    assert "与命令相同" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["echo hi"], "checks": ["test -f /tmp/her_ok"],
         "summary": "  "}, 4)
    assert "summary" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["curl https://example.com"],
         "checks": ["test -f /tmp/her_ok"], "summary": "完成"}, 4)
    assert "允许列表" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["nohup rm -rf /"], "checks": ["test -f /tmp/her_ok"],
         "summary": "完成"}, 4)
    assert "危险操作" in bad

    _, bad = vo._her_task_normalize_plan(
        {"commands": ["echo hi"],
         "checks": ["test -f /tmp/her_ok", "test 1 -eq 1"],
         "summary": "完成"}, 4)
    assert "恒真校验" in bad


def test_plan_cache_skips_router_but_reruns_normalize_and_risk(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    route_calls = []

    def fake_text(prompt):
        route_calls.append(prompt)
        return json.dumps({
            "mode": "command", "reason": "写文件",
            "commands": ["echo hi > /tmp/her_cache.txt"],
            "checks": ["test -f /tmp/her_cache.txt"],
            "summary": "已写入",
        }, ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_text_call", fake_text)
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        if script.strip() == "test -e /tmp/her_cache.txt":
            return _result(1)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    norm_calls = []
    orig_norm = vo._her_task_normalize_plan

    def counting_norm(plan, max_steps):
        norm_calls.append(plan)
        return orig_norm(plan, max_steps)

    monkeypatch.setattr(vo, "_her_task_normalize_plan", counting_norm)
    risk_calls = []
    orig_risk = vo._her_task_command_risk

    def counting_risk(command, exists=None):
        risk_calls.append(command)
        return orig_risk(command, exists=exists)

    monkeypatch.setattr(vo, "_her_task_command_risk", counting_risk)

    out1 = vo.t_her_computer_task("缓存写文件", 4)
    assert "任务完成（命令模式" in out1
    assert len(route_calls) == 1
    calls_first = list(ssh_calls)
    norm_before = len(norm_calls)
    risk_before = len(risk_calls)

    out2 = vo.t_her_computer_task("缓存写文件", 4)
    assert "任务完成（命令模式" in out2
    assert len(route_calls) == 1
    assert len(norm_calls) > norm_before
    assert len(risk_calls) > risk_before
    assert ssh_calls == calls_first + calls_first
    assert "缓存写文件" in (vo._her_memory_load().get("plan_cache") or {})


def test_plan_cache_sensitive_still_requires_confirm(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    route_calls = []

    def fake_text(prompt):
        route_calls.append(prompt)
        return json.dumps({
            "mode": "command", "reason": "删除旧文件",
            "commands": ["rm /tmp/her_old.txt"],
            "checks": ["test ! -e /tmp/her_old.txt"],
            "summary": "已删除",
        }, ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_text_call", fake_text)
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)

    out = vo.t_her_computer_task("缓存删除", 4)
    assert "任务待确认（敏感动作）：敏感命令 rm" in out
    assert ssh_calls == []
    assert "任务完成" in vo.t_her_computer_confirm(True)
    assert ssh_calls == ["rm /tmp/her_old.txt", "test ! -e /tmp/her_old.txt"]
    assert len(route_calls) == 1

    out2 = vo.t_her_computer_task("缓存删除", 4)
    assert "任务待确认（敏感动作）：敏感命令 rm" in out2
    assert len(route_calls) == 1
    assert ssh_calls == ["rm /tmp/her_old.txt", "test ! -e /tmp/her_old.txt"]
    assert isinstance(vo._her_memory_load().get("pending_confirm"), dict)
    assert "取消" in vo.t_her_computer_confirm(False)


def test_judge_action_deterministic_outcomes():
    assert vo._her_task_judge_action("click", "FAIL 坐标无效", False)[0] == "failed"
    assert vo._her_task_judge_action("type", "输入超时", True)[0] == "failed"
    assert vo._her_task_judge_action("click", "已在远端桌面点击", False) == (
        "stale", "屏幕无变化")
    assert vo._her_task_judge_action("click", "已在远端桌面点击", True)[0] == "changed"
    outcome, note = vo._her_task_judge_action("windows", "Terminal\nFirefox", True)
    assert outcome == "ui"
    assert "Terminal Firefox" in note
    outcome, note = vo._her_task_judge_action("ui", "按钮 确定", False)
    assert outcome == "ui"
    assert "按钮 确定" in note


def test_done_checks_failure_rejects_done_without_vlm(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({
            "mode": "command", "reason": "命令失败后检查",
            "commands": ["echo hi"],
            "checks": ["test -f /tmp/her_missing"],
            "summary": "命令修复",
        }, ensure_ascii=False))
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(1)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture",
                        lambda: (str(tmp_path / "shot.png"), ""))
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p, *a, **k: p)
    vision_prompts = []

    def fake_vision(prompt, image_path):
        vision_prompts.append(prompt)
        if "验收员" in prompt:
            raise AssertionError("checks failed must not call vlm verify")
        return json.dumps({"observation": "ok", "plan": "done",
                           "action": "done", "summary": "done"},
                          ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("界面校验未通过任务", 1)

    assert "尚未确认完成" in out
    assert "校验未通过" in out
    assert ssh_calls == ["echo hi", "test -f /tmp/her_missing",
                         "test -f /tmp/her_missing"]
    assert len(vision_prompts) == 1


def test_vision_done_uses_checks_after_command_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({
            "mode": "command", "reason": "命令失败后检查",
            "commands": ["echo hi"],
            "checks": ["test -f /tmp/her_fixed"],
            "summary": "命令修复",
        }, ensure_ascii=False))
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        if script.strip() == "echo hi":
            return _result(1)
        return _result(0)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    monkeypatch.setattr(vo, "_her_computer_capture",
                        lambda: (str(tmp_path / "shot.png"), ""))
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p, *a, **k: p)
    vision_prompts = []

    def fake_vision(prompt, image_path):
        vision_prompts.append(prompt)
        if "验收员" in prompt:
            raise AssertionError("must use checks before vlm verify")
        return json.dumps({"observation": "ok", "plan": "done",
                           "action": "done", "summary": "视觉修复"},
                          ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("命令失败后视觉完成", 2)

    assert "任务完成" in out
    assert "视觉修复" in out
    assert ssh_calls == ["echo hi", "test -f /tmp/her_fixed"]
    assert len(vision_prompts) == 1


def test_old_frame_rejection_precedes_checks(monkeypatch, tmp_path):
    monkeypatch.setattr(vo, "_HER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(vo, "_HER_MEMORY_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "_HER_TASK_STOP_FILE", str(tmp_path / "stop"))
    monkeypatch.setattr(
        vo, "_her_desktop_text_call",
        lambda prompt: json.dumps({
            "mode": "command", "reason": "命令失败后检查",
            "commands": ["echo hi"],
            "checks": ["test -f /tmp/her_missing"],
            "summary": "命令修复",
        }, ensure_ascii=False))
    ssh_calls = []

    def fake_ssh(script, timeout=30, connect_timeout=10):
        ssh_calls.append(script.strip())
        return _result(1)

    monkeypatch.setattr(vo, "_her_desktop_ssh", fake_ssh)
    shots = []

    def fake_capture():
        path = _make_task_png(tmp_path / f"shot_{len(shots) + 1}.png")
        shots.append(path)
        return path, ""

    monkeypatch.setattr(vo, "_her_computer_capture", fake_capture)
    monkeypatch.setattr(vo, "_her_computer_annotate", lambda p, *a, **k: p)
    vision_prompts = []

    def fake_vision(prompt, image_path):
        vision_prompts.append(prompt)
        if "验收员" in prompt:
            raise AssertionError("old frame must not call vlm verify")
        return json.dumps({"observation": "ok", "plan": "done",
                           "action": "done", "summary": "done"},
                          ensure_ascii=False)

    monkeypatch.setattr(vo, "_her_desktop_vision_call", fake_vision)

    out = vo.t_her_computer_task("旧帧校验任务", 2)

    assert "尚未确认完成" in out
    assert "屏幕自上次验收未变化" in out
    assert ssh_calls == ["echo hi", "test -f /tmp/her_missing"]
    assert all("验收员" not in p for p in vision_prompts)
