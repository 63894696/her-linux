"""持续看屏 + 语音对话原型（qwen3.8-omni-flash-realtime）。

一条 WebSocket 会话里同时：
  - 每秒发 1 帧屏幕截图（JPEG <= 190KB，1280x720 以内）
  - 持续送麦克风 16k PCM，服务端 VAD 自动断句并回答
  - 播放模型返回的 24k PCM 语音，并把用户/助手文字发到 her 界面

用法：
    python trae/screen_realtime_voice.py --play
    python trae/screen_realtime_voice.py --play --barge-in   # 戴耳机时开口打断
    python trae/screen_realtime_voice.py --wav test.wav --once --out reply.wav

her 里按 Ctrl+Alt+S 开关（见 voice_orchestrator.launch_screen_watch）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
import wave

import aiohttp
import sounddevice as sd
from PIL import Image, ImageGrab

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from realtime_voice import Player, log_event  # noqa: E402
from local_file_tools import (  # noqa: E402
    GENERAL_TOOL_HANDLERS, GENERAL_TOOLS, check_delete_path, classify_command,
    t_delete_path, t_run_command)

URL = ("wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
       "?model=qwen3.8-omni-flash-realtime")
KEY_FILE = os.path.join(HERE, "runs", "voice", "bailian_key.txt")
IN_RATE = 16000
AUDIO_CHUNK = 3200  # 100ms @ 16k 16bit mono
AUDIO_CHUNK_S = 0.1
FRAME_LIMIT = 190 * 1024
INSTRUCTIONS = (
    "你是灵犀，正在持续看用户的屏幕。用户说话时，结合当前屏幕内容用中文口语回答，"
    "一次最多两句话，简短自然。用户没说话时不要主动开口。"
    "你可以使用本机工具：read_file 读文件，list_dir 列目录，search_files 找文件，"
    "write_file 写文件，run_command 在 PowerShell 里执行命令（可运行 rea、git、python、"
    "node 等本机命令行工具）。用户提到本机工具、REA、逆向分析、源码、文件或命令时，"
    "直接调用工具去做，不要说自己不能访问本机或不能运行工具。"
    "run_command 默认在用户主目录执行，先用 --help 了解工具用法，命令不要超过 60 秒。"
    "拿到结果后用简短口语汇报关键结论；用户要求保存内容时用 write_file，并告诉用户保存路径。"
    "run_command 中有风险或写操作的命令会先在界面上弹出确认，用户点允许后才执行；"
    "如果工具返回未允许、已被拒绝或等待超时，不要重试或换命令绕过，直接告诉用户需要允许才能执行。"
    "删除文件或文件夹一律用 delete_path，不要用 run_command 删除。"
    "delete_path 每次都会先弹确认，允许后先把原文件备份到桌面「灵犀删除备份」再删除；"
    "完成后告诉用户删除了什么、备份在哪里、可以手动恢复或删除备份。")
TOOL_HANDLERS = GENERAL_TOOL_HANDLERS

# 屏幕帧处理统计（结束时写日志）
FRAME_STATS = {"frames": 0, "kb": 0.0, "capture_ms": 0.0, "compress_ms": 0.0}


def bailian_key() -> str:
    key = os.environ.get("BAILIAN_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def capture_frame(max_w: int = 1280, max_h: int = 720,
                  limit: int = FRAME_LIMIT) -> tuple[bytes, dict]:
    t0 = time.perf_counter()
    im = ImageGrab.grab()
    t1 = time.perf_counter()
    im = im.convert("RGB")
    if max(im.size) > max(max_w, max_h):
        im.thumbnail((max_w, max_h))
    data = b""
    for _ in range(10):
        for q in (85, 70, 55, 40, 30):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=True)
            if buf.tell() <= limit:
                data = buf.getvalue()
                break
        if data:
            break
        w, h = im.size
        im = im.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))))
    if not data:
        raise RuntimeError("屏幕帧压缩后仍超过 190KB")
    t2 = time.perf_counter()
    return data, {"capture_ms": (t1 - t0) * 1000,
                  "compress_ms": (t2 - t1) * 1000,
                  "kb": len(data) / 1024}


def ui_post(ui_url: str, token: str, **payload) -> None:
    if not ui_url:
        return
    try:
        q = urllib.parse.urlencode({"token": token})
        url = ui_url.rstrip("/") + "/api/screen_event?" + q
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except Exception:  # noqa: BLE001
        pass


async def _settle_listening(ui_url: str, token: str, player, state: dict,
                           seq: int) -> None:
    """播完本轮音频后再回到聆听，避免回应还没播完圆环就切走。"""
    for _ in range(300):
        if state.get("closed") or state.get("status_seq") != seq:
            return
        if not player.speaking():
            break
        await asyncio.sleep(0.1)
    if state.get("closed") or state.get("status_seq") != seq:
        return
    ui_post(ui_url, token, status="listening")


def read_wav_pcm(path: str) -> bytes:
    with wave.open(path, "rb") as wf:
        if (wf.getframerate() != IN_RATE or wf.getnchannels() != 1
                or wf.getsampwidth() != 2):
            raise SystemExit("wav 需要 16k 单声道 16bit")
        return wf.readframes(wf.getnframes())


def request_shell_confirm(ui_url: str, token: str, command: str,
                          cwd: str, reason: str, wait_s: int = 120,
                          title: str = "") -> tuple[bool, dict]:
    """请求 her 界面弹出命令确认，阻塞等待用户点允许/拒绝。"""
    if not ui_url:
        return False, {"error": "没有可用的确认界面"}
    q = urllib.parse.urlencode({"token": token})
    url = ui_url.rstrip("/") + "/api/shell_confirm?" + q
    body = json.dumps({"command": command, "cwd": cwd or "",
                       "reason": reason, "timeout_s": wait_s,
                       "title": title},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=wait_s + 10) as r:
            data = json.loads(r.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        return False, {"error": f"确认请求失败：{type(exc).__name__}"}
    return bool(data.get("allowed")), data


def delete_path_confirmed(path: str, *, ui_url: str = "", token: str = "") -> str:
    """删除文件/文件夹：先校验，再让用户在界面确认，允许后备份再删除。"""
    action, detail = check_delete_path(path)
    if action != "ok":
        return f"未删除：{detail}"
    target = detail
    shown = f'delete_path "{target}"'
    log_event("screen_confirm_ask", command=shown[:300], reason="删除操作（先备份）")
    ui_post(ui_url, token, role="assistant",
            text=f"删除 {target} 需要你确认，删除前会先备份到桌面「灵犀删除备份」。")
    allowed, info = request_shell_confirm(
        ui_url, token, shown, os.path.dirname(target),
        "删除前会先备份到桌面「灵犀删除备份」，可手动恢复",
        wait_s=120, title="允许删除这个文件/文件夹吗？")
    if not allowed:
        if info.get("expired"):
            why = "等待用户确认超时"
        elif info.get("error"):
            why = str(info.get("error"))
        else:
            why = "用户拒绝"
        log_event("screen_confirm_denied", command=shown[:300], detail=why[:120])
        return f"未删除：{why}。请告诉用户需要允许后才能删除。"
    log_event("screen_confirm_allowed", command=shown[:300])
    result = t_delete_path(target)
    log_event("screen_delete_result", path=target, result=str(result)[:200])
    return result


FULL_ACCESS_CACHE = {"ts": 0.0, "on": False, "ui_url": "", "token": ""}


def full_access_on(ui_url: str = "", token: str = "") -> bool:
    """查询 her 界面的完全访问开关（短时缓存）。"""
    if not ui_url:
        return False
    now = time.time()
    if (FULL_ACCESS_CACHE["ui_url"] == ui_url and FULL_ACCESS_CACHE["token"] == token
            and now - FULL_ACCESS_CACHE["ts"] < 2.0):
        return bool(FULL_ACCESS_CACHE["on"])
    try:
        q = urllib.parse.urlencode({"token": token})
        url = ui_url.rstrip("/") + "/os1/full_access?" + q
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8") or "{}")
        on = bool(data.get("full_access"))
    except Exception:  # noqa: BLE001
        on = False
    FULL_ACCESS_CACHE.update({"ts": now, "on": on, "ui_url": ui_url,
                             "token": token})
    return on


def run_command_confirmed(command: str, cwd: str = "", timeout_s: int = 60,
                          *, ui_url: str = "", token: str = "") -> str:
    """只读命令直接执行；有风险或写操作先经界面允许；删除走备份+确认；危险命令直接拒绝。

    完全访问模式下跳过确认卡片，但仍拦截破坏性黑名单并保留删除备份。"""
    action, reason = classify_command(command)
    if action == "blocked":
        return t_run_command(command, cwd=cwd, timeout_s=timeout_s)
    if action == "direct":
        return t_run_command(command, cwd=cwd, timeout_s=timeout_s)
    fa = full_access_on(ui_url, token)
    if action == "delete":
        if fa:
            # 跳过确认卡片，但仍先备份再删
            return t_delete_path(reason)
        return delete_path_confirmed(reason, ui_url=ui_url, token=token)
    if action == "delete_tool":
        return f"未执行：{reason}。请改用 delete_path 工具。"
    if fa:
        # 跳过确认卡片，直接执行
        return t_run_command(command, cwd=cwd, timeout_s=timeout_s)
    log_event("screen_confirm_ask", command=str(command)[:300], reason=reason)
    ui_post(ui_url, token, role="assistant",
            text=f"这条命令需要你确认：{str(command)[:200]}。请在界面上点允许或拒绝。")
    allowed, info = request_shell_confirm(
        ui_url, token, command, cwd, reason, wait_s=120)
    if not allowed:
        if info.get("expired"):
            detail = "等待用户确认超时"
        elif info.get("error"):
            detail = str(info.get("error"))
        else:
            detail = "用户拒绝"
        log_event("screen_confirm_denied", command=str(command)[:300],
                  detail=str(detail)[:120])
        return f"未执行命令：{detail}。请告诉用户需要允许后才能执行。"
    log_event("screen_confirm_allowed", command=str(command)[:300])
    return t_run_command(command, cwd=cwd, timeout_s=timeout_s)
    log_event("screen_confirm_ask", command=str(command)[:300], reason=reason)
    ui_post(ui_url, token, role="assistant",
            text=f"这条命令需要你确认：{str(command)[:200]}。请在界面上点允许或拒绝。")
    allowed, info = request_shell_confirm(
        ui_url, token, command, cwd, reason, wait_s=120)
    if not allowed:
        if info.get("expired"):
            detail = "等待用户确认超时"
        elif info.get("error"):
            detail = str(info.get("error"))
        else:
            detail = "用户拒绝"
        log_event("screen_confirm_denied", command=str(command)[:300],
                  detail=str(detail)[:120])
        return f"未执行命令：{detail}。请告诉用户需要允许后才能执行。"
    log_event("screen_confirm_allowed", command=str(command)[:300])
    return t_run_command(command, cwd=cwd, timeout_s=timeout_s)


async def stream_mic(ws, stop: threading.Event, player: Player,
                     barge_in: bool, state: dict) -> None:
    """持续送麦克风；助手说话时静音，避免回声被当成用户说话。"""
    q: queue.Queue[bytes] = queue.Queue(maxsize=200)

    def callback(indata, _frames, _time_info, _status):
        try:
            q.put_nowait(bytes(indata))
        except queue.Full:
            pass

    muted = False
    try:
        with sd.RawInputStream(samplerate=IN_RATE, channels=1, dtype="int16",
                               blocksize=640, callback=callback):
            while not stop.is_set():
                try:
                    part = q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if not barge_in and player.speaking():
                    if not muted:
                        muted = True
                        try:
                            await ws.send_json(
                                {"type": "input_audio_buffer.clear"})
                        except Exception:  # noqa: BLE001
                            return
                    continue
                muted = False
                try:
                    await ws.send_json({
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(part).decode()})
                except Exception:  # noqa: BLE001
                    return
                state["audio_started"].set()
                await asyncio.sleep(0.005)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[麦克风错误] {type(exc).__name__}: {str(exc)[:160]}",
              flush=True)
        log_event("screen_mic_error", error=str(exc)[:160])


async def stream_wav_loop(ws, pcm: bytes, stop: threading.Event,
                          state: dict) -> None:
    """测试用：把一段 wav 按实时速度送完，然后持续送静音。"""
    pos = 0
    speech_done = False
    zero = bytes(AUDIO_CHUNK)
    next_at = time.monotonic()
    try:
        while not stop.is_set():
            if not speech_done:
                part = pcm[pos:pos + AUDIO_CHUNK]
                pos += len(part)
                if not part:
                    speech_done = True
                    part = zero
            else:
                part = zero
            await ws.send_json({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(part).decode()})
            state["audio_started"].set()
            next_at += AUDIO_CHUNK_S
            delay = next_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = time.monotonic()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        return


async def frame_sender(ws, state: dict, args, stop: threading.Event) -> None:
    try:
        await asyncio.wait_for(state["audio_started"].wait(), timeout=15)
    except asyncio.TimeoutError:
        pass
    interval = 1.0 / max(0.2, args.fps)
    loop = asyncio.get_running_loop()
    next_at = loop.time()
    try:
        while not stop.is_set():
            jpg, metrics = await asyncio.to_thread(capture_frame)
            try:
                await ws.send_json({
                    "type": "input_image_buffer.append",
                    "image": base64.b64encode(jpg).decode()})
            except Exception:  # noqa: BLE001
                return
            FRAME_STATS["frames"] += 1
            FRAME_STATS["kb"] += metrics["kb"]
            FRAME_STATS["capture_ms"] += metrics["capture_ms"]
            FRAME_STATS["compress_ms"] += metrics["compress_ms"]
            next_at += interval
            delay = next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = loop.time()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log_event("screen_frame_error", error=str(exc)[:160])


async def reader(ws, player: Player, state: dict, args, ui: tuple) -> None:
    ui_url, token = ui
    handlers = dict(GENERAL_TOOL_HANDLERS)
    handlers["run_command"] = (
        lambda ui_url=ui_url, token=token, **kw:
        run_command_confirmed(ui_url=ui_url, token=token, **kw))
    handlers["delete_path"] = (
        lambda ui_url=ui_url, token=token, **kw:
        delete_path_confirmed(ui_url=ui_url, token=token, **kw))
    try:
        while True:
            m = await ws.receive()
            if m.type not in (aiohttp.WSMsgType.TEXT,
                              aiohttp.WSMsgType.BINARY):
                print("连接已关闭:", m.type.name, flush=True)
                state["closed"] = True
                break
            try:
                ev = json.loads(m.data)
            except Exception:  # noqa: BLE001
                continue
            typ = ev.get("type", "")
            if typ == "response.audio.delta":
                player.write(base64.b64decode(ev.get("delta") or ""))
                if not state.get("audio_emitted"):
                    state["audio_emitted"] = True
                    ui_post(ui_url, token, status="speaking")
            elif typ == "response.audio_transcript.delta":
                state["transcript_parts"].append(ev.get("delta") or "")
            elif typ == "response.text.delta":
                state["text_parts"].append(ev.get("delta") or "")
            elif typ == "response.audio_transcript.done":
                reply = ("".join(state["transcript_parts"]).strip()
                         or (ev.get("transcript") or "").strip()
                         or "".join(state["text_parts"]).strip())
                state["transcript_parts"].clear()
                if reply and not state["reply_emitted"]:
                    state["reply_emitted"] = True
                    state["turns"] += 1
                    print("助手:", reply, flush=True)
                    log_event("screen_turn",
                              user=state.get("last_user", "")[:200],
                              reply=reply[:300], brain="omni-realtime-screen")
                    ui_post(ui_url, token, role="assistant", text=reply)
            elif typ == "response.text.done":
                if ev.get("text"):
                    state["text_done"] = ev.get("text")
            elif typ == "conversation.item.input_audio_transcription.completed":
                text = (ev.get("transcript") or "").strip()
                if text:
                    state["user_parts"].append(text)
                    state["last_user"] = "".join(state["user_parts"])
            elif typ == "input_audio_buffer.speech_started":
                state["status_seq"] = state.get("status_seq", 0) + 1
                state["audio_emitted"] = False
                ui_post(ui_url, token, status="listening")
                if args.barge_in and player.speaking():
                    try:
                        await ws.send_json({"type": "response.cancel"})
                    except Exception:  # noqa: BLE001
                        pass
                    player.abort()
                    print("（打断）", flush=True)
            elif typ == "response.created":
                if state["user_parts"]:
                    combined = "".join(state["user_parts"]).strip()
                    state["user_parts"].clear()
                    state["last_user"] = combined
                    if combined:
                        print("用户:", combined, flush=True)
                        ui_post(ui_url, token, role="user", text=combined)
                state["reply_emitted"] = False
                state["text_done"] = ""
                state["text_parts"].clear()
                state["audio_emitted"] = False
                state["status_seq"] = state.get("status_seq", 0) + 1
                ui_post(ui_url, token, status="thinking")
            elif typ == "response.function_call_arguments.done":
                cid = ev.get("call_id") or ""
                name = ev.get("name") or ""
                if cid and name:
                    state["pending_calls"].append({
                        "call_id": cid, "name": name,
                        "arguments": ev.get("arguments") or "{}"})
            elif typ == "response.done":
                if state["user_parts"]:
                    combined = "".join(state["user_parts"]).strip()
                    state["user_parts"].clear()
                    state["last_user"] = combined
                    if combined:
                        print("用户:", combined, flush=True)
                        ui_post(ui_url, token, role="user", text=combined)
                if not state["reply_emitted"]:
                    reply = ("".join(state["transcript_parts"]).strip()
                             or state.get("text_done", "").strip()
                             or "".join(state["text_parts"]).strip())
                    if reply:
                        state["reply_emitted"] = True
                        state["turns"] += 1
                        print("助手:", reply, flush=True)
                        log_event("screen_turn",
                                  user=state.get("last_user", "")[:200],
                                  reply=reply[:300],
                                  brain="omni-realtime-screen")
                        ui_post(ui_url, token, role="assistant", text=reply)
                resp = ev.get("response") or {}
                calls = []
                seen = set()
                for item in (resp.get("output") or []):
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        cid = item.get("call_id") or item.get("id") or ""
                        if cid and cid not in seen:
                            seen.add(cid)
                            calls.append(item)
                for item in state["pending_calls"]:
                    cid = item.get("call_id") or ""
                    if cid and cid not in seen:
                        seen.add(cid)
                        calls.append(item)
                state["pending_calls"].clear()
                if calls:
                    state["status_seq"] = state.get("status_seq", 0) + 1
                    ui_post(ui_url, token, status="thinking")
                    for call in calls:
                        name = call.get("name") or ""
                        raw_args = call.get("arguments") or "{}"
                        try:
                            tool_args = (json.loads(raw_args)
                                         if isinstance(raw_args, str) else raw_args)
                        except Exception as exc:  # noqa: BLE001
                            tool_args = {}
                            result = f"参数解析失败：{exc}"
                        else:
                            handler = handlers.get(name)
                            if not handler:
                                result = f"未知工具：{name}"
                            elif not isinstance(tool_args, dict):
                                result = "工具参数格式不对"
                            else:
                                try:
                                    result = await asyncio.to_thread(
                                        handler, **tool_args)
                                except Exception as exc:  # noqa: BLE001
                                    result = (f"工具调用失败：{type(exc).__name__}: "
                                              f"{str(exc)[:160]}")
                        print(f"[工具] {name} -> {result}", flush=True)
                        log_event("screen_tool_call", name=name,
                                  args=tool_args, result=str(result)[:300])
                        await ws.send_json({
                            "type": "conversation.item.create",
                            "item": {"type": "function_call_output",
                                     "call_id": call.get("call_id") or "",
                                     "output": str(result)}})
                    await ws.send_json({"type": "response.create"})
                    log_event("screen_tool_result_sent", count=len(calls))
                    continue
                state["status_seq"] = state.get("status_seq", 0) + 1
                seq = state["status_seq"]
                asyncio.create_task(
                    _settle_listening(ui_url, token, player, state, seq))
                log_event("screen_response_done", turns=state["turns"])
                if args.wav and args.once:
                    await asyncio.sleep(0.3)
                    break
            elif typ in ("error", "session.error"):
                err = ev.get("error") or {}
                msg = (err.get("message") if isinstance(err, dict)
                       else str(err)) or str(ev)[:200]
                print("服务错误:", str(msg)[:200], flush=True)
                log_event("screen_error", error=str(msg)[:200])
                if typ == "session.error":
                    break
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print("读取错误:", type(exc).__name__, str(exc)[:160], flush=True)
        state["closed"] = True
    finally:
        state["done"].set()


async def run(args) -> int:
    key = bailian_key()
    if not key:
        print(f"缺少 BAILIAN_API_KEY（也没有 {KEY_FILE}）", flush=True)
        return 1
    pcm = read_wav_pcm(args.wav) if args.wav else None
    player = Player(enabled=args.play)
    stop = threading.Event()
    ui = (args.ui_url, args.ui_token)
    state = {"audio_started": asyncio.Event(), "closed": False, "turns": 0,
             "last_user": "", "user_parts": [], "transcript_parts": [],
             "text_parts": [], "reply_emitted": False, "text_done": "",
             "audio_emitted": False, "status_seq": 0,
             "pending_calls": [], "done": asyncio.Event()}

    def on_signal(*_a):
        stop.set()

    try:
        import signal as _sig
        _sig.signal(_sig.SIGINT, on_signal)
        _sig.signal(_sig.SIGTERM, on_signal)
    except Exception:  # noqa: BLE001
        pass

    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                    URL, headers={"Authorization": f"Bearer {key}",
                                  "User-Agent": "Mozilla/5.0"},
                    timeout=30) as ws:
                await ws.send_json({
                    "type": "session.update",
                    "session": {
                        "modalities": ["text", "audio"],
                        "voice": args.voice,
                        "instructions": INSTRUCTIONS,
                        "input_audio_format": "pcm",
                        "output_audio_format": "pcm",
                        "input_audio_transcription": {
                            "model": "qwen3-asr-flash-realtime"},
                        "tools": GENERAL_TOOLS,
                        "turn_detection": {
                            "type": "server_vad", "threshold": 0.5,
                            "prefix_padding_ms": 300,
                            "silence_duration_ms": 500,
                            "create_response": True},
                    }})
                while True:
                    m = await asyncio.wait_for(ws.receive(), timeout=20)
                    if m.type not in (aiohttp.WSMsgType.TEXT,
                                      aiohttp.WSMsgType.BINARY):
                        raise RuntimeError(f"连接关闭：{m.type.name}")
                    ev = json.loads(m.data)
                    typ = ev.get("type", "")
                    if typ == "session.updated":
                        break
                    if typ in ("error", "session.error"):
                        raise RuntimeError(str(ev)[:300])
                print("已连接持续看屏（qwen3.8-omni-flash-realtime）",
                      flush=True)
                log_event("screen_watch_start", mode="continuous",
                          fps=args.fps, voice=args.voice)
                ui_post(*ui, status="idle")
                if args.wav:
                    audio_task = asyncio.create_task(
                        stream_wav_loop(ws, pcm, stop, state))
                else:
                    audio_task = asyncio.create_task(
                        stream_mic(ws, stop, player, args.barge_in, state))
                frame_task = asyncio.create_task(
                    frame_sender(ws, state, args, stop))
                reader_task = asyncio.create_task(
                    reader(ws, player, state, args, ui))
                deadline = (time.time() + args.seconds
                            if args.seconds > 0 else None)
                while not stop.is_set() and not reader_task.done():
                    if deadline is not None and time.time() > deadline:
                        break
                    await asyncio.sleep(0.2)
                stop.set()
                for task in (audio_task, frame_task):
                    task.cancel()
                if not reader_task.done():
                    try:
                        await ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.gather(audio_task, frame_task, reader_task,
                                     return_exceptions=True)
    finally:
        state["closed"] = True
        log_event("screen_watch_stop", turns=state["turns"],
                  frames=FRAME_STATS["frames"])
        ui_post(*ui, status="idle")
        player.close()
    if args.out:
        player.save(args.out)
        print("回复音频:", args.out, flush=True)
    if FRAME_STATS["frames"]:
        n = FRAME_STATS["frames"]
        print(f"屏幕帧: {n} 帧，平均 {FRAME_STATS['kb'] / n:.1f}KB，"
              f"抓屏 {FRAME_STATS['capture_ms'] / n:.0f}ms，"
              f"压缩 {FRAME_STATS['compress_ms'] / n:.0f}ms", flush=True)
    print("持续看屏结束", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="Tina")
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--seconds", type=float, default=0,
                    help="最长运行秒数，0=一直运行到 Ctrl+C 或热键关闭")
    ap.add_argument("--play", action="store_true", help="播放模型返回的语音")
    ap.add_argument("--barge-in", action="store_true",
                    help="助手说话时也听麦克风，开口即打断（建议戴耳机）")
    ap.add_argument("--out", default="", help="保存回复音频的 wav 路径")
    ap.add_argument("--wav", default="", help="用 wav 文件替代麦克风（测试）")
    ap.add_argument("--once", action="store_true",
                    help="配合 --wav：收到一次回复后退出")
    ap.add_argument("--ui-url", default="", help="her 界面地址，如 http://127.0.0.1:8740")
    ap.add_argument("--ui-token", default="", help="her 界面访问令牌")
    a = ap.parse_args()
    try:
        return asyncio.run(run(a))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
