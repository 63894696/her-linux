"""Deterministic elimination benchmarks for local model families.

Retrieval: compare Qwen3-Embedding and Harrier on the same labeled candidate
corpus, with and without the official query instruction.

ASR: compare non-streaming /audio/transcriptions on the same WAV fixtures and
compute normalized character error rate plus latency.

Uses the real MCP stdio server and mcp_model_eval's process helpers.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from mcp_model_eval import MODELS, McpClient, start_model, stop_model, log  # noqa: E402

OUT_ROOT = os.path.join(HERE, "runs", "model_selection")
INSTRUCT = ("Instruct: Given a web search query, retrieve relevant passages "
            "that answer the query\nQuery: {query}")

DOCUMENTS = [
    "Radicale 日历主库运行在 VPS，每五分钟向 SF01 温备节点同步 CalDAV 数据。",
    "CalDAV 支持创建、删除和查询日程，多账户之间的数据目录相互隔离。",
    "VPS 的普通文件备份每天执行一次，保留四份周备份，不包含日历数据库。",
    "Immich 部署时关闭机器学习容器，并限制各服务内存上限。",
    "Immich 仅通过 Tailscale 内网访问，没有开放公网入口。",
    "AgentMail 发信和回复前生成确认草稿，用户确认后才真正发送。",
    "CalDAV 的删除操作也需要用户确认，避免误删日程。",
    "Qwen3-ASR 0.6B 与 1.7B 可离线把 WAV 音频转写为文字。",
    "Qwen3-ASR 的文本转写与 Fish Audio 语音合成属于不同能力。",
    "Qwen3-Reranker 对向量召回后的候选文档进行交叉编码精排。",
    "Embedding 模型把查询和文档编码为 1024 维向量，用于语义召回。",
    "DR-Tulu2 可根据给定资料回答问题，并在证据不足时返回 unknown。",
    "Qwen3.5-9B 可读取视频抽帧并生成时间线、流程图和思维导图。",
    "PaddleOCR 配合版面分析恢复扫描文档中的标题、表格和公式。",
    "代码 harness 在结束后独立运行 pytest 和 task gate，不相信模型自述完成。",
    "模型说 DONE 不代表任务通过，必须检查磁盘产物和机械验收结果。",
    "The visual language model can inspect sampled video frames and produce structured notes.",
    "The OCR pipeline recognizes text and tables in scanned documents, not video timelines.",
]

QUERIES = [
    {"query": "CalDAV 日历怎么做异地温备？", "relevant": [0]},
    {"query": "如何减少 Immich 的内存占用？", "relevant": [3]},
    {"query": "怎样防止 AgentMail 误发邮件？", "relevant": [5]},
    {"query": "哪个本地模型能把录音转成文字？", "relevant": [7]},
    {"query": "向量召回之后用什么模型精排？", "relevant": [9]},
    {"query": "语义检索里的文本向量有多少维？", "relevant": [10]},
    {"query": "Which model can turn sampled video frames into notes?", "relevant": [12, 16]},
    {"query": "How does the coding agent get independent acceptance?", "relevant": [14]},
]


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def ranking_metrics(ranked, relevant):
    first = next((i + 1 for i, doc in enumerate(ranked) if doc in relevant), None)
    return {"top1": bool(ranked and ranked[0] in relevant),
            "recall3": any(doc in relevant for doc in ranked[:3]),
            "recall_all_relevant_top3": all(
                any(doc in ranked[:3] for doc in relevant) for _ in [0]),
            "mrr": 1.0 / first if first else 0.0,
            "first_rank": first}


def run_retrieval_model(client, spec, instructed):
    queries = [INSTRUCT.format(query=x["query"]) if instructed else x["query"]
               for x in QUERIES]
    if spec.get("query_prefix"):
        queries = [spec["query_prefix"] + q for q in queries]
    documents = DOCUMENTS
    if spec.get("document_prefix"):
        documents = [spec["document_prefix"] + d for d in documents]
    base = f"http://127.0.0.1:{spec['port']}/v1"
    t0 = time.time()
    qr = client.call("local_embed", {"base_url": base, "model": "local", "texts": queries})
    qdata = qr["data"]
    if qr["isError"] or not qdata.get("vectors"):
        return {"error": qr["text"][:1200]}
    dr = client.call("local_embed", {"base_url": base, "model": "local", "texts": documents})
    ddata = dr["data"]
    if dr["isError"] or not ddata.get("vectors"):
        return {"error": dr["text"][:1200]}
    qvecs, dvecs = qdata["vectors"], ddata["vectors"]
    rows = []
    for query, item, qv in zip(QUERIES, QUERIES, qvecs):
        scores = [cosine(qv, dv) for dv in dvecs]
        ranked = sorted(range(len(DOCUMENTS)), key=lambda i: scores[i], reverse=True)
        metrics = ranking_metrics(ranked, item["relevant"])
        metrics.update({"query": item["query"], "ranked": ranked[:5],
                        "top_scores": {str(i): scores[i] for i in ranked[:3]}})
        rows.append(metrics)
    return {"instructed": instructed, "queries": len(rows),
            "query_dims": qdata.get("dims"), "document_dims": ddata.get("dims"),
            "query_embed_wall_s": qdata.get("wall_s"),
            "document_embed_wall_s": ddata.get("wall_s"),
            "top1": sum(x["top1"] for x in rows) / len(rows),
            "recall3": sum(x["recall3"] for x in rows) / len(rows),
            "mrr": sum(x["mrr"] for x in rows) / len(rows),
            "wall_s": round(time.time() - t0, 1), "rows": rows}


def levenshtein(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(current[-1] + 1, previous[j] + 1,
                               previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def normalize_text(text: str) -> str:
    text = re.sub(r"^\s*language\s+\S+\s*<asr_text>\s*", "", text or "")
    text = text.split("|")[0].split("#")[0]
    return re.sub(r"[\s，。！？；：、,.!?;:\"'“”‘’（）()\[\]【】\-_]+", "", text).lower()


def run_asr_model(client, spec, audio_dir, fixtures):
    base = f"http://127.0.0.1:{spec['port']}/v1"
    rows = []
    for fixture in fixtures:
        path = os.path.join(audio_dir, fixture["file"])
        response = client.call("local_transcribe", {
            "base_url": base, "model": "local",
            "audio_path": fixture["file"], "language": fixture.get("language", "zh")})
        data = response["data"]
        if response["isError"] or "text" not in data:
            rows.append({"file": fixture["file"], "error": response["text"][:1200]})
            continue
        predicted = data.get("text", "")
        norm_pred, norm_ref = normalize_text(predicted), normalize_text(fixture["reference"])
        distance = levenshtein(norm_pred, norm_ref)
        cer = distance / max(1, len(norm_ref))
        rows.append({"file": fixture["file"], "reference": fixture["reference"],
                     "text": predicted, "normalized_pred": norm_pred,
                     "normalized_ref": norm_ref, "distance": distance,
                     "cer": round(cer, 4), "wall_s": data.get("wall_s")})
    valid = [x for x in rows if "cer" in x]
    return {"clips": len(rows), "valid": len(valid),
            "mean_cer": round(sum(x["cer"] for x in valid) / len(valid), 4) if valid else None,
            "total_wall_s": round(sum(x.get("wall_s") or 0 for x in valid), 1),
            "mean_wall_s": round(sum(x.get("wall_s") or 0 for x in valid) / len(valid), 1) if valid else None,
            "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", choices=["retrieval", "asr", "both"], required=True)
    ap.add_argument("--models", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--audio-dir", default=os.path.join(OUT_ROOT, "audio"))
    a = ap.parse_args()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    outdir = os.path.abspath(a.outdir or os.path.join(OUT_ROOT, stamp + "_" + a.task))
    os.makedirs(outdir, exist_ok=True)
    fixtures = []
    fixture_path = os.path.join(a.audio_dir, "fixtures.json")
    if os.path.exists(fixture_path):
        with open(fixture_path, encoding="utf-8") as fh:
            fixtures = json.load(fh)
    selected = a.models.split(",") if a.models else (
        ["embed_qwen"] if a.task == "retrieval" else ["asr_qwen17"])
    summary = {"task": a.task, "models": {}}
    for name in selected:
        spec = MODELS[name]
        model_dir = os.path.join(outdir, name)
        os.makedirs(model_dir, exist_ok=True)
        proc = None
        client = None
        started = time.time()
        try:
            proc = start_model(name, spec, model_dir)
            client = McpClient(model_dir)
            if a.task == "retrieval":
                report = {"raw": run_retrieval_model(client, spec, False),
                          "instructed": run_retrieval_model(client, spec, True)}
            else:
                if not fixtures:
                    raise RuntimeError(f"missing audio fixtures: {fixture_path}")
                for fixture in fixtures:
                    src = os.path.join(a.audio_dir, fixture["file"])
                    dst = os.path.join(model_dir, fixture["file"])
                    if os.path.abspath(src) != os.path.abspath(dst):
                        import shutil
                        shutil.copy2(src, dst)
                report = run_asr_model(client, spec, model_dir, fixtures)
            report["elapsed_s"] = round(time.time() - started, 1)
            summary["models"][name] = report
            if a.task == "retrieval":
                log(f"{name}: raw top1={report['raw'].get('top1')} "
                    f"instructed top1={report['instructed'].get('top1')}")
            else:
                log(f"{name}: mean_cer={report.get('mean_cer')} "
                    f"mean_wall={report.get('mean_wall_s')}")
        except Exception as exc:  # noqa: BLE001
            summary["models"][name] = {"error": f"{type(exc).__name__}: {exc}"}
            log(f"{name}: ERROR {exc}")
        finally:
            if client:
                client.close()
            if proc:
                stop_model(proc)
            with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as fh:
                json.dump(summary, fh, ensure_ascii=False, indent=2)
    log(f"summary -> {os.path.join(outdir, 'summary.json')}")


if __name__ == "__main__":
    main()
