"""视频抽帧 → 视觉模型生成结构化笔记（时间线 / 流程图 / 思维导图）。

用法：
    python trae/video_notes.py --videos "v1.mp4,v2.mp4" --out trae/runs/video_notes_demo
    python trae/video_notes.py --dir <目录> --frames-per-video 1 --no-launch --port 8095
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HOST = "127.0.0.1"
LLAMA = os.environ.get("LLAMA_SERVER", shutil.which("llama-server") or "llama-server")
VISION_MODEL = os.environ.get("VISION_MODEL", os.path.join(HERE, "models", "vision.gguf"))
MMPROJ = os.environ.get("VISION_MMPROJ", os.path.join(HERE, "models", "mmproj.gguf"))

PROMPT = (
    "这些图片按顺序取自一段架构演示视频。请基于画面内容生成中文结构化笔记，"
    "分成三部分：\n"
    "1) 时间线：按发生顺序写出每一步发生了什么（编号列表）；\n"
    "2) 流程图：用 Mermaid flowchart 语法描述步骤之间的关系；\n"
    "3) 思维导图：用缩进列表列出主题、子主题与要点。\n"
    "只依据画面中可见的信息，不要编造；看不清的地方写“画面未显示”。"
)


def probe(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True)
    try:
        return float(out.stdout.strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return 0.0


def extract_frames(video: str, outdir: str, n: int) -> list[str]:
    dur = probe(video)
    if dur <= 0:
        return []
    stem = re.sub(r"[^0-9A-Za-z_-]+", "_", os.path.splitext(os.path.basename(video))[0])
    frames = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        out = os.path.join(outdir, f"{stem}_f{i + 1}.png")
        subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", video,
                        "-frames:v", "1", "-vf", "scale=896:-1", "-y", out],
                       capture_output=True)
        if os.path.exists(out):
            frames.append(out)
    return frames


def wait_ready(port: int, timeout: float = 240) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/props", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--videos", default="")
    ap.add_argument("--dir", default="")
    ap.add_argument("--frames-per-video", type=int, default=1)
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--out", default=os.path.join(HERE, "runs", "video_notes"))
    ap.add_argument("--no-launch", action="store_true")
    a = ap.parse_args()

    videos = [x for x in a.videos.split(",") if x.strip()]
    if a.dir:
        for name in sorted(os.listdir(a.dir)):
            if name.lower().endswith((".mp4", ".mov", ".mkv")):
                videos.append(os.path.join(a.dir, name))
    if not videos:
        print("no videos")
        return 1
    os.makedirs(a.out, exist_ok=True)
    frames = []
    for v in videos:
        frames.extend(extract_frames(v, a.out, a.frames_per_video))
    if not frames:
        print("no frames extracted")
        return 1

    proc = None
    if not a.no_launch:
        argv = [LLAMA, "-m", VISION_MODEL, "--mmproj", MMPROJ, "--host", HOST,
                "--port", str(a.port), "-c", "16384", "-np", "1", "-t", "4",
                "--jinja", "--temp", "0", "--reasoning", "off"]
        log = open(os.path.join(a.out, "server.log"), "w", encoding="utf-8",
                   errors="replace")
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        if not wait_ready(a.port):
            proc.terminate()
            print("server not ready")
            return 1

    content = [{"type": "text", "text": PROMPT}]
    for fp in frames:
        with open(fp, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"}})
    body = {"model": "qwen35", "messages": [{"role": "user", "content": content}],
            "max_tokens": 2048, "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(
        f"http://{HOST}:{a.port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            data = json.load(r)
        text = data["choices"][0]["message"].get("content") or ""
        usage = data.get("usage", {})
    except Exception as exc:  # noqa: BLE001
        text, usage = "", {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()

    out_md = os.path.join(a.out, "notes.md")
    with open(out_md, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    result = {"videos": len(videos), "frames": len(frames),
              "wall_s": round(time.time() - t0, 1), "usage": usage,
              "has_mermaid": "```mermaid" in text,
              "has_timeline": bool(re.search(r"(?m)^\s*1[.、]", text)),
              "has_mindmap": bool(re.search(r"(?m)^\s{2,}[-*]", text)),
              "chars": len(text), "output": out_md}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
