from __future__ import annotations

import argparse
import json
import os
import sys

from .agent import run_task
from .config import HarnessConfig


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generic coding harness v1")
    parser.add_argument("--request", help="JSON file containing harness request")
    parser.add_argument("--workdir", help="existing task workspace")
    parser.add_argument("--prompt", help="self-contained coding task")
    parser.add_argument("--prompt-file", help="read task prompt from UTF-8 file")
    parser.add_argument("--tier", default="l2", help="l1/l2 (default l2) or custom with --base-url")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--task-id", default="", help="existing tasks.py check id")
    parser.add_argument("--test-command", default="", help="e.g. python -m pytest -q")
    parser.add_argument("--gate-spec", default="", help="deliverables gate JSON or @file")
    parser.add_argument("--max-rounds", type=int, default=12)
    parser.add_argument("--timeout-s", type=float, default=900)
    parser.add_argument("--token-budget", type=int, default=60_000)
    parser.add_argument("--no-protect-tests", action="store_true",
                        help="disable test protection for intentionally test-authoring tasks")
    parser.add_argument("--output", default="", help="write full JSON result here")
    parser.add_argument("--print-result", action="store_true",
                        help="print full JSON (default prints a compact summary)")
    args = parser.parse_args(argv)

    if args.request:
        with open(args.request, encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        prompt = args.prompt or ""
        if args.prompt_file:
            with open(args.prompt_file, encoding="utf-8") as fh:
                prompt = fh.read()
        gate_spec = None
        if args.gate_spec:
            raw = args.gate_spec
            if raw.startswith("@"):
                with open(raw[1:], encoding="utf-8") as fh:
                    gate_spec = json.load(fh)
            else:
                gate_spec = json.loads(raw)
        data = {
            "workdir": args.workdir,
            "prompt": prompt,
            "tier": args.tier,
            "base_url": args.base_url,
            "model": args.model,
            "api_key": args.api_key,
            "task_id": args.task_id,
            "test_command": args.test_command,
            "gate_spec": gate_spec,
            "max_rounds": args.max_rounds,
            "timeout_s": args.timeout_s,
            "token_budget": args.token_budget,
            "protect_tests": not args.no_protect_tests,
        }
    try:
        config = HarnessConfig.from_dict(data)
        result = run_task(config)
    except Exception as exc:  # noqa: BLE001 - CLI must persist actionable failure
        result = {
            "status": "failed", "passed": False, "failure_code": "environment",
            "why": f"{type(exc).__name__}: {exc}", "diff": "", "touched_files": [],
            "trace": [], "rounds": 0, "tool_calls": 0, "tokens": {},
        }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        output = os.path.abspath(args.output)
        os.makedirs(os.path.dirname(output), exist_ok=True)
        tmp = output + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text + "\n")
        os.replace(tmp, output)
    if args.print_result:
        print(text)
    else:
        print(json.dumps({k: result.get(k) for k in (
            "status", "passed", "failure_code", "why", "rounds", "tool_calls",
            "successful_edits", "edit_failures", "verification_runs", "tokens",
            "elapsed_s", "touched_files", "policy_violations")}, ensure_ascii=False, indent=2))
    return 0 if result.get("passed") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
