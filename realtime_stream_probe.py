"""通道探针：实时画面流（qwen3.8-omni-flash-realtime）对比 Gemini Live。

在一条 WebSocket 会话里持续发送：
  - 低帧率屏幕帧（默认 1 帧/秒，JPEG <= 190KB）
  - 连续语音（本地 TTS 生成 16k PCM，100ms 分片循环发送）
并定时发问，测：
  - 首字延迟 / 首包延迟（从发问/response.create 到首个内容或首个文字）
  - 每帧耗时（截屏、压缩、发送）
  - 会话能撑多久（连接是否中途断开，支持测试到指定时长）

用法：
    python trae/realtime_stream_probe.py --backend both --duration 240
    python trae/realtime_stream_probe.py --backend omni --duration 30

付费模型 key：
  - omni 实时走百炼（BAILIAN_API_KEY），DashScope 实时协议只认该 key。
  - Gemini Live 优先用 AIHUBMIX_API_KEY（aihubmix.com 的 Gemini Live 网关），
    通道不可用时才回退到本机已有的 GEMINI_API_KEY（原生 Google 接口）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

import aiohttp
from PIL import Image, ImageGrab

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_DIR = os.path.join(HERE, "runs", "realtime_probe")
VOICE_KEY_FILE = os.path.join(HERE, "runs", "voice", "bailian_key.txt")

OMNI_MODEL = "qwen3.8-omni-flash-realtime"
OMNI_URL = ("wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model="
            + OMNI_MODEL)
GEMINI_MODEL = "gemini-3.8-live"
GEMINI_AIHUBMIX_URL = (
    "wss://aihubmix.com/ws/google.ai.generativelanguage.v1beta."
    "GenerativeService.BidiGenerateContent?model=" + GEMINI_MODEL)
GEMINI_NATIVE_URL = (
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage."
    "v1beta.GenerativeService.BidiGenerateContent")

INSTRUCTIONS = ("你是灵犀语音助手。看屏幕和听用户说话，用中文口语回答，"
                "一次最多两句话，简短自然。")
PROMPTS = [
    "看看屏幕，用一句话说现在屏幕上主要是什么。",
    "刚才屏幕上有什么变化？一句话说重点。",
    "现在屏幕上前台是哪个窗口或程序？一句话。",
]

FRAME_MAX_SIDE = (1280, 720)
FRAME_LIMIT = 190 * 1024
AUDIO_CHUNK = 3200  # 100ms @ 16k 16bit mono
AUDIO_CHUNK_S = 0.1


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    k = (len(vals) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def summarize_ms(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "median": None, "p95": None, "max": None}
    return {
        "n": len(values),
        "median": round(statistics.median(values), 1),
        "p95": round(percentile(values, 0.95), 1),
        "max": round(max(values), 1),
    }


def prepare_voice(outdir: str) -> str:
    """用本地 espeak-ng 合成一句中文，转成 16k 单声道 s16le PCM。"""
    os.makedirs(outdir, exist_ok=True)
    pcm_path = os.path.join(outdir, "voice_16k.pcm")
    if os.path.isfile(pcm_path) and os.path.getsize(pcm_path) > 32000:
        return pcm_path
    wav_path = os.path.join(outdir, "voice.wav")
    text = "灵犀，请看看我现在的屏幕，告诉我正在打开什么窗口，简单说一句。"
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak:
        raise RuntimeError("未找到 espeak-ng，无法生成语音")
    subprocess.run(
        [espeak, "-w", wav_path, text],
        capture_output=True, timeout=60, check=False)
    if not os.path.isfile(wav_path):
        raise RuntimeError("TTS 生成失败：没有 wav 文件")
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-i", wav_path,
         "-ac", "1", "-ar", "16000", "-f", "s16le", pcm_path],
        capture_output=True, timeout=60, check=False)
    if not (os.path.isfile(pcm_path) and os.path.getsize(pcm_path) > 3200):
        raise RuntimeError("ffmpeg 转 16k PCM 失败")
    return pcm_path


def capture_frame(max_w: int = 1280, max_h: int = 720,
                  limit: int = FRAME_LIMIT) -> tuple[bytes, dict]:
    """截屏 + 压成 <=limit 的 JPEG，返回字节和分段耗时。"""
    t0 = time.perf_counter()
    im = ImageGrab.grab()
    t1 = time.perf_counter()
    im = im.convert("RGB")
    if max(im.size) > max(max_w, max_h):
        im.thumbnail((max_w, max_h))
    data = b""
    quality_used = 0
    for _ in range(10):
        for q in (85, 70, 55, 40, 30):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=True)
            if buf.tell() <= limit:
                data = buf.getvalue()
                quality_used = q
                break
        if data:
            break
        w, h = im.size
        im = im.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))))
    if not data:
        raise RuntimeError("屏幕帧压缩后仍超过 190KB")
    t2 = time.perf_counter()
    return data, {
        "capture_ms": round((t1 - t0) * 1000, 1),
        "compress_ms": round((t2 - t1) * 1000, 1),
        "kb": round(len(data) / 1024, 1),
        "quality": quality_used,
        "size": list(im.size),
    }


def bailian_key() -> str:
    key = os.environ.get("BAILIAN_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(VOICE_KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def make_result(backend: str, args, voice_pcm: str) -> dict:
    return {
        "backend": backend,
        "model": OMNI_MODEL if backend == "omni" else GEMINI_MODEL,
        "planned_duration_s": args.duration,
        "fps": args.fps,
        "query_every_s": args.query_every,
        "screen_max_side": list(FRAME_MAX_SIDE),
        "frame_limit_kb": FRAME_LIMIT // 1024,
        "voice_pcm_seconds": round(
            os.path.getsize(voice_pcm) / (16000 * 2), 2),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "queries": [],
        "errors": [],
        "frames": [],
        "audio": {},
    }


def finish_stats(result: dict, args) -> dict:
    frames = result.get("frames") or []
    capture = [f["capture_ms"] for f in frames]
    compress = [f["compress_ms"] for f in frames]
    send = [f["send_ms"] for f in frames]
    total = [f["capture_ms"] + f["compress_ms"] + f["send_ms"]
             for f in frames]
    sizes = [f["kb"] for f in frames]
    gaps = [(b["t_s"] - a["t_s"]) * 1000
            for a, b in zip(frames, frames[1:])]
    result["frame_stats"] = {
        "frames_sent": len(frames),
        "interval_ms": summarize_ms(gaps),
        "capture_ms": summarize_ms(capture),
        "compress_ms": summarize_ms(compress),
        "send_ms": summarize_ms(send),
        "total_ms": summarize_ms(total),
        "size_kb": {
            "median": round(statistics.median(sizes), 1) if sizes else None,
            "max": round(max(sizes), 1) if sizes else None,
        },
    }
    qs = result.get("queries") or []
    result["latency_stats"] = {
        "first_content_ms": summarize_ms(
            [q["first_content_ms"] for q in qs
             if q.get("first_content_ms") is not None]),
        "first_text_ms": summarize_ms(
            [q["first_text_ms"] for q in qs
             if q.get("first_text_ms") is not None]),
        "complete_ms": summarize_ms(
            [q["complete_ms"] for q in qs
             if q.get("complete_ms") is not None]),
    }
    result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    result["artifacts"] = {"args": vars(args)}
    return result


class StreamState:
    """一次会话里的查询状态和事件同步。"""

    def __init__(self):
        self.stop = asyncio.Event()
        self.closed = asyncio.Event()
        self.close_reason = ""
        self.query_active = False
        self.query_t0 = 0.0
        self.first_content_ms: float | None = None
        self.first_text_ms: float | None = None
        self.first_audio_ms: float | None = None
        self.text_parts: list[str] = []
        self.usage: dict | None = None
        self.turn_done = asyncio.Event()
        self.last_event_type = ""

    def begin_query(self) -> None:
        self.query_active = True
        self.query_t0 = time.monotonic()
        self.first_content_ms = None
        self.first_text_ms = None
        self.first_audio_ms = None
        self.text_parts = []
        self.usage = None
        self.turn_done.clear()
        self.last_event_type = ""

    def elapsed_ms(self) -> float:
        return round((time.monotonic() - self.query_t0) * 1000, 1)


async def audio_sender(ws, pcm: bytes, state: StreamState,
                       audio_rec: dict) -> None:
    pos = 0
    next_at = time.monotonic()
    send_times: list[float] = []
    try:
        while not state.stop.is_set():
            part = pcm[pos:pos + AUDIO_CHUNK]
            if len(part) < AUDIO_CHUNK:
                part = part + pcm[:AUDIO_CHUNK - len(part)]
            pos = (pos + AUDIO_CHUNK) % len(pcm)
            t0 = time.perf_counter()
            await ws.send_json({"type": "input_audio_buffer.append",
                                "audio": base64.b64encode(part).decode()})
            send_times.append((time.perf_counter() - t0) * 1000)
            audio_rec["chunks"] = audio_rec.get("chunks", 0) + 1
            audio_rec["bytes"] = audio_rec.get("bytes", 0) + len(part)
            next_at += AUDIO_CHUNK_S
            delay = next_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = time.monotonic()
            if send_times and len(send_times) % 50 == 0:
                audio_rec["send_ms"] = summarize_ms(send_times[-50:])
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        audio_rec["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        state.close_reason = state.close_reason or "audio_send_failed"


async def omni_frame_sender(ws, state: StreamState, args, result: dict) -> None:
    interval = 1.0 / max(0.2, args.fps)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    next_at = t0
    try:
        while not state.stop.is_set():
            jpg, metrics = await asyncio.to_thread(
                capture_frame, FRAME_MAX_SIDE[0], FRAME_MAX_SIDE[1])
            ts = time.perf_counter()
            await ws.send_json({
                "type": "input_image_buffer.append",
                "image": base64.b64encode(jpg).decode()})
            metrics["send_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            metrics["t_s"] = round(loop.time() - t0, 2)
            result["frames"].append(metrics)
            next_at += interval
            delay = next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = loop.time()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"frame: {type(exc).__name__} {str(exc)[:120]}")
        state.close_reason = state.close_reason or "frame_send_failed"


async def gemini_frame_sender(ws, state: StreamState, args, result: dict) -> None:
    interval = 1.0 / max(0.2, args.fps)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    next_at = t0
    try:
        while not state.stop.is_set():
            jpg, metrics = await asyncio.to_thread(
                capture_frame, FRAME_MAX_SIDE[0], FRAME_MAX_SIDE[1])
            ts = time.perf_counter()
            await ws.send_json({"realtimeInput": {"video": {
                "data": base64.b64encode(jpg).decode(),
                "mimeType": "image/jpeg"}}})
            metrics["send_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            metrics["t_s"] = round(loop.time() - t0, 2)
            result["frames"].append(metrics)
            next_at += interval
            delay = next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = loop.time()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"frame: {type(exc).__name__} {str(exc)[:120]}")
        state.close_reason = state.close_reason or "frame_send_failed"


def query_times(duration: float, every: float, first: float) -> list[float]:
    out = []
    t = first
    while t <= duration - 8:
        out.append(t)
        t += max(5.0, every)
    return out


async def omni_reader(ws, state: StreamState, result: dict) -> None:
    try:
        while True:
            m = await ws.receive()
            if m.type not in (aiohttp.WSMsgType.TEXT,
                              aiohttp.WSMsgType.BINARY):
                state.close_reason = f"ws_{m.type.name}"
                break
            try:
                ev = json.loads(m.data)
            except Exception:  # noqa: BLE001
                continue
            typ = ev.get("type", "")
            state.last_event_type = typ
            if typ.endswith("text.delta") or typ.endswith(
                    "audio_transcript.delta"):
                if state.query_active:
                    if state.first_content_ms is None:
                        state.first_content_ms = state.elapsed_ms()
                    if state.first_text_ms is None:
                        state.first_text_ms = state.elapsed_ms()
                    state.text_parts.append(ev.get("delta") or "")
            elif typ.endswith("audio.delta"):
                if state.query_active and state.first_content_ms is None:
                    state.first_content_ms = state.elapsed_ms()
                    state.first_audio_ms = state.elapsed_ms()
            elif typ.startswith("response.text.done"):
                if state.query_active and ev.get("text"):
                    if not state.text_parts:
                        state.text_parts.append(ev.get("text") or "")
            elif typ == "response.done":
                resp = ev.get("response") or {}
                usage = resp.get("usage") or ev.get("usage")
                if state.query_active:
                    if isinstance(usage, dict):
                        state.usage = usage
                    state.turn_done.set()
            elif typ in ("error", "session.error"):
                err = ev.get("error") or {}
                msg = (err.get("message") if isinstance(err, dict)
                       else str(err)) or str(ev)[:200]
                result["errors"].append(f"server: {str(msg)[:200]}")
                if state.query_active:
                    state.turn_done.set()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        state.close_reason = f"reader: {type(exc).__name__} {str(exc)[:100]}"
    finally:
        if not state.close_reason:
            state.close_reason = "closed_by_server"
        state.closed.set()
        state.turn_done.set()


async def gemini_reader(ws, state: StreamState, result: dict,
                        markers: dict) -> None:
    try:
        while True:
            m = await ws.receive()
            if m.type not in (aiohttp.WSMsgType.TEXT,
                              aiohttp.WSMsgType.BINARY):
                state.close_reason = f"ws_{m.type.name}"
                break
            try:
                ev = json.loads(m.data)
            except Exception:  # noqa: BLE001
                continue
            keys = list(ev.keys())
            state.last_event_type = keys[0] if keys else ""
            if "setupComplete" in ev or "setup_complete" in ev:
                markers["setup"].set()
            if "goAway" in ev:
                result["go_away"] = ev["goAway"]
            if "sessionResumptionUpdate" in ev:
                markers["resumption"] = ev["sessionResumptionUpdate"]
            sc = ev.get("serverContent") or ev.get("server_content")
            if sc:
                turn = sc.get("modelTurn") or sc.get("model_turn")
                if turn and state.query_active:
                    for part in turn.get("parts") or []:
                        if part.get("thought"):
                            continue
                        inline = part.get("inlineData") or part.get(
                            "inline_data")
                        if inline:
                            if state.first_content_ms is None:
                                state.first_content_ms = state.elapsed_ms()
                            if state.first_audio_ms is None:
                                state.first_audio_ms = state.elapsed_ms()
                        text = part.get("text")
                        if text:
                            if state.first_content_ms is None:
                                state.first_content_ms = state.elapsed_ms()
                            state.text_parts.append(text)
                ot = sc.get("outputTranscription") or sc.get(
                    "output_transcription")
                if ot and ot.get("text") and state.query_active:
                    if state.first_content_ms is None:
                        state.first_content_ms = state.elapsed_ms()
                    if state.first_text_ms is None:
                        state.first_text_ms = state.elapsed_ms()
                    state.text_parts.append(ot.get("text") or "")
                if (sc.get("turnComplete") or sc.get("turn_complete")) \
                        and state.query_active:
                    state.turn_done.set()
            usage = ev.get("usageMetadata") or ev.get("usage_metadata")
            if usage and state.query_active:
                state.usage = usage
            err = ev.get("error")
            if err:
                result["errors"].append(f"server: {str(err)[:200]}")
                if state.query_active:
                    state.turn_done.set()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        state.close_reason = f"reader: {type(exc).__name__} {str(exc)[:100]}"
    finally:
        if not state.close_reason:
            state.close_reason = "closed_by_server"
        state.closed.set()
        state.turn_done.set()


async def run_omni(args, voice_pcm: bytes) -> dict:
    key = bailian_key()
    if not key:
        raise RuntimeError("缺少 BAILIAN_API_KEY（也没有 bailian_key.txt）")
    result = make_result("omni", args, args.voice_path)
    state = StreamState()
    headers = {"Authorization": f"Bearer {key}"}
    loop = asyncio.get_running_loop()
    audio_rec: dict = {}
    result["audio"] = audio_rec
    async with aiohttp.ClientSession() as session:
        t_conn = time.monotonic()
        async with session.ws_connect(OMNI_URL, headers=headers,
                                      timeout=30) as ws:
            await ws.send_json({
                "type": "session.update",
                "session": {
                    "modalities": ["text"],
                    "instructions": INSTRUCTIONS,
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": None,
                }})
            # 等 session.updated（或 created）
            ready = False
            while True:
                m = await asyncio.wait_for(ws.receive(), timeout=20)
                if m.type not in (aiohttp.WSMsgType.TEXT,
                                  aiohttp.WSMsgType.BINARY):
                    raise RuntimeError(f"omni 连接关闭：{m.type.name}")
                ev = json.loads(m.data)
                typ = ev.get("type", "")
                if typ in ("session.updated", "session.created"):
                    if typ == "session.updated":
                        ready = True
                        break
                elif typ in ("error", "session.error"):
                    raise RuntimeError(f"omni session.update 失败：{ev}")
            result["connect_ms"] = round((time.monotonic() - t_conn) * 1000, 1)
            result["session_ready"] = ready
            t_ready = time.monotonic()
            reader = asyncio.create_task(omni_reader(ws, state, result))
            audio_task = asyncio.create_task(
                audio_sender(ws, voice_pcm, state, audio_rec))
            frame_task = asyncio.create_task(
                omni_frame_sender(ws, state, args, result))
            scheduled = query_times(args.duration, args.query_every,
                                    args.first_query)
            q_idx = 0
            for qt in scheduled:
                while (time.monotonic() - t_ready) < qt:
                    if state.closed.is_set():
                        break
                    await asyncio.sleep(0.1)
                if state.closed.is_set():
                    break
                prompt = PROMPTS[q_idx % len(PROMPTS)]
                state.begin_query()
                await ws.send_json({"type": "input_audio_buffer.commit"})
                await ws.send_json({
                    "type": "conversation.item.create",
                    "item": {"type": "message", "role": "user",
                             "content": [{"type": "input_text",
                                          "text": prompt}]}})
                state.query_t0 = time.monotonic()
                await ws.send_json({"type": "response.create"})
                try:
                    await asyncio.wait_for(state.turn_done.wait(), timeout=90)
                except asyncio.TimeoutError:
                    result["errors"].append(f"query {q_idx}: timeout 90s")
                text = "".join(state.text_parts).strip()
                qrec = {
                    "index": q_idx + 1,
                    "at_s": round(qt, 1),
                    "prompt": prompt,
                    "first_content_ms": state.first_content_ms,
                    "first_text_ms": state.first_text_ms,
                    "complete_ms": state.elapsed_ms()
                    if state.turn_done.is_set() else None,
                    "text": text[:300],
                    "usage": state.usage,
                    "ok": bool(text),
                }
                result["queries"].append(qrec)
                print(f"[omni] q{q_idx + 1}@{qt:.0f}s first_text="
                      f"{qrec['first_text_ms']}ms complete="
                      f"{qrec['complete_ms']}ms text={text[:60]!r}",
                      flush=True)
                state.query_active = False
                q_idx += 1
            # 跑满剩余时长，验证连接能否一直撑住
            while (time.monotonic() - t_ready) < args.duration:
                if state.closed.is_set():
                    break
                await asyncio.sleep(0.2)
            result["observed_duration_s"] = round(
                time.monotonic() - t_ready, 1)
            result["survived"] = not state.closed.is_set()
            result["close_reason"] = state.close_reason or "client_stop"
            state.stop.set()
            audio_task.cancel()
            frame_task.cancel()
            reader.cancel()
            await asyncio.gather(audio_task, frame_task, reader,
                                 return_exceptions=True)
    result["connected_duration_s"] = result["observed_duration_s"]
    return finish_stats(result, args)


async def _open_gemini(args, result: dict, session):
    """优先 AIHUBMIX（按用户要求）；不可用时回退原生 Gemini key。"""
    attempts = []
    if args.gemini_route in ("auto", "aihubmix"):
        akey = os.environ.get("AIHUBMIX_API_KEY", "").strip()
        if akey:
            try:
                ws = await session.ws_connect(
                    GEMINI_AIHUBMIX_URL,
                    headers={"x-goog-api-key": akey}, timeout=30)
                result["gemini_route_used"] = "aihubmix"
                return ws, None
            except Exception as exc:  # noqa: BLE001
                msg = f"aihubmix: {type(exc).__name__} {str(exc)[:160]}"
                attempts.append(msg)
                result["gemini_aihubmix_error"] = msg
        else:
            attempts.append("aihubmix: 未配置 AIHUBMIX_API_KEY")
    if args.gemini_route in ("auto", "native"):
        gkey = os.environ.get("GEMINI_API_KEY", "").strip()
        if gkey:
            ws = await session.ws_connect(
                f"{GEMINI_NATIVE_URL}?key={gkey}", timeout=30)
            result["gemini_route_used"] = "native"
            result["gemini_fallback_reason"] = "；".join(attempts)
            return ws, None
        attempts.append("native: 未配置 GEMINI_API_KEY")
    raise RuntimeError("Gemini 连接失败：" + "；".join(attempts))


async def run_gemini(args, voice_pcm: bytes) -> dict:
    result = make_result("gemini", args, args.voice_path)
    state = StreamState()
    loop = asyncio.get_running_loop()
    audio_rec: dict = {}
    result["audio"] = audio_rec
    markers: dict = {"setup": asyncio.Event()}
    async with aiohttp.ClientSession() as session:
        t_conn = time.monotonic()
        ws, _ = await _open_gemini(args, result, session)
        async with ws:
            setup = {
                "setup": {
                    "model": f"models/{GEMINI_MODEL}",
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "mediaResolution": "MEDIA_RESOLUTION_LOW",
                    },
                    "systemInstruction": {
                        "parts": [{"text": INSTRUCTIONS}]},
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                    "realtimeInputConfig": {
                        "automaticActivityDetection": {"disabled": True}},
                }}
            await ws.send_json(setup)
            # 等 setupComplete（中间用临时 reader 读帧）
            while not markers["setup"].is_set():
                m = await asyncio.wait_for(ws.receive(), timeout=20)
                if m.type not in (aiohttp.WSMsgType.TEXT,
                                  aiohttp.WSMsgType.BINARY):
                    raise RuntimeError(f"gemini 连接关闭：{m.type.name}")
                ev = json.loads(m.data)
                if "setupComplete" in ev or "setup_complete" in ev:
                    markers["setup"].set()
                elif ev.get("error"):
                    raise RuntimeError(f"gemini setup 失败：{ev['error']}")
            result["connect_ms"] = round((time.monotonic() - t_conn) * 1000, 1)
            t_ready = time.monotonic()
            reader = asyncio.create_task(
                gemini_reader(ws, state, result, markers))

            async def gemini_audio_sender() -> None:
                pos = 0
                next_at = time.monotonic()
                send_times: list[float] = []
                try:
                    while not state.stop.is_set():
                        part = voice_pcm[pos:pos + AUDIO_CHUNK]
                        if len(part) < AUDIO_CHUNK:
                            part = part + voice_pcm[:AUDIO_CHUNK - len(part)]
                        pos = (pos + AUDIO_CHUNK) % len(voice_pcm)
                        t0 = time.perf_counter()
                        await ws.send_json({"realtimeInput": {"audio": {
                            "data": base64.b64encode(part).decode(),
                            "mimeType": "audio/pcm;rate=16000"}}})
                        send_times.append((time.perf_counter() - t0) * 1000)
                        audio_rec["chunks"] = audio_rec.get("chunks", 0) + 1
                        audio_rec["bytes"] = (audio_rec.get("bytes", 0)
                                              + len(part))
                        next_at += AUDIO_CHUNK_S
                        delay = next_at - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        else:
                            next_at = time.monotonic()
                        if len(send_times) % 50 == 0:
                            audio_rec["send_ms"] = summarize_ms(
                                send_times[-50:])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    audio_rec["error"] = (
                        f"{type(exc).__name__}: {str(exc)[:120]}")
                    state.close_reason = (
                        state.close_reason or "audio_send_failed")

            audio_task = asyncio.create_task(gemini_audio_sender())
            frame_task = asyncio.create_task(
                gemini_frame_sender(ws, state, args, result))
            scheduled = query_times(args.duration, args.query_every,
                                    args.first_query)
            q_idx = 0
            for qt in scheduled:
                while (time.monotonic() - t_ready) < qt:
                    if state.closed.is_set():
                        break
                    await asyncio.sleep(0.1)
                if state.closed.is_set():
                    break
                prompt = PROMPTS[q_idx % len(PROMPTS)]
                state.begin_query()
                state.query_t0 = time.monotonic()
                await ws.send_json({"clientContent": {
                    "turns": [{"role": "user",
                               "parts": [{"text": prompt}]}],
                    "turnComplete": True}})
                try:
                    await asyncio.wait_for(state.turn_done.wait(), timeout=90)
                except asyncio.TimeoutError:
                    result["errors"].append(f"query {q_idx}: timeout 90s")
                text = "".join(state.text_parts).strip()
                qrec = {
                    "index": q_idx + 1,
                    "at_s": round(qt, 1),
                    "prompt": prompt,
                    "first_content_ms": state.first_content_ms,
                    "first_audio_ms": state.first_audio_ms,
                    "first_text_ms": state.first_text_ms,
                    "complete_ms": state.elapsed_ms()
                    if state.turn_done.is_set() else None,
                    "text": text[:300],
                    "usage": state.usage,
                    "ok": bool(text or state.first_content_ms is not None),
                }
                result["queries"].append(qrec)
                print(f"[gemini] q{q_idx + 1}@{qt:.0f}s first_content="
                      f"{qrec['first_content_ms']}ms first_text="
                      f"{qrec['first_text_ms']}ms complete="
                      f"{qrec['complete_ms']}ms text={text[:60]!r}",
                      flush=True)
                state.query_active = False
                q_idx += 1
            while (time.monotonic() - t_ready) < args.duration:
                if state.closed.is_set():
                    break
                await asyncio.sleep(0.2)
            result["observed_duration_s"] = round(
                time.monotonic() - t_ready, 1)
            result["survived"] = not state.closed.is_set()
            result["close_reason"] = state.close_reason or "client_stop"
            state.stop.set()
            audio_task.cancel()
            frame_task.cancel()
            reader.cancel()
            await asyncio.gather(audio_task, frame_task, reader,
                                 return_exceptions=True)
    result["connected_duration_s"] = result["observed_duration_s"]
    return finish_stats(result, args)


def aggregate_tokens(results: list[dict]) -> None:
    """把每次查询返回的 usage 汇总进结果，方便对比成本。"""
    for r in results:
        totals = {"prompt_tokens": 0, "response_tokens": 0, "calls": 0,
                  "modalities": {}}
        for q in r.get("queries") or []:
            u = q.get("usage")
            if not isinstance(u, dict):
                continue
            totals["calls"] += 1
            if "promptTokenCount" in u or "prompt_token_count" in u:
                totals["prompt_tokens"] += int(
                    u.get("promptTokenCount")
                    or u.get("prompt_token_count") or 0)
                totals["response_tokens"] += int(
                    u.get("responseTokenCount")
                    or u.get("response_token_count") or 0)
                for d in (u.get("promptTokensDetails")
                          or u.get("prompt_tokens_details") or []):
                    mod = d.get("modality") or "UNKNOWN"
                    totals["modalities"][mod] = (
                        totals["modalities"].get(mod, 0)
                        + int(d.get("tokenCount")
                              or d.get("token_count") or 0))
            else:
                totals["prompt_tokens"] += int(
                    u.get("input_tokens") or 0)
                totals["response_tokens"] += int(
                    u.get("output_tokens") or 0)
                if u.get("input_tokens_details"):
                    totals["input_details"] = u["input_tokens_details"]
        r["token_totals"] = totals


def print_summary(results: list[dict]) -> None:
    for r in results:
        print("\n==== " + r["backend"] + " / " + r["model"] + " ====")
        print("route:", r.get("gemini_route_used") or "bailian-dashscope")
        if r.get("gemini_aihubmix_error"):
            print("aihubmix:", r["gemini_aihubmix_error"])
        print("connect_ms:", r.get("connect_ms"), "survived:",
              r.get("survived"), "duration_s:", r.get("observed_duration_s"),
              "close:", r.get("close_reason"))
        fs = r.get("frame_stats") or {}
        print("frames:", fs.get("frames_sent"), "size_kb:", fs.get("size_kb"))
        print("frame capture_ms:", fs.get("capture_ms", {}).get("median"),
              "p95", fs.get("capture_ms", {}).get("p95"))
        print("frame compress_ms:", fs.get("compress_ms", {}).get("median"),
              "p95", fs.get("compress_ms", {}).get("p95"))
        print("frame send_ms:", fs.get("send_ms", {}).get("median"),
              "total_ms:", fs.get("total_ms", {}).get("median"),
              "p95", fs.get("total_ms", {}).get("p95"))
        print("audio:", {k: v for k, v in (r.get("audio") or {}).items()
                         if k != "send_ms"},
              "send_ms_p50:", ((r.get("audio") or {}).get("send_ms") or {}).get("median"))
        lat = r.get("latency_stats") or {}
        for k in ("first_content_ms", "first_text_ms", "complete_ms"):
            v = lat.get(k) or {}
            print(f"{k}: median={v.get('median')} p95={v.get('p95')} "
                  f"n={v.get('n')}")
        print("tokens:", r.get("token_totals"))
        if r.get("errors"):
            print("errors:", r["errors"][:5])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["omni", "gemini", "both"],
                    default="both")
    ap.add_argument("--duration", type=float, default=240,
                    help="每个后端测多少秒")
    ap.add_argument("--fps", type=float, default=1.0,
                    help="屏幕帧发送频率（默认 1 帧/秒）")
    ap.add_argument("--query-every", type=float, default=30,
                    help="每隔多少秒问一次")
    ap.add_argument("--first-query", type=float, default=10,
                    help="第一次发问在第几秒")
    ap.add_argument("--gemini-route", choices=["auto", "aihubmix", "native"],
                    default="auto")
    ap.add_argument("--outdir", default=RUN_DIR)
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    voice_path = prepare_voice(os.path.join(tempfile.gettempdir(),
                                            "realtime_probe"))
    with open(voice_path, "rb") as fh:
        voice_pcm = fh.read()
    args.voice_path = voice_path
    stamp = time.strftime("%Y%m%d_%H%M%S")
    prefix = f"{args.tag}_" if args.tag else ""
    results = []

    async def work():
        if args.backend in ("omni", "both"):
            try:
                r = await run_omni(args, voice_pcm)
            except Exception as exc:  # noqa: BLE001
                r = make_result("omni", args, voice_path)
                r["fatal_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                print("[omni] FAILED:", r["fatal_error"], flush=True)
            results.append(r)
        if args.backend in ("gemini", "both"):
            try:
                r = await run_gemini(args, voice_pcm)
            except Exception as exc:  # noqa: BLE001
                r = make_result("gemini", args, voice_path)
                r["fatal_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                print("[gemini] FAILED:", r["fatal_error"], flush=True)
            results.append(r)

    asyncio.run(work())
    aggregate_tokens(results)
    for r in results:
        path = os.path.join(
            args.outdir, f"{prefix}{r['backend']}_{stamp}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(r, fh, ensure_ascii=False, indent=2)
        r["_path"] = path
        print("saved:", path, flush=True)
    summary_path = os.path.join(
        args.outdir, f"{prefix}summary_{stamp}.json")
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    print("saved:", summary_path, flush=True)
    print_summary(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
