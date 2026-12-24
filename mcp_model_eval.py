"""Sequential end-to-end evaluation of local models through the real MCP stdio server.

This is an evaluation harness, not a test suite. It starts one llama-server at a time,
launches local_mcp_server.py as a subprocess, performs MCP JSON-RPC initialization and
tools/call, scores deterministic task artifacts, and stops the model afterwards.

Examples:
    python trae/mcp_model_eval.py --models l1,l2,qwen35
    python trae/mcp_model_eval.py --models embed_qwen,rerank
    python trae/mcp_model_eval.py --models asr_qwen17
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from difflib import SequenceMatcher

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, AGENT_ROOT)

from bench_models import (  # noqa: E402
    EXPECTED, INSTR_PROMPT, LONG_EXPECTED, LONG_PROMPT, EXTRACT_PROMPT,
    parse_json,
)
from bench_ocr import clean_output, metrics  # noqa: E402
from tasks import TASKS  # noqa: E402

PY = os.path.join(AGENT_ROOT, "venv", "Scripts", "python.exe")
if not os.path.exists(PY):
    PY = sys.executable
LLAMA = r"D:\models\llamacpp\b13032\llama-server.exe"
RUN_ROOT = os.path.join(HERE, "runs", "model_mcp_eval")
ASR_TEXT = "本地模型通过模型上下文协议调用子代工具，所有数据都保留在这台电脑上。"
RESEARCH_PROMPT = """只依据下列资料回答，不要使用资料外知识。找不到的字段填 unknown。
只输出 JSON，字段为 sync_interval、primary、monthly_backup_retention、sources。
sources 只能填写实际支撑答案的资料编号数组。

[A] 文件服务器每周日 02:00 执行普通文件备份，保留 4 份周备份。
[B] CalDAV 主库运行在 VPS，SF01 是温备节点；主库每 5 分钟向 SF01 同步一次日历数据。
[C] Immich 照片服务默认关闭机器学习容器，只通过 Tailscale 内网访问。

