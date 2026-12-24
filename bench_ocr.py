"""OCR 双模型对比：PaddleOCR-VL-1.6 (GGUF) vs Unlimited-OCR-3B (Q4_K_M)。

用法：
    python trae/bench_ocr.py samples --dir trae/runs/ocr_samples
    python trae/bench_ocr.py run --models paddle,unlimited \
        --images trae/runs/ocr_samples --outdir trae/runs/ocr_bench

设计要点：
  - PaddleOCR-VL 走官方部署形态：llama-server 作为 VL 识别后端，paddleocr
    doc_parser 负责版面检测 + 区域裁剪 + Markdown 组装（系统 Python 3.12）。
  - Unlimited-OCR 是整页 VLM：图片直送 /v1/chat/completions，一次输出 Markdown。
  - 每个模型单独起服务、跑完即回收；串行执行避免 32GB 内存争用。
  - 用 SequenceMatcher 对归一化文本算相似度（近似 1-CER），另外统计表格行、
    公式标记、字符数和耗时；真值来自样例生成时写入的 truths.json。
"""
from __future__ import annotations

import argparse
import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from difflib import SequenceMatcher

HERE = os.path.dirname(os.path.abspath(__file__))
LLAMA = os.environ.get("LLAMA_SERVER", shutil.which("llama-server") or "llama-server")
MODEL_DIR = os.environ.get("OCR_MODEL_DIR", os.path.join(HERE, "models", "ocr"))
SYS_PY = os.environ.get("OCR_PYTHON") or sys.executable
HOST = "127.0.0.1"

MODELS = {
    "paddle": {
        "port": 8091,
        "model": os.path.join(MODEL_DIR, "PaddleOCR-VL-1.6-GGUF.gguf"),
        "mmproj": os.path.join(MODEL_DIR, "PaddleOCR-VL-1.6-GGUF-mmproj.gguf"),
        "note": "0.9B VL 识别后端 + 官方 doc_parser 版面流水线",
    },
    "paddle18": {
        "port": 18123,
        "model": os.path.join(os.environ.get("OCR18_MODEL_DIR", os.path.join(HERE, "models", "ocr18")),
                      "PaddleOCR-VL-1.8-GGUF.gguf"),
        "mmproj": os.path.join(os.environ.get("OCR18_MODEL_DIR", os.path.join(HERE, "models", "ocr18")),
                               "PaddleOCR-VL-1.8-GGUF-mmproj.gguf"),
        "ctx": 16384,
        "note": "PaddleOCR-VL-1.8 + PP-DocLayoutV4，paddleocr 3.8 官方 v1.8 流水线",
    },
    "unlimited": {
        "port": 8092,
        "model": os.path.join(MODEL_DIR, "Unlimited-OCR-3B-Q4_K_M.gguf"),
        "mmproj": os.path.join(MODEL_DIR, "mmproj-Unlimited-OCR-3B-F16.gguf"),
        "note": "3B MoE 整页文档 VLM（DeepSeek-OCR 架构）",
    },
}

UNLIMITED_PROMPT = ("Convert this document image to Markdown. Output only Markdown: "
                    "no coordinates, no bounding boxes, no HTML tags. "
                    "Render tables with Markdown pipe syntax and formulas as LaTeX.")

GROUND_RE = re.compile(
    r"^\s*(text|title|table|equation|figure|header|footer|list|reference|formula|"
    r"image|chart|seal|paragraph)\s*\[[^\]]*\]\s*", re.I)


