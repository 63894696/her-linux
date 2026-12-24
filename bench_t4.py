"""T4 批次对比驱动：同一题、同一提示、同一判据，只换 tier。

用法:
    python trae/bench_t4.py --tier l2 --repeats 2 --outdir trae/runs/bench_l2
    python trae/bench_t4.py --tier coder --repeats 2 --outdir trae/runs/bench_coder

每个 run 都建独立工作目录并调用 tasks.py 的 setup 还原初始状态；
子进程跑 code_harness.cli，落盘 result.json，最后汇总一行 JSON 摘要。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, AGENT_ROOT)
from tasks import TASKS  # noqa: E402

TASK = next(t for t in TASKS if t["id"] == "T4_bugfix")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", required=True)
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--timeout-s", type=float, default=900)
    a = ap.parse_args()

    outdir = os.path.abspath(os.path.join(HERE, a.outdir)) if not os.path.isabs(a.outdir) else a.outdir
    os.makedirs(outdir, exist_ok=True)
    rows = []
    for i in range(1, a.repeats + 1):
        wd = os.path.join(outdir, f"T4_run{i}")
        shutil.rmtree(wd, ignore_errors=True)
        os.makedirs(wd)
        TASK["setup"](wd)
        result_path = os.path.join(outdir, f"T4_run{i}_result.json")
        argv = [sys.executable, "-m", "code_harness.cli",
                "--workdir", wd,
                "--prompt", TASK["prompt"],
                "--tier", a.tier,
                "--task-id", TASK["id"],
                "--test-command", "python -m pytest -q test_calc.py",
                "--timeout-s", str(a.timeout_s),
                "--output", result_path]
        t0 = time.time()
        proc = subprocess.run(argv, cwd=HERE, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=a.timeout_s + 120)
        wall = round(time.time() - t0, 1)
        try:
            res = json.load(open(result_path, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            res = {"status": "missing_result", "passed": None,
                   "why": (proc.stderr or proc.stdout or "")[-800:]}
        row = {
            "tier": a.tier, "run": i,
            "status": res.get("status"), "passed": res.get("passed"),
            "failure_code": res.get("failure_code"),
            "rounds": res.get("rounds"), "tool_calls": res.get("tool_calls"),
            "edits": res.get("successful_edits"),
            "tokens": (res.get("tokens") or {}).get("total_tokens"),
            "elapsed_s": res.get("elapsed_s"), "wall_s": wall,
            "why": (res.get("why") or "")[:300],
        }
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    summary_path = os.path.join(outdir, "summary.json")
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)
    print("SUMMARY " + summary_path, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
