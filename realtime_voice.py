"""百炼 qwen3.8-omni-flash-realtime 实时语音客户端（v2：连续会话）。

用法：
    python trae/realtime_voice.py                  # 连续对话，Ctrl+C 结束
    python trae/realtime_voice.py --barge-in       # 戴耳机时说话即打断
    python trae/realtime_voice.py --seconds 60     # 最多连续 60 秒
    python trae/realtime_voice.py --wav D:\\Temp\\in.wav --play   # 文件回放测试

快捷键集成：voice_orchestrator 注册 Ctrl+Alt+R 后启动本脚本；
再按一次同一个热键结束会话（父进程直接结束本进程）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import queue
import sys
import threading
import time
import wave

import aiohttp
import sounddevice as sd

URL = ("wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
       "?model=qwen3.8-omni-flash-realtime")
HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "runs", "voice", "bailian_key.txt")
EVENTS_FILE = os.path.join(HERE, "runs", "voice", "events.jsonl")


def bailian_key() -> str:
    """环境变量优先；后台用 WMI 启动时不继承调用者环境，回退到 key 文件。"""
    key = os.environ.get("BAILIAN_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


OUT_RATE = 24000
IN_RATE = 16000


def log_event(kind: str, **fields) -> None:
    """和编排器共用 events.jsonl，方便事后确认每一轮。"""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": kind}
    rec.update(fields)
    try:
        os.makedirs(os.path.dirname(EVENTS_FILE), exist_ok=True)
        with open(EVENTS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


class Player:
    """后台线程写声卡：读事件不会被播放阻塞，才能在说话时立刻打断。"""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.raw = bytearray()
        self.q: queue.Queue[bytes] = queue.Queue()
        self._closed = threading.Event()
        self._writing = threading.Event()
        self._last = 0.0
        self.stream = None
        self.thread = None
        if enabled:
            self.stream = sd.RawOutputStream(
                samplerate=OUT_RATE, channels=1, dtype="int16", blocksize=0)
            self.stream.start()
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

    def _loop(self) -> None:
        while not self._closed.is_set():
            try:
                data = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if data is None:
                break
            if self.stream is None:
                continue
            self._writing.set()
            try:
                self.stream.write(data)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._writing.clear()
                self._last = time.monotonic()

    def write(self, data: bytes) -> None:
        self.raw.extend(data)
        if self.enabled:
            self.q.put(data)

    def speaking(self) -> bool:
        return (self._writing.is_set() or not self.q.empty()
                or time.monotonic() - self._last < 0.3)

    def abort(self) -> None:
        """丢掉还没播的声音，用于被打断。"""
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self._last = 0.0
        if self.stream is not None:
            try:
                self.stream.abort()  # 清空声卡缓冲
                self.stream.start()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self._closed.set()
        self.q.put(None)
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:  # noqa: BLE001
                pass
            self.stream = None

    def save(self, path: str) -> None:
        if not self.raw:
            return
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(OUT_RATE)
            wf.writeframes(bytes(self.raw))


def read_wav(path: str) -> bytes:
    with wave.open(path, "rb") as wf:
        if wf.getframerate() != IN_RATE or wf.getnchannels() != 1:
            raise SystemExit("wav 需要 16k 单声道")
        return wf.readframes(wf.getnframes())


async def stream_wav(ws, data: bytes, chunk: int = 640) -> None:
    for i in range(0, len(data), chunk * 2):
        part = data[i:i + chunk * 2]
        await ws.send_json({"type": "input_audio_buffer.append",
                            "audio": base64.b64encode(part).decode()})
        await asyncio.sleep(0.02)


async def stream_mic(ws, stop: threading.Event, player: Player,
                     barge_in: bool) -> None:
    """一直送麦克风，直到 stop。

    助手说话时不送麦克风，否则音箱回声会被服务端当成你在说话（--barge-in 关闭此静音）。
    """
    q: queue.Queue[bytes] = queue.Queue(maxsize=100)

    def callback(indata, _frames, _time_info, _status):
        try:
            q.put_nowait(bytes(indata))
        except queue.Full:
            pass

    muted = False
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
                    await ws.send_json({"type": "input_audio_buffer.clear"})
                continue
            muted = False
            try:
                await ws.send_json({"type": "input_audio_buffer.append",
                                    "audio": base64.b64encode(part).decode()})
            except Exception:  # noqa: BLE001
                return
            await asyncio.sleep(0.005)


async def run(args) -> int:
    key = bailian_key()
    if not key:
        print(f"缺少 BAILIAN_API_KEY（也没有 {KEY_FILE}）", flush=True)
        return 1
    headers = {"Authorization": f"Bearer {key}"}
    player = Player(enabled=args.play)
    stop = threading.Event()
    transcript: list[str] = []
    reply_text: list[str] = []
    play_from = [0]  # 本轮已收到多少字节音频，用于判断是否在说话
    turns = [0]

    def on_signal(*_a):
        stop.set()

    try:
        import signal as _sig
        _sig.signal(_sig.SIGINT, on_signal)
        _sig.signal(_sig.SIGTERM, on_signal)
    except Exception:  # noqa: BLE001
        pass

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(URL, headers=headers, timeout=30) as ws:
            print("已连接百炼实时语音（连续对话）", flush=True)
            turn_detection = None if args.wav else {
                "type": "server_vad", "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 500, "create_response": True}
            await ws.send_json({
                "type": "session.update",
                "session": {
                    "modalities": ["text", "audio"],
                    "voice": args.voice,
                    "instructions": ("你是灵犀语音助手。用中文口语回答，"
                                     "一次最多两三句，简短自然。"),
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": turn_detection,
                }})
            log_event("realtime_start", mode="continuous",
                      barge_in=args.barge_in)

            send_task = None
            if args.wav:
                async def sender():
                    data = read_wav(args.wav)
                    await stream_wav(ws, data)
                    await ws.send_json({"type": "input_audio_buffer.commit"})
                    await ws.send_json({"type": "response.create"})
                send_task = asyncio.create_task(sender())
            else:
                send_task = asyncio.create_task(
                    stream_mic(ws, stop, player, args.barge_in))

            deadline = (time.time() + args.seconds) if args.seconds > 0 else None
            while not stop.is_set():
                if deadline is not None and time.time() > deadline:
                    break
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
                except asyncio.TimeoutError:
                    if send_task.done() and args.wav:
                        break
                    continue
                if msg.type == aiohttp.WSMsgType.TEXT:
                    ev = json.loads(msg.data)
                    typ = ev.get("type", "")
                    if typ == "response.audio.delta":
                        player.write(base64.b64decode(ev.get("delta") or ""))
                        play_from[0] += 1
                    elif typ == "response.audio_transcript.delta":
                        reply_text.append(ev.get("delta") or "")
                    elif typ == "response.audio_transcript.done":
                        reply = "".join(reply_text)[:300]
                        print("助手:", reply, flush=True)
                        turns[0] += 1
                        log_event("realtime_turn", turn=turns[0],
                                  user="".join(transcript)[:300],
                                  reply=reply, brain="bailian-realtime")
                        reply_text.clear()
                    elif typ == "conversation.item.input_audio_transcription.completed":
                        transcript.append(ev.get("transcript", ""))
                        print("用户:", ev.get("transcript", ""), flush=True)
                    elif typ == "input_audio_buffer.speech_started":
                        # 服务端认为你开口了：戴耳机时立刻打断助手
                        if args.barge_in and player.speaking():
                            await ws.send_json({"type": "response.cancel"})
                            player.abort()
                            print("（打断）", flush=True)
                    elif typ == "response.done":
                        if args.wav:
                            break
                    elif typ in ("error", "session.error"):
                        print("服务错误:", json.dumps(ev, ensure_ascii=False)[:300],
                              flush=True)
                        break
                elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.ERROR):
                    break
            stop.set()
            send_task.cancel()
    log_event("realtime_stop", turns=turns[0])
    player.close()
    if args.out:
        player.save(args.out)
        print("回复音频:", args.out, flush=True)
    print("实时语音结束", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default="", help="用 wav 文件替代麦克风")
    ap.add_argument("--seconds", type=float, default=0,
                    help="最长连续秒数，0=一直说到再按热键或 Ctrl+C")
    ap.add_argument("--voice", default="Tina")
    ap.add_argument("--play", action="store_true", help="播放返回音频")
    ap.add_argument("--barge-in", action="store_true",
                    help="助手说话时也听麦克风，开口即打断（建议戴耳机）")
    ap.add_argument("--out", default="", help="保存返回音频的 wav 路径")
    a = ap.parse_args()
    try:
        return asyncio.run(run(a))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