def html_tables_to_md(text: str) -> str:
    def repl(m: re.Match) -> str:
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(0), re.S | re.I)
        out = []
        for i, row in enumerate(rows):
            cells = [re.sub(r"<[^>]+>", "", c).strip()
                     for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
            if not cells:
                continue
            out.append("| " + " | ".join(cells) + " |")
            if i == 0:
                out.append("|" + "---|" * len(cells))
        return "\n".join(out) if out else m.group(0)
    return re.sub(r"<table.*?</table>", repl, text, flags=re.S | re.I)


def clean_output(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        m = GROUND_RE.match(line)
        if m:
            line = line[m.end():]
        lines.append(line)
    return html_tables_to_md("\n".join(lines))



# ---------------------------------------------------------------- 样例
def _font(size: int):
    from PIL import ImageFont
    for path in (os.environ.get("OCR_FONT"),
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"):
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


ZH_TITLE = "季度运营报告"
ZH_LINES = [
    "本季度华东区销售额同比增长百分之十二，主要来自新客户签约。",
    "西北区受物流成本影响，毛利率下降两个百分点，需要优化配送路线。",
    "下季度重点：扩大华南渠道覆盖，并把退货率控制在百分之三以内。",
]


def make_samples(outdir: str) -> dict:
    from PIL import Image, ImageDraw
    os.makedirs(outdir, exist_ok=True)
    truths = {}
    title_f, body_f, cell_f = _font(44), _font(30), _font(26)

    # 1) 中文段落
    img = Image.new("RGB", (1240, 800), "white")
    d = ImageDraw.Draw(img)
    d.text((80, 70), ZH_TITLE, font=title_f, fill="black")
    y = 190
    for line in ZH_LINES:
        d.text((80, y), line, font=body_f, fill="black")
        y += 80
    img.save(os.path.join(outdir, "zh_paragraph.png"))
    truths["zh_paragraph.png"] = ZH_TITLE + "\n" + "\n".join(ZH_LINES)

    # 2) 英文表格
    headers = ["Region", "Q1", "Q2", "Q3"]
    rows = [["East", "120", "135", "150"],
            ["West", "90", "105", "99"],
            ["North", "45", "52", "61"]]
    img = Image.new("RGB", (1240, 800), "white")
    d = ImageDraw.Draw(img)
    d.text((80, 60), "Quarterly Sales", font=title_f, fill="black")
    x0, y0, cw, ch = 80, 180, 260, 90
    for r in range(len(rows) + 1):
        for c in range(len(headers)):
            x1, y1 = x0 + c * cw, y0 + r * ch
            d.rectangle([x1, y1, x1 + cw, y1 + ch], outline="black", width=2)
    for c, h in enumerate(headers):
        d.text((x0 + c * cw + 16, y0 + 24), h, font=cell_f, fill="black")
    for r, row in enumerate(rows, start=1):
        for c, val in enumerate(row):
            d.text((x0 + c * cw + 16, y0 + r * ch + 24), val, font=cell_f, fill="black")
    img.save(os.path.join(outdir, "en_table.png"))
    truths["en_table.png"] = " ".join(headers) + " " + " ".join(
        " ".join(row) for row in rows)

    # 3) 混合：列表 + 公式
    img = Image.new("RGB", (1240, 900), "white")
    d = ImageDraw.Draw(img)
    d.text((80, 60), "Key Metrics", font=title_f, fill="black")
    items = [
        "1. Average latency: 120 ms",
        "2. Throughput: 85 requests per second",
        "3. Error rate: 0.4 percent",
    ]
    y = 170
    for it in items:
        d.text((80, y), it, font=body_f, fill="black")
        y += 70
    d.text((80, y + 30), "Score formula:", font=cell_f, fill="black")
    d.text((80, y + 100), "score = (accuracy + recall) / 2", font=_font(34), fill="black")
    img.save(os.path.join(outdir, "mixed_formula.png"))
    truths["mixed_formula.png"] = "Key Metrics\n" + "\n".join(items) + \
        "\nScore formula:\nscore = (accuracy + recall) / 2"

    with open(os.path.join(outdir, "truths.json"), "w", encoding="utf-8") as fh:
        json.dump(truths, fh, ensure_ascii=False, indent=2)
    return truths


# ---------------------------------------------------------------- 服务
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


def start_server(tag: str, logdir: str) -> subprocess.Popen:
    cfg = MODELS[tag]
    os.makedirs(logdir, exist_ok=True)
    argv = [LLAMA, "-m", cfg["model"], "--mmproj", cfg["mmproj"],
            "--host", HOST, "--port", str(cfg["port"]),
            "-c", str(cfg.get("ctx", 8192)), "-np", "1", "-t", "4",
            "--jinja", "--temp", "0"]
    log = open(os.path.join(logdir, f"server_{tag}.log"), "w",
               encoding="utf-8", errors="replace")
    proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
    if not wait_ready(cfg["port"]):
        proc.terminate()
        raise RuntimeError(f"{tag} server did not become ready; see {log.name}")
    return proc


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------------------------------------------------------------- 推理
def run_unlimited(image_path: str, port: int) -> str:
    with open(image_path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    body = {
        "model": "unlimited-ocr",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": UNLIMITED_PROMPT},
            {"type": "image_url",
             "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ]}],
        "max_tokens": 4096, "temperature": 0,
    }
    req = urllib.request.Request(
        f"http://{HOST}:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        data = json.load(r)
    return data["choices"][0]["message"].get("content") or ""


def run_paddle(image_path: str, port: int, outdir: str, tag: str = "paddle") -> str:
    save_dir = os.path.join(outdir, tag + "_raw",
                            os.path.splitext(os.path.basename(image_path))[0])
    os.makedirs(save_dir, exist_ok=True)
    if tag == "paddle18":
        argv = [os.environ.get("PADDLE18_PYTHON", sys.executable),
                os.path.join(HERE, "runs", "paddle18_runner.py"), "doc_parser",
                "-i", image_path, "--save_path", save_dir,
                "--pipeline_version", "v1.8",
                "--vl_rec_backend", "llama-cpp-server",
                "--vl_rec_server_url", f"http://{HOST}:{port}/v1",
                "--vl_rec_api_model_name", "PaddleOCR-VL-1.8-0.9B",
                "--vl_rec_max_concurrency", "1",
                "--device", "cpu", "--cpu_threads", "4",
                "--use_doc_orientation_classify", "False",
                "--use_doc_unwarping", "False"]
    else:
        argv = [SYS_PY, "-m", "paddleocr", "doc_parser",
                "-i", image_path, "--save_path", save_dir,
                "--pipeline_version", "v1.6",
                "--vl_rec_backend", "llama-cpp-server",
                "--vl_rec_server_url", f"http://{HOST}:{port}/v1",
                "--device", "cpu", "--cpu_threads", "4",
                "--use_doc_orientation_classify", "False",
                "--use_doc_unwarping", "False"]
    proc = subprocess.run(argv, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=1800)
    mds = glob.glob(os.path.join(save_dir, "**", "*.md"), recursive=True)
    if mds:
        with open(max(mds, key=os.path.getmtime), encoding="utf-8") as fh:
            return fh.read()
    return (proc.stdout or "") + "\n" + (proc.stderr or "")[-2000:]


def _norm(text: str) -> str:
    return re.sub(r"[\s|#>*`_\-]+", "", text or "")


def metrics(pred: str, truth: str) -> dict:
    ratio = SequenceMatcher(None, _norm(pred), _norm(truth)).ratio() if truth else None
    lines = (pred or "").splitlines()
    return {
        "chars": len(pred or ""),
        "similarity": round(ratio, 4) if ratio is not None else None,
        "table_rows": sum(1 for x in lines if x.strip().startswith("|")),
        "formula_marks": sum((pred or "").count(x) for x in ("$", "\\frac", "\\sqrt", "^")),
        "headings": sum(1 for x in lines if x.strip().startswith("#")),
    }

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["samples", "run"])
    ap.add_argument("--dir", default=os.path.join(HERE, "runs", "ocr_samples"))
    ap.add_argument("--images", default=os.path.join(HERE, "runs", "ocr_samples"))
    ap.add_argument("--outdir", default="")
    ap.add_argument("--models", default="paddle,unlimited")
    ap.add_argument("--no-launch", action="store_true",
                    help="复用已在运行的 8091/8092 服务")
    a = ap.parse_args()

    if a.cmd == "samples":
        truths = make_samples(a.dir)
        print(f"samples -> {a.dir} ({len(truths)} pages)")
        return 0

    outdir = a.outdir or os.path.join(
        HERE, "runs", time.strftime("ocr_bench_%Y%m%d_%H%M%S"))
    os.makedirs(outdir, exist_ok=True)
    images = sorted(glob.glob(os.path.join(a.images, "*.png")))
    if not images:
        print(f"no png images under {a.images}; run `samples` first")
        return 1
    truths_path = os.path.join(a.images, "truths.json")
    truths = {}
    if os.path.exists(truths_path):
        with open(truths_path, encoding="utf-8") as fh:
            truths = json.load(fh)

    summary = {"outdir": outdir, "images": [os.path.basename(p) for p in images],
               "models": {}}
    for tag in [x.strip() for x in a.models.split(",") if x.strip()]:
        if tag not in MODELS:
            print(f"skip unknown model: {tag}")
            continue
        cfg = MODELS[tag]
        for path in (cfg["model"], cfg["mmproj"]):
            if not os.path.exists(path):
                raise SystemExit(f"missing model file: {path}")
        proc = None if a.no_launch else start_server(tag, outdir)
        rows = []
        try:
            for img in images:
                name = os.path.basename(img)
                t0 = time.time()
                try:
                    if tag in ("paddle", "paddle18"):
                        text = run_paddle(img, cfg["port"], outdir, tag)
                    else:
                        text = run_unlimited(img, cfg["port"])
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    text, err = "", f"{type(exc).__name__}: {exc}"
                elapsed = round(time.time() - t0, 1)
                raw_path = os.path.join(outdir, tag + "_raw",
                                        os.path.splitext(name)[0] + ".txt")
                os.makedirs(os.path.dirname(raw_path), exist_ok=True)
                with open(raw_path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                text = clean_output(text)
                model_dir = os.path.join(outdir, tag)
                os.makedirs(model_dir, exist_ok=True)
                out_md = os.path.join(model_dir, os.path.splitext(name)[0] + ".md")
                with open(out_md, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                row = {"image": name, "elapsed_s": elapsed, "error": err,
                       "output": out_md,
                       **metrics(text, truths.get(name, ""))}
                rows.append(row)
                print(json.dumps({"model": tag, **row}, ensure_ascii=False), flush=True)
        finally:
            stop_server(proc)
        summary["models"][tag] = {
            "note": cfg["note"],
            "rows": rows,
            "mean_similarity": round(
                sum(r["similarity"] for r in rows if r["similarity"] is not None)
                / max(1, sum(1 for r in rows if r["similarity"] is not None)), 4),
            "total_s": round(sum(r["elapsed_s"] for r in rows), 1),
        }

    with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    print("SUMMARY " + os.path.join(outdir, "summary.json"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
