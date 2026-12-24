"""统一 OCR 入口：RapidOCR 快路径 + PaddleOCR-VL 慢路径。

用法：
    python trae/ocr_tool.py 图片.png                 # 默认 fast（RapidOCR）
    python trae/ocr_tool.py 图片.png --mode slow     # PaddleOCR-VL 结构化 Markdown
    python trae/ocr_tool.py 图片.png --mode both     # 两者都跑并对比
    python trae/ocr_tool.py 图片.png --print-text slow

设计：
  - fast：调用系统 Python 跑 RapidOCR（约 5-10s/页），适合截图批量、纯文本；
  - slow：按需启动 llama-server(8091) + PaddleOCR 流水线（约 1-2 分钟/页），
    输出带标题/表格的 Markdown，跑完即回收服务；
  - 两条路径都写文件并输出一行 JSON 统计，便于脚本调用。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bench_ocr import clean_output, run_paddle, start_server, stop_server  # noqa: E402

SYS_PY = os.environ.get("OCR_PYTHON") or sys.executable
RAPID_WORKER = os.path.join(HERE, "rapid_worker.py")


def run_fast(image: str, outdir: str) -> dict:
    out_md = os.path.join(outdir, "fast.md")
    t0 = time.time()
    proc = subprocess.run([SYS_PY, RAPID_WORKER, image, out_md],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    wall = round(time.time() - t0, 1)
    if proc.returncode != 0:
        return {"engine": "rapidocr", "ok": False,
                "error": (proc.stderr or proc.stdout or "")[-800:]}
    try:
        stats = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        stats = {}
    return {"engine": "rapidocr", "ok": True, "wall_s": wall,
            "output": out_md, **stats}


def run_slow(image: str, outdir: str) -> dict:
    proc = None
    t0 = time.time()
    try:
        proc = start_server("paddle", outdir)
        raw = run_paddle(image, 8091, outdir)
        text = clean_output(raw)
        out_md = os.path.join(outdir, "slow.md")
        with open(out_md, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        lines = text.splitlines()
        return {"engine": "paddleocr-vl", "ok": True,
                "wall_s": round(time.time() - t0, 1), "output": out_md,
                "chars": len(text),
                "table_rows": sum(1 for x in lines if x.strip().startswith("|")),
                "headings": sum(1 for x in lines if x.strip().startswith("#"))}
    except Exception as exc:  # noqa: BLE001
        return {"engine": "paddleocr-vl", "ok": False,
                "wall_s": round(time.time() - t0, 1),
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        stop_server(proc)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--mode", choices=["fast", "slow", "both"], default="fast")
    ap.add_argument("--out", default="")
    ap.add_argument("--print-text", choices=["fast", "slow"], default="")
    a = ap.parse_args()

    image = os.path.abspath(a.image)
    if not os.path.exists(image):
        print(f"image not found: {image}")
        return 1
    outdir = a.out or os.path.join(
        HERE, "runs", "ocr_out",
        os.path.splitext(os.path.basename(image))[0] + "_" + time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(outdir, exist_ok=True)

    results = []
    if a.mode in ("fast", "both"):
        results.append(run_fast(image, outdir))
    if a.mode in ("slow", "both"):
        results.append(run_slow(image, outdir))

    print(json.dumps({"image": image, "mode": a.mode, "outdir": outdir,
                      "results": results}, ensure_ascii=False), flush=True)
    if a.print_text:
        target = os.path.join(outdir, a.print_text + ".md")
        if os.path.exists(target):
            with open(target, encoding="utf-8") as fh:
                print(fh.read(), flush=True)
    return 0 if any(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
