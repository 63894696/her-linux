"""通用本地模型评测：文本抽取质量 + 可选视觉 OCR。

用法：
    python trae/bench_models.py --gguf <path> [--mmproj <path>] [--port 8093] --label lfm3q4
    python trae/bench_models.py --no-launch --port 8082 --label l1_baseline
视觉测试默认用 trae/runs/ocr_web/webpage.png；可用 --image 指定。

判据（确定性）：
  文本抽取：只输出 JSON，检查 vendor/total/date 三个字段，每个 1 分。
  视觉 OCR：与 truths.json 做归一化文本相似度（近似 1-CER）+ 耗时。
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
sys.path.insert(0, HERE)
from bench_ocr import clean_output, metrics  # noqa: E402

LLAMA = os.environ.get("HER_LLAMA_SERVER") or shutil.which("llama-server") or "llama-server"
HOST = os.environ.get("HER_BENCH_HOST") or "127.0.0.1"
DEFAULT_IMAGE = os.path.join(HERE, "runs", "ocr_web", "webpage.png")
TRUTH = os.path.join(HERE, "runs", "ocr_web", "truths.json")

EXTRACT_PROMPT = (
    "你是信息抽取器。只输出一个 JSON 对象，不要解释，不要代码块。\n"
    "字段：vendor（供方名称）、total（金额，字符串，保留两位小数、不带货币符号）、"
    "date（开票日期，YYYY-MM-DD）。\n"
    "文本：发票号 2026-0912，供方：晨光文具，金额 1,280.50 元，开票日期 2026-09-12。"
)
EXPECTED = {"vendor": "晨光文具", "total": "1280.50", "date": "2026-09-12"}

LONG_PROMPT = (
    "你是合同信息抽取器。只输出一个 JSON 对象，不要解释，不要代码块。\n"
    "字段：party_a、party_b（公司全称）、amount（合同总金额，字符串，保留两位小数、"
    "不带货币符号）、effective_date（生效日期 YYYY-MM-DD）、delivery_days（交付周期，"
    "整数）、penalty_rate（逾期违约金日比例，小数，如 0.003）。\n"
    "合同文本：\n"
    "甲方：杭州云杉科技有限公司\n乙方：北京青禾数据服务有限公司\n"
    "双方于二〇二六年十一月三日签订《数据服务合同》。合同总金额为人民币贰拾捌万陆仟元整"
    "（286,000.00 元）。\n"
    "服务生效日期为 2026-11-10，交付周期为 45 个自然日。若乙方逾期交付，每逾期一日按"
    "合同总额的千分之三支付违约金；逾期超过三十日，甲方有权解除合同。\n"
    "争议解决方式：提交杭州仲裁委员会仲裁。"
)
LONG_EXPECTED = {"party_a": "杭州云杉科技有限公司", "party_b": "北京青禾数据服务有限公司",
                 "amount": "286000.00", "effective_date": "2026-11-10",
                 "delivery_days": 45, "penalty_rate": 0.003}

INSTR_PROMPT = (
    "请阅读下面文字，用恰好 3 条要点总结。每条以 \"- \" 开头，每条不超过 20 个汉字，"
    "不要输出其它任何内容。\n文字：本地模型服务在本次升级中新增了三项能力。"
    "第一，支持网页截图转结构化 Markdown，表格和标题可以完整保留。"
    "第二，文本抽取接口通过统一 JSON 协议返回，平均延迟下降四成。"
    "第三，所有模型权重均在本机离线运行，数据不出局域网，适合处理敏感资料。"
)

VISION_PROMPT = ("Convert this document image to Markdown. Output only Markdown: "
                 "no coordinates, no bounding boxes, no HTML tags. Render tables "
                 "with Markdown pipe syntax and formulas as LaTeX.")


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


def chat(port: int, content, max_tokens: int = 1024) -> dict:
    body = {"model": "local", "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens, "temperature": 0}
    req = urllib.request.Request(
        f"http://{HOST}:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=1800) as r:
        data = json.load(r)
    msg = data["choices"][0]["message"]
    return {"content": msg.get("content") or "", "usage": data.get("usage", {}),
            "wall_s": round(time.time() - t0, 1)}


def parse_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:  # noqa: BLE001
                return None
    return None


def run_text(port: int) -> dict:
    out = chat(port, EXTRACT_PROMPT, 512)
    data = parse_json(out["content"]) or {}
    total = str(data.get("total", "")).replace(",", "")
    score = sum([data.get("vendor") == EXPECTED["vendor"],
                 total == EXPECTED["total"],
                 data.get("date") == EXPECTED["date"]])
    return {"score": int(score), "parsed": data, "raw": out["content"][:800],
            "wall_s": out["wall_s"], "usage": out["usage"]}


def run_long(port: int) -> dict:
    out = chat(port, LONG_PROMPT, 512)
    data = parse_json(out["content"]) or {}
    amount = str(data.get("amount", "")).replace(",", "")
    penalty = data.get("penalty_rate", "")
    if isinstance(penalty, str) and ("千分之三" in penalty or "0.3%" in penalty):
        penalty = "0.003"
    try:
        penalty_ok = abs(float(penalty) - 0.003) < 1e-6
    except Exception:  # noqa: BLE001
        penalty_ok = False
    checks = {
        "party_a": data.get("party_a") == LONG_EXPECTED["party_a"],
        "party_b": data.get("party_b") == LONG_EXPECTED["party_b"],
        "amount": amount == LONG_EXPECTED["amount"],
        "effective_date": data.get("effective_date") == LONG_EXPECTED["effective_date"],
        "delivery_days": str(data.get("delivery_days")) == "45",
        "penalty_rate": penalty_ok,
    }
    return {"score": int(sum(checks.values())), "checks": checks,
            "parsed": data, "raw": out["content"][:800],
            "wall_s": out["wall_s"], "usage": out["usage"]}


def run_instr(port: int) -> dict:
    out = chat(port, INSTR_PROMPT, 300)
    text = out["content"].strip()
    bullets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("- ")]
    bodies = [b[2:].strip() for b in bullets]
    groups = [("截图", "Markdown", "表格"), ("JSON", "抽取", "延迟"),
              ("离线", "数据", "权重")]
    covered = 0
    for body in bodies:
        if any(any(k in body for k in g) for g in groups):
            covered += 1
    checks = {
        "exactly_three": len(bullets) == 3,
        "each_le_20": bool(bodies) and all(len(b) <= 20 for b in bodies),
        "topic_coverage": covered == 3 and len(bodies) == 3,
    }
    return {"score": int(sum(checks.values())), "checks": checks,
            "bullets": bullets, "raw": out["content"][:600],
            "wall_s": out["wall_s"], "usage": out["usage"]}


def run_vision(port: int, image: str, truths: dict) -> dict:
    with open(image, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    content = [{"type": "text", "text": VISION_PROMPT},
               {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
    out = chat(port, content, 4096)
    text = clean_output(out["content"])
    m = metrics(text, truths.get(os.path.basename(image), ""))
    return {"similarity": m["similarity"], "chars": m["chars"],
            "table_rows": m["table_rows"], "wall_s": out["wall_s"],
            "usage": out["usage"], "text": text}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gguf")
    ap.add_argument("--mmproj", default="")
    ap.add_argument("--port", type=int, default=8093)
    ap.add_argument("--label", required=True)
    ap.add_argument("--no-launch", action="store_true")
    ap.add_argument("--image", default=DEFAULT_IMAGE)
    ap.add_argument("--tests", default="extract",
                    help="逗号分隔：extract,long,instr")
    ap.add_argument("--no-vision", action="store_true")
    ap.add_argument("--outdir", default="")
    a = ap.parse_args()

    outdir = a.outdir or os.path.join(HERE, "runs", "model_eval", a.label)
    os.makedirs(outdir, exist_ok=True)
    truths = {}
    if os.path.exists(TRUTH):
        with open(TRUTH, encoding="utf-8") as fh:
            truths = json.load(fh)

    proc = None
    if not a.no_launch:
        if not a.gguf or not os.path.exists(a.gguf):
            raise SystemExit(f"missing gguf: {a.gguf}")
        argv = [LLAMA, "-m", a.gguf, "--host", HOST, "--port", str(a.port),
                "-c", "8192", "-np", "1", "-t", "4", "--jinja", "--temp", "0"]
        if a.mmproj:
            argv += ["--mmproj", a.mmproj]
        log = open(os.path.join(outdir, "server.log"), "w",
                   encoding="utf-8", errors="replace")
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        if not wait_ready(a.port):
            proc.terminate()
            print(json.dumps({"label": a.label, "error": "server not ready"},
                             ensure_ascii=False))
            return 1

    result = {"label": a.label, "port": a.port, "gguf": a.gguf or "",
              "mmproj": a.mmproj or "", "tests": {}}
    runners = {"extract": run_text, "long": run_long, "instr": run_instr}
    try:
        for name in [x.strip() for x in a.tests.split(",") if x.strip()]:
            if name not in runners:
                continue
            try:
                result["tests"][name] = runners[name](a.port)
            except Exception as exc:  # noqa: BLE001
                result["tests"][name] = {"error": f"{type(exc).__name__}: {exc}"}
        if a.mmproj and not a.no_vision and os.path.exists(a.image):
            try:
                v = run_vision(a.port, a.image, truths)
                with open(os.path.join(outdir, "vision.md"), "w",
                          encoding="utf-8", newline="\n") as fh:
                    fh.write(v.pop("text"))
                result["vision"] = v
            except Exception as exc:  # noqa: BLE001
                result["vision"] = {"error": f"{type(exc).__name__}: {exc}"}
        with open(os.path.join(outdir, "tests.json"), "w", encoding="utf-8") as fh:
            json.dump(result["tests"], fh, ensure_ascii=False, indent=2)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()

    with open(os.path.join(outdir, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
