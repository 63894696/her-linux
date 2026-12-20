"""Background completion announcements and local UI state bridge."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


class _FakeSpeaker:
    def __init__(self):
        self.said = []
        self.statuses = []

    def say(self, text):
        self.said.append(text)
        self.statuses.append(vo.UI_STATE.get("status"))


def _setup_announce(monkeypatch, tmp_path, *, speaker=None):
    monkeypatch.setattr(vo, "_UI_ACTIVE", {"on": True})
    monkeypatch.setattr(vo, "UI_STATE", {
        "status": "idle", "history": [], "agent_line": "", "user_line": ""})
    monkeypatch.setattr(vo, "CONVERSATION_TURNS_FILE",
                        str(tmp_path / "conversation_turns.json"))
    monkeypatch.setattr(vo, "TURN_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_ANNOUNCE_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_ANNOUNCE_QUEUE", [])
    monkeypatch.setattr(vo, "ACTIVE_SPEAKER", speaker)
    monkeypatch.setattr(vo, "_HER_PLAYBACK_PENDING", False)
    monkeypatch.setattr(vo, "_HER_PLAYBACK_GEN", 0)
    monkeypatch.setattr(vo, "_HER_PLAYBACK_TIMEOUT", 60.0)
    monkeypatch.setattr(vo, "_HER_PLAYBACK_TIMEOUT_PER_CHAR", 0.4)
    monkeypatch.setattr(vo, "_HER_PLAYBACK_TIMEOUT_MAX", 600.0)
    monkeypatch.setattr(vo, "set_mic_muted", lambda _muted: None)


def test_announce_appends_ui_conversation_and_speaks_when_idle(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)

    text = vo._her_announce("桌面任务完成：后台任务。任务完成（1步）：后台完成")

    assert text
    assert speaker.said and "桌面任务完成" in speaker.said[0]
    assert speaker.statuses == ["speaking"]
    assert vo.UI_STATE["history"][-1]["text"] == text
    assert vo.UI_STATE["agent_line"] == text
    assert vo.UI_STATE["status"] == "idle"
    turns = json.loads((tmp_path / "conversation_turns.json").read_text(encoding="utf-8"))
    assert turns[-1]["role"] == "assistant"
    assert "桌面任务完成" in turns[-1]["content"]


def test_announce_busy_queues_until_turn_ends(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    vo.UI_STATE["status"] = "thinking"
    turn_file = tmp_path / "conversation_turns.json"
    vo.TURN_LOCK.acquire()
    try:
        text = vo._her_announce("后台进程 p1 已结束")
        assert text
        assert speaker.said == []
        assert vo.UI_STATE["history"] == []
        assert not turn_file.exists()
        assert [x["text"] for x in vo._HER_ANNOUNCE_QUEUE] == [text]
    finally:
        vo._release_turn()

    assert speaker.said == [text]
    assert speaker.statuses == ["speaking"]
    assert vo.UI_STATE["status"] == "idle"
    assert vo.UI_STATE["history"][-1]["text"] == text
    assert vo.UI_STATE["agent_line"] == text
    assert vo._HER_ANNOUNCE_QUEUE == []
    turns = json.loads(turn_file.read_text(encoding="utf-8"))
    assert turns[-1]["content"] == text


def test_announce_queue_is_fifo_after_turn_ends(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    vo.UI_STATE["status"] = "speaking"
    first = "后台进程 p1 已结束"
    second = "桌面任务完成：整理文件"
    vo.TURN_LOCK.acquire()
    try:
        vo._her_announce(first)
        vo._her_announce(second)
        assert speaker.said == []
        assert vo.UI_STATE["history"] == []
    finally:
        vo._release_turn()

    assert speaker.said == [first, second]
    assert [m["text"] for m in vo.UI_STATE["history"]] == [first, second]
    assert vo.UI_STATE["status"] == "idle"
    turns = json.loads((tmp_path / "conversation_turns.json").read_text(encoding="utf-8"))
    assert [t["content"] for t in turns] == [first, second]


def test_deferred_turn_waits_for_playback_done(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    monkeypatch.setenv("HER_PLAYBACK_DONE_TIMEOUT", "0")
    vo.UI_STATE["status"] = "thinking"
    vo.TURN_LOCK.acquire()
    try:
        vo._her_announce("后台进程 p2 已结束")
        vo._release_turn(flush=False)
    except Exception:
        vo.TURN_LOCK.release()
        raise
    assert vo._HER_PLAYBACK_PENDING is True
    assert speaker.said == []
    assert len(vo._HER_ANNOUNCE_QUEUE) == 1

    vo._her_playback_done()

    assert vo._HER_PLAYBACK_PENDING is False
    assert speaker.said == ["后台进程 p2 已结束"]
    assert vo._HER_ANNOUNCE_QUEUE == []


def test_announce_during_pending_playback_stays_queued(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    monkeypatch.setenv("HER_PLAYBACK_DONE_TIMEOUT", "0")
    vo.TURN_LOCK.acquire()
    try:
        vo._release_turn(flush=False)
    except Exception:
        vo.TURN_LOCK.release()
        raise
    assert vo._HER_PLAYBACK_PENDING is True

    vo._her_announce("后台进程 p4 已结束")

    assert speaker.said == []
    assert not vo.UI_STATE["history"]
    assert len(vo._HER_ANNOUNCE_QUEUE) == 1

    vo._her_playback_done()

    assert speaker.said == ["后台进程 p4 已结束"]
    assert vo._HER_ANNOUNCE_QUEUE == []


def test_deferred_turn_timeout_flushes_without_playback_done(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    monkeypatch.setenv("HER_PLAYBACK_DONE_TIMEOUT", "0.1")
    vo.UI_STATE["status"] = "thinking"
    vo.TURN_LOCK.acquire()
    try:
        vo._her_announce("后台进程 p3 已结束")
        vo._release_turn(flush=False)
    except Exception:
        vo.TURN_LOCK.release()
        raise
    assert speaker.said == []
    deadline = time.time() + 2
    while time.time() < deadline and (
            not speaker.said or vo._HER_PLAYBACK_PENDING
            or vo.TURN_LOCK.locked() or vo._HER_ANNOUNCE_QUEUE):
        time.sleep(0.02)
    assert speaker.said == ["后台进程 p3 已结束"]
    assert vo._HER_PLAYBACK_PENDING is False
    assert vo._HER_ANNOUNCE_QUEUE == []


def test_playback_timeout_scales_with_reply_length(monkeypatch):
    monkeypatch.delenv("HER_PLAYBACK_DONE_TIMEOUT", raising=False)
    short = vo._her_playback_timeout_for(0)
    assert short == vo._HER_PLAYBACK_TIMEOUT
    assert short >= 60.0
    long = vo._her_playback_timeout_for(5000)
    assert long == vo._HER_PLAYBACK_TIMEOUT_MAX
    mid = vo._her_playback_timeout_for(500)
    assert mid == min(
        vo._HER_PLAYBACK_TIMEOUT_MAX,
        vo._HER_PLAYBACK_TIMEOUT + 500 * vo._HER_PLAYBACK_TIMEOUT_PER_CHAR)
    assert mid > short
    monkeypatch.setenv("HER_PLAYBACK_DONE_TIMEOUT", "0")
    assert vo._her_playback_timeout_for(500) == 0.0


def test_long_reply_timeout_does_not_flush_early(monkeypatch, tmp_path):
    speaker = _FakeSpeaker()
    _setup_announce(monkeypatch, tmp_path, speaker=speaker)
    monkeypatch.setenv("HER_PLAYBACK_DONE_TIMEOUT", "0.05")
    vo.UI_STATE["status"] = "thinking"
    vo.TURN_LOCK.acquire()
    try:
        vo._her_announce("后台进程 p5 已结束")
        vo._release_turn(flush=False, reply_chars=20)
    except Exception:
        vo.TURN_LOCK.release()
        raise
    assert vo._HER_PLAYBACK_PENDING is True
    time.sleep(0.3)
    assert vo._HER_PLAYBACK_PENDING is True
    assert speaker.said == []
    assert len(vo._HER_ANNOUNCE_QUEUE) == 1

    vo._her_playback_done()

    assert vo._HER_PLAYBACK_PENDING is False
    assert speaker.said == ["后台进程 p5 已结束"]
    assert vo._HER_ANNOUNCE_QUEUE == []


def test_background_task_announces_and_reports_running_work(monkeypatch, tmp_path):
    _setup_announce(monkeypatch, tmp_path)
    monkeypatch.setattr(vo, "_HER_BG_TASKS", {})
    monkeypatch.setattr(vo, "_HER_BG_TASK_LOCK", threading.Lock())
    monkeypatch.setattr(vo, "_HER_BG_JOB_SEQ", 0)
    monkeypatch.setattr(vo, "her_desktop_activity", lambda *a, **k: None)
    monkeypatch.setattr(vo, "_her_local_notify",
                        lambda text="": f"已发送本地通知：{text}")
    monkeypatch.setattr(vo, "t_her_computer_notify",
                        lambda text="": f"已发送远端通知：{text}")
    started = threading.Event()
    release = threading.Event()

    def fake_task(goal, max_steps=8):
        started.set()
        release.wait(2)
        return "任务完成（1步）：后台完成"

    monkeypatch.setattr(vo, "t_her_computer_task", fake_task)
    out = vo.t_her_computer_task_start("后台任务", 3)
    job_id = out.split("已启动后台桌面任务 ", 1)[1].split("：", 1)[0]
    assert started.wait(1)
    work = vo._bus_bg_runs()
    assert any(r["status"] == "running" and "桌面任务" in r["label"] for r in work)

    release.set()
    deadline = time.time() + 2
    while time.time() < deadline:
        if vo._HER_BG_TASKS[job_id]["status"] == "done" and vo.UI_STATE["history"]:
            break
        time.sleep(0.02)
    assert vo._HER_BG_TASKS[job_id]["status"] == "done"
    assert any("桌面任务完成" in str(m.get("text", ""))
               for m in vo.UI_STATE["history"])
    turns = json.loads((tmp_path / "conversation_turns.json").read_text(encoding="utf-8"))
    assert any(t["role"] == "assistant" and "桌面任务完成" in t["content"]
               for t in turns)
    assert not any(job_id in r["id"] for r in vo._bus_bg_runs())


def test_background_process_done_announcement_text(monkeypatch, tmp_path):
    _setup_announce(monkeypatch, tmp_path)

    vo._bg_announce_process_done(
        "p9", {"command": "echo hi", "output": "hi\n"}, 0)

    last = vo.UI_STATE["history"][-1]["text"]
    assert "后台进程 p9 已结束" in last
    assert "退出码 0" in last
    assert "输出：hi" in last


def test_background_process_reader_calls_completion_callback(monkeypatch):
    calls = []
    monkeypatch.setattr(
        vo, "_bg_announce_process_done",
        lambda key, info, rc: calls.append((key, rc, info.get("output"))))
    try:
        out = vo.t_start_process("printf done")
        assert "已启动后台进程" in out
        key = out.split()[1]
        deadline = time.time() + 3
        while time.time() < deadline and not calls:
            time.sleep(0.02)
        assert calls, "background process completion was not announced"
        assert calls[0][0] == key
        assert calls[0][1] == 0
        assert "done" in (calls[0][2] or "")
    finally:
        with vo._BG_LOCK:
            for k, info in list(vo._BG_PROCS.items()):
                info["stop_requested"] = True
                proc = info.get("proc")
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            vo._BG_PROCS.clear()
            vo._bg_persist_locked()


def test_import_with_nonempty_process_registry(tmp_path):
    source = os.path.dirname(os.path.abspath(vo.__file__))
    trae = tmp_path / "agents" / "trae"
    run_dir = trae / "runs" / "voice"
    run_dir.mkdir(parents=True)
    shutil.copyfile(os.path.join(source, "voice_orchestrator.py"),
                    trae / "voice_orchestrator.py")
    cache = trae / "__pycache__"
    cache.mkdir()
    (cache / "voice_orchestrator.cpython-313.pyc").write_bytes(b"bad")
    reg = [{"key": "p1", "pid": 99999999, "pid_start": "1",
            "command": "sleep 1"}]
    (run_dir / "process_registry.json").write_text(
        json.dumps(reg), encoding="utf-8")
    env = os.environ.copy()
    env.pop("HER_KEEP_PROCESSES", None)
    env["PYTHONPATH"] = os.pathsep.join([str(trae), source])
    proc = subprocess.run(
        [sys.executable, "-B", "-c",
         "import voice_orchestrator as v; print(v._pid_running(99999999))"],
        cwd=str(trae), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "False" in proc.stdout
    assert not (run_dir / "process_registry.json").exists()


def test_synth_bytes_falls_back_to_edge_when_bailian_fails(monkeypatch):
    spk = vo.Speaker("bailian:longanlingxi_v3.1", rate="-4%")

    def fail(_text):
        raise RuntimeError("FreeTierOnly 403")

    monkeypatch.setattr(spk, "_bailian_sse_events", fail)
    monkeypatch.setattr(spk, "_bl_cmd", lambda _args: ["bl.cmd"])
    monkeypatch.setattr(spk, "_edge_bytes",
                        lambda text: (b"ID3fake", "audio/mpeg"))
    data, mime = spk.synth_bytes("你好")
    assert data == b"ID3fake"
    assert mime == "audio/mpeg"


def test_synth_bytes_returns_nothing_when_all_tts_fails(monkeypatch):
    spk = vo.Speaker("bailian:longanlingxi_v3.1", rate="-4%")

    def fail(_text):
        raise RuntimeError("FreeTierOnly 403")

    monkeypatch.setattr(spk, "_bailian_sse_events", fail)
    monkeypatch.setattr(spk, "_bl_cmd", lambda _args: ["bl.cmd"])
    monkeypatch.setattr(spk, "_edge_bytes", fail)
    import pytest
    with pytest.raises(RuntimeError):
        spk.synth_bytes("你好")


def test_local_state_payload_preserves_agent_states(monkeypatch):
    monkeypatch.setattr(vo, "UI_STATE", {
        "status": "idle", "history": [], "agent_line": "你好", "user_line": ""})
    for state in ("idle", "listening", "thinking", "speaking"):
        vo.UI_STATE["status"] = state
        payload = vo.local_state_payload()
        assert payload["agent_state"] == state
        assert payload["agent_line"] == "你好"
    vo.UI_STATE["status"] = "unknown"
    assert vo.local_state_payload()["agent_state"] == "idle"


def test_bus_bg_runs_includes_running_desktop_and_process(monkeypatch):
    monkeypatch.setattr(vo, "_HER_BG_TASKS", {
        "desk-1": {"id": "desk-1", "goal": "长任务", "status": "running",
                   "started_ts": 1.0}})
    monkeypatch.setattr(vo, "_HER_BG_TASK_LOCK", threading.Lock())
    proc = types.SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(vo, "_BG_PROCS", {
        "p1": {"proc": proc, "command": "sleep 5", "started": 2.0}})
    runs = vo._bus_bg_runs()
    labels = " ".join(r["label"] for r in runs)
    assert "桌面任务：长任务" in labels
    assert "后台进程 p1：sleep 5" in labels

    vo._HER_BG_TASKS["desk-1"]["status"] = "done"
    proc.poll = lambda: 0
    assert vo._bus_bg_runs() == []


def test_omni_status_transitions(monkeypatch):
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ModuleNotFoundError:
            fake = types.ModuleType("aiohttp")
            fake.WSMsgType = types.SimpleNamespace(TEXT="TEXT", BINARY="BINARY")
            monkeypatch.setitem(sys.modules, "aiohttp", fake)
    import screen_realtime_voice as srv

    statuses = []

    def fake_ui_post(_url, _token, **payload):
        if "status" in payload:
            statuses.append(payload["status"])

    monkeypatch.setattr(srv, "ui_post", fake_ui_post)
    monkeypatch.setattr(srv, "log_event", lambda *a, **k: None)
    events = [
        {"type": "input_audio_buffer.speech_started"},
        {"type": "response.created"},
        {"type": "response.audio.delta",
         "delta": base64.b64encode(b"\x00\x00").decode()},
        {"type": "response.audio_transcript.done", "transcript": "好的"},
        {"type": "response.done", "response": {"output": []}},
    ]

    class FakeWS:
        def __init__(self):
            self.events = list(events)

        async def receive(self):
            if self.events:
                ev = self.events.pop(0)
                return types.SimpleNamespace(
                    type=srv.aiohttp.WSMsgType.TEXT,
                    data=json.dumps(ev, ensure_ascii=False))
            await asyncio.sleep(0.6)
            raise RuntimeError("closed")

        async def send_json(self, _payload):
            return None

    class FakePlayer:
        def __init__(self):
            self.calls = 0

        def write(self, _data):
            return None

        def speaking(self):
            self.calls += 1
            return self.calls <= 1

        def abort(self):
            return None

    state = {
        "audio_started": asyncio.Event(), "closed": False, "turns": 0,
        "last_user": "", "user_parts": [], "transcript_parts": [],
        "text_parts": [], "reply_emitted": False, "text_done": "",
        "audio_emitted": False, "status_seq": 0, "pending_calls": [],
        "done": asyncio.Event(),
    }
    args = types.SimpleNamespace(barge_in=False, wav="", once=False)
    asyncio.run(srv.reader(FakeWS(), FakePlayer(), state, args,
                           ("http://127.0.0.1:8740", "tok")))
    assert statuses == ["listening", "thinking", "speaking", "listening"]