问题：CalDAV 主库在哪里？多久向温备同步一次？月备份保留多少份？"""

MODELS = {
    "l1": {
        "kind": "chat", "port": 8102,
        "model": r"D:\models\gguf\DR-Tulu2-4B-Q4_K_M.gguf", "ctx": 16384,
        "reasoning": "off", "code": True,
    },
    "l2": {
        "kind": "chat", "port": 8105,
        "model": r"D:\models\gguf\MiniCPM5-15B-A2.5B-Q4_K_M.gguf", "ctx": 16384,
        "thinking_off": True, "code": True,
    },
    "qwen35": {
        "kind": "chat", "port": 8106,
        "model": r"D:\models\qwen35\Qwen3.5-9B-Q4_K_M.gguf",
        "mmproj": r"D:\models\qwen35\mmproj-F16.gguf", "ctx": 16384,
        "thinking_off": True, "vision": True,
    },
    "paddleocr": {
        "kind": "chat", "port": 8109,
        "model": r"D:\models\gguf\ocr\PaddleOCR-VL-1.6-GGUF.gguf",
        "mmproj": r"D:\models\gguf\ocr\PaddleOCR-VL-1.6-GGUF-mmproj.gguf",
        "ctx": 8192, "vision": True,
    },
    "embed_qwen": {
        "kind": "embedding", "port": 28112,
        "model": r"D:\models\gguf\Qwen3-Embedding-0.6B-Q8_0.gguf", "ctx": 8192,
        "extra": ["--embedding", "--pooling", "last"],
    },
    "embed_nemotron": {
        "kind": "embedding", "port": 28110,
        "model": r"D:\models\gguf\nemotron-embed\Nemotron-3.5-Embed-1B-Q8_0.gguf",
        "ctx": 8192,
        "extra": ["--embedding", "--pooling", "mean"],
        "query_prefix": "query: ",
        "document_prefix": "passage: ",
    },
    "rerank": {
        "kind": "rerank", "port": 8112,
        "model": r"D:\models\gguf\qwen3-reranker-0.6b-q8_0.gguf", "ctx": 8192,
        "extra": ["--rerank", "--pooling", "rank"],
    },
    "asr_qwen17": {
        "kind": "asr", "port": 28116,
        "model": r"D:\models\asr\Qwen3-ASR-1.7B-Q8_0.gguf",
        "mmproj": r"D:\models\asr\mmproj-Qwen3-ASR-1.7B-Q8_0.gguf", "ctx": 8192,
    },
}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_props(port: int, timeout: float = 240) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/props", timeout=2) as r:
                return json.load(r)
        except Exception:  # noqa: BLE001
            time.sleep(2)
    return None


class McpClient:
    def __init__(self, root: str, profile: str = "full"):
        self.root = root
        self.proc = subprocess.Popen(
            [PY, os.path.join(AGENT_ROOT, "local_mcp_server.py"), "--root", root,
             "--profile", profile],
            cwd=AGENT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)
        self.next_id = 0
        self._send("initialize", {"protocolVersion": "2025-06-18", "params": {}})
        # The first _send is a request with id; notifications/initialized follows.
        self._notify("notifications/initialized", {})

    def _send(self, method: str, params: dict) -> dict:
        self.next_id += 1
        mid = self.next_id
        msg = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read()[-2000:] if self.proc.stderr else ""
                raise RuntimeError(f"MCP exited: {err}")
            response = json.loads(line)
            if response.get("id") != mid:
                continue
            if "error" in response:
                raise RuntimeError(response["error"])
            return response["result"]

    def _notify(self, method: str, params: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def call(self, name: str, arguments: dict, timeout_s: float = 1800) -> dict:
        # timeout_s is enforced by the underlying model HTTP call; stdio read itself
        # remains blocking so a long local generation is not abandoned mid-request.
        del timeout_s
        result = self._send("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(x.get("text", "") for x in result.get("content", [])
                         if x.get("type") == "text")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = {"text": text}
        return {"isError": result.get("isError", False), "text": text, "data": parsed}

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def start_model(name: str, spec: dict, outdir: str) -> subprocess.Popen:
    argv = [LLAMA, "-m", spec["model"], "--host", "127.0.0.1",
            "--port", str(spec["port"]), "-c", str(spec["ctx"]),
            "-np", "1", "-t", "4", "--jinja"]
    if spec.get("mmproj"):
        argv += ["--mmproj", spec["mmproj"]]
    if spec.get("reasoning"):
        argv += ["--reasoning", spec["reasoning"]]
    argv += spec.get("extra", [])
    log_path = os.path.join(outdir, "server.log")
    log(f"start {name}: port {spec['port']}")
    fh = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(argv, stdout=fh, stderr=subprocess.STDOUT)
    props = wait_props(spec["port"])
    if not props:
        proc.terminate()
        raise RuntimeError(f"{name} not ready; see {log_path}")
    return proc


def stop_model(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    time.sleep(2)


def infer(client: McpClient, spec: dict, prompt: str, max_tokens: int = 768,
         image_path: str = "") -> dict:
    args = {"base_url": f"http://127.0.0.1:{spec['port']}/v1",
            "model": "local", "prompt": prompt, "max_tokens": max_tokens,
            "timeout_s": 1200}
    if spec.get("thinking_off"):
        args["chat_template_kwargs"] = {"enable_thinking": False}
    if image_path:
        args["image_path"] = image_path
    response = client.call("local_infer", args)
    data = response["data"]
    if response["isError"] or "content" not in data:
        raise RuntimeError(response["text"][:1000])
    return data


def score_extract(data: dict) -> dict:
    parsed = parse_json(data.get("content", "")) or {}
    total = str(parsed.get("total", "")).replace(",", "")
    checks = {
        "vendor": parsed.get("vendor") == EXPECTED["vendor"],
        "total": total == EXPECTED["total"],
        "date": parsed.get("date") == EXPECTED["date"],
    }
    return {"pass": all(checks.values()), "score": sum(checks.values()),
            "checks": checks, "parsed": parsed, "raw": data.get("content", "")[:1200],
            "wall_s": data.get("wall_s"), "usage": data.get("usage")}


def score_long(data: dict) -> dict:
    parsed = parse_json(data.get("content", "")) or {}
    amount = str(parsed.get("amount", "")).replace(",", "")
    penalty = parsed.get("penalty_rate", "")
    if isinstance(penalty, str) and ("千分之三" in penalty or "0.3%" in penalty):
        penalty = "0.003"
    try:
        penalty_ok = abs(float(penalty) - 0.003) < 1e-6
    except Exception:  # noqa: BLE001
        penalty_ok = False
    checks = {
        "party_a": parsed.get("party_a") == LONG_EXPECTED["party_a"],
        "party_b": parsed.get("party_b") == LONG_EXPECTED["party_b"],
        "amount": amount == LONG_EXPECTED["amount"],
        "effective_date": parsed.get("effective_date") == LONG_EXPECTED["effective_date"],
        "delivery_days": str(parsed.get("delivery_days")) == "45",
        "penalty_rate": penalty_ok,
    }
    return {"pass": all(checks.values()), "score": sum(checks.values()),
            "checks": checks, "parsed": parsed, "raw": data.get("content", "")[:1600],
            "wall_s": data.get("wall_s"), "usage": data.get("usage")}


def run_chat_tests(client: McpClient, spec: dict, work: str,
                   only: set[str] | None = None) -> dict:
    selected = only or set()
    result = {}

    def wanted(name: str) -> bool:
        return not selected or name in selected

    if wanted("extract"):
        try:
            result["extract"] = score_extract(infer(client, spec, EXTRACT_PROMPT, 512))
        except Exception as exc:  # noqa: BLE001
            result["extract"] = {"pass": False, "error": str(exc)[:1200]}
    if wanted("long"):
        try:
            result["long"] = score_long(infer(client, spec, LONG_PROMPT, 768))
        except Exception as exc:  # noqa: BLE001
            result["long"] = {"pass": False, "error": str(exc)[:1200]}
    if wanted("research"):
        try:
            data = infer(client, spec, RESEARCH_PROMPT, 512)
            parsed = parse_json(data.get("content", "")) or {}
            checks = {
                "sync_interval": "5" in str(parsed.get("sync_interval", "")),
                "primary": "VPS" in str(parsed.get("primary", "")),
                "unknown_retention": str(parsed.get("monthly_backup_retention", "")).lower() == "unknown",
                "sources": parsed.get("sources") == ["B"],
            }
            result["research"] = {"pass": all(checks.values()), "checks": checks,
                                  "parsed": parsed, "raw": data.get("content", "")[:1600],
                                  "wall_s": data.get("wall_s"), "usage": data.get("usage")}
        except Exception as exc:  # noqa: BLE001
            result["research"] = {"pass": False, "error": str(exc)[:1200]}
    if wanted("instruction"):
        try:
            data = infer(client, spec, INSTR_PROMPT, 384)
            text = data.get("content", "").strip()
            bullets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("- ")]
            bodies = [b[2:].strip() for b in bullets]
            groups = [("截图", "Markdown", "表格"), ("JSON", "抽取", "延迟"),
                      ("离线", "数据", "权重")]
            covered = 0
            for body in bodies:
                if any(any(key in body for key in group) for group in groups):
                    covered += 1
            checks = {"exactly_three": len(bullets) == 3,
                      "each_le_20": bool(bodies) and all(len(b) <= 20 for b in bodies),
                      "topic_coverage": covered == 3 and len(bodies) == 3}
            result["instruction"] = {"pass": all(checks.values()), "checks": checks,
                                     "raw": text[:1200], "wall_s": data.get("wall_s"),
                                     "usage": data.get("usage")}
        except Exception as exc:  # noqa: BLE001
            result["instruction"] = {"pass": False, "error": str(exc)[:1200]}
    if spec.get("vision") and wanted("vision"):
        source = os.path.join(AGENT_ROOT, "trae", "runs", "ocr_samples", "en_table.png")
        image = os.path.join(work, "en_table.png")
        shutil.copy2(source, image)
        rel = os.path.basename(image)
        prompt = ("Read this document image. Output only the table as Markdown pipe table. "
                  "Preserve every header and numeric value; no explanation.")
        try:
            data = infer(client, spec, prompt, 1500, rel)
            text = clean_output(data.get("content", ""))
            required = ["Region", "Q1", "Q2", "Q3", "East", "120", "135", "150",
                        "West", "90", "105", "99", "North", "45", "52", "61"]
            missing = [x for x in required if x not in text]
            result["vision_table"] = {"pass": not missing, "missing": missing,
                                      "raw": text[:3000], "wall_s": data.get("wall_s"),
                                      "usage": data.get("usage")}
        except Exception as exc:  # noqa: BLE001
            result["vision_table"] = {"pass": False, "error": str(exc)[:1200]}
    return result


def run_code_test(name: str, client: McpClient, spec: dict, work: str) -> dict:
    taskdir = os.path.join(work, "code_t4")
    os.makedirs(taskdir, exist_ok=True)
    task = next(x for x in TASKS if x["id"] == "T4_bugfix")
    task["setup"](taskdir)
    request = {
        "prompt": task["prompt"], "workdir": "code_t4",
        "base_url": f"http://127.0.0.1:{spec['port']}/v1", "model": "local",
        "task_id": "T4_bugfix", "max_rounds": 8, "timeout_s": 1200,
        "token_budget": 50000, "max_tokens": 1024, "wait_s": 0,
    }
    response = client.call("code_dispatch", request)
    record = response["data"]
    job_id = record.get("job_id")
    if not job_id:
        return {"pass": False, "error": response["text"][:1600]}
    deadline = time.time() + 1500
    while time.time() < deadline:
        response = client.call("code_job", {"job_id": job_id, "wait_s": 60})
        record = response["data"]
        if record.get("status") in ("done", "failed", "cancelled"):
            break
    result = record.get("result") or {}
    return {"pass": result.get("passed") is True, "status": record.get("status"),
            "failure_code": result.get("failure_code"), "why": result.get("why"),
            "rounds": result.get("rounds"), "tool_calls": result.get("tool_calls"),
            "tokens": result.get("tokens"), "elapsed_s": result.get("elapsed_s"),
            "job_id": job_id}


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def run_embedding(client: McpClient, spec: dict) -> dict:
    query = "如何备份 CalDAV 日历数据？"
    docs = [
        "Radicale 日历主库每五分钟同步到 SF01 温备节点。",
        "Immich 的照片缩略图和机器学习任务已关闭。",
        "邮件发送前会生成确认草稿，避免误发。",
    ]
    response = client.call("local_embed", {
        "base_url": f"http://127.0.0.1:{spec['port']}/v1", "model": "local",
        "texts": [query] + docs,
    })
    data = response["data"]
    if response["isError"] or not data.get("vectors"):
        return {"pass": False, "error": response["text"][:1200]}
    vectors = data["vectors"]
    scores = [cosine(vectors[0], v) for v in vectors[1:]]
    ranking = sorted(range(len(docs)), key=lambda i: scores[i], reverse=True)
    return {"pass": ranking[0] == 0, "ranking": ranking, "scores": scores,
            "dims": data.get("dims"), "wall_s": data.get("wall_s")}


def run_rerank(client: McpClient, spec: dict) -> dict:
    cases = [
        {"query": "如何备份 CalDAV 日历数据？", "expected": 1,
         "documents": [
             "Immich 的照片缩略图和机器学习任务已关闭。",
             "Radicale 日历主库每五分钟同步到 SF01 温备节点。",
             "邮件发送前会生成确认草稿，避免误发。"]},
        {"query": "怎样减少 Immich 的内存占用？", "expected": 0,
         "documents": [
             "Immich 部署时关闭机器学习容器并限制服务内存上限。",
             "CalDAV 主库每五分钟向温备节点同步。",
             "Confucius4 用于语音识别，不负责照片缩略图。"]},
        {"query": "怎样避免误发邮件？", "expected": 2,
         "documents": [
             "Qwen3-ASR 可用于离线语音转写。",
             "向量模型把文本编码为 1024 维向量。",
             "AgentMail 发信和回复前必须显示确认弹窗。"]},
    ]
    runs = []
    for case in cases:
        response = client.call("local_rerank", {
            "base_url": f"http://127.0.0.1:{spec['port']}/v1", "model": "local",
            "query": case["query"], "documents": case["documents"],
        })
        data = response["data"]
        if response["isError"] or "results" not in data:
            runs.append({"pass": False, "error": response["text"][:1200]})
            continue
        results = data["results"]
        ranked = [item.get("index") for item in results
                  if isinstance(item.get("index"), int)]
        scores = {item.get("index"): item.get("relevance_score")
                  for item in results if isinstance(item.get("index"), int)}
        top = ranked[0] if ranked else None
        top_score = scores.get(top, 0) or 0
        other_scores = [v for i, v in scores.items() if i != top]
        margin = top_score - max(other_scores or [0])
        runs.append({"query": case["query"], "expected": case["expected"],
                     "top": top, "ranked_indices": ranked, "scores": scores,
                     "margin": margin, "pass": top == case["expected"],
                     "wall_s": data.get("wall_s")})
    return {"pass": all(x.get("pass") for x in runs), "cases": runs}


def make_asr_audio(outdir: str) -> str:
    path = os.path.join(outdir, "asr_sample.wav")
    if os.path.exists(path):
        return path
    import wave
    from System.Speech.Synthesis import SpeechSynthesizer  # type: ignore
    # pythonnet is not assumed; PowerShell synthesis is handled by caller fallback.
    del wave, SpeechSynthesizer
    raise RuntimeError("ASR fixture missing; run with a prebuilt WAV")


def transcribe_similarity(text: str, truth: str) -> float:
    def norm(s: str) -> str:
        return re.sub(r"[\s，。！？；：、,.!?;:\"'“”‘’（）()【】\[\]]+", "", s)
    return round(SequenceMatcher(None, norm(text), norm(truth)).ratio(), 4)


def run_asr(client: McpClient, spec: dict, audio: str, work: str,
            reference: str = ASR_TEXT, language: str = "zh") -> dict:
    rel = os.path.relpath(audio, work).replace("\\", "/")
    response = client.call("local_transcribe", {
        "base_url": f"http://127.0.0.1:{spec['port']}/v1", "model": "local",
        "audio_path": rel, "language": language,
    })
    data = response["data"]
    if response["isError"] or "text" not in data:
        return {"pass": False, "error": response["text"][:1600]}
    text = data.get("text", "")
    similarity = transcribe_similarity(text, reference)
    return {"pass": similarity >= 0.85, "similarity": similarity, "text": text,
            "reference": reference, "wall_s": data.get("wall_s")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="l1,l2,qwen35")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--audio", default="")
    ap.add_argument("--reference", default=ASR_TEXT,
                    help="expected transcript for --audio; do not reuse another fixture's text")
    ap.add_argument("--language", default="zh")
    ap.add_argument("--skip-code", action="store_true")
    ap.add_argument("--only", default="", help="comma list: extract,long,instruction,vision,code")
    a = ap.parse_args()
    names = [x.strip() for x in a.models.split(",") if x.strip()]
    unknown = [x for x in names if x not in MODELS]
    if unknown:
        raise SystemExit(f"unknown models {unknown}; choices={list(MODELS)}")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    outroot = os.path.abspath(a.outdir or os.path.join(RUN_ROOT, stamp))
    os.makedirs(outroot, exist_ok=True)
    summary_path = os.path.join(outroot, "summary.json")
    summary = {"started_at": time.time(), "models": {}}
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    for name in names:
        spec = MODELS[name]
        missing = [spec[k] for k in ("model", "mmproj") if spec.get(k) and not os.path.exists(spec[k])]
        if missing:
            summary["models"][name] = {"pass": False, "error": f"missing files: {missing}"}
            continue
        outdir = os.path.join(outroot, name)
        work = os.path.join(outdir, "mcp_root")
        os.makedirs(work, exist_ok=True)
        proc = None
        client = None
        started = time.time()
        try:
            proc = start_model(name, spec, outdir)
            client = McpClient(work)
            report = {"kind": spec["kind"], "port": spec["port"],
                      "model": spec["model"], "tests": {}}
            if spec["kind"] == "chat":
                if not only or only & {"extract", "long", "research", "instruction", "vision"}:
                    chat = run_chat_tests(client, spec, work, only)
                    report["tests"].update(chat)
                if spec.get("code") and not a.skip_code and (not only or "code" in only):
                    report["tests"]["code"] = run_code_test(name, client, spec, work)
            elif spec["kind"] == "embedding":
                report["tests"]["embedding"] = run_embedding(client, spec)
            elif spec["kind"] == "rerank":
                report["tests"]["rerank"] = run_rerank(client, spec)
            elif spec["kind"] == "asr":
                audio = a.audio or os.path.join(RUN_ROOT, "asr_sample.wav")
                if not os.path.exists(audio):
                    raise RuntimeError(f"ASR audio not found: {audio}")
                # Copy into this model's MCP root so path containment is explicit.
                local_audio = os.path.join(work, os.path.basename(audio))
                shutil.copy2(audio, local_audio)
                report["tests"]["asr"] = run_asr(
                    client, spec, local_audio, work, a.reference, a.language)
            report["elapsed_s"] = round(time.time() - started, 1)
            report["pass"] = all(v.get("pass") is True for v in report["tests"].values())
            summary["models"][name] = report
            log(f"{name}: pass={report['pass']} elapsed={report['elapsed_s']}s")
        except Exception as exc:  # noqa: BLE001 - preserve per-model failure and continue
            summary["models"][name] = {"pass": False, "elapsed_s": round(time.time() - started, 1),
                                       "error": f"{type(exc).__name__}: {exc}"}
            log(f"{name}: ERROR {exc}")
        finally:
            if client:
                client.close()
            if proc:
                stop_model(proc)
            with open(summary_path, "w", encoding="utf-8") as fh:
                json.dump(summary, fh, ensure_ascii=False, indent=2)
    summary["finished_at"] = time.time()
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    log(f"summary -> {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
