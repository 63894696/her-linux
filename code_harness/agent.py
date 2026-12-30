from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

from .commands import CommandRunner
from .config import HarnessConfig
from .gates import evaluate
from .model import ModelClient, ModelError, parse_arguments
from .tools import ToolRuntime, tool_schemas
from .skills import failure_hint, record_run, skill_hint
from .workspace import Workspace

SYSTEM = """You are a coding execution subagent. You work only in the given workspace and \
must complete the task with tools, not with explanations or wishes.

Operating rules:
1. Inspect the task and relevant files. Call read_file before editing an existing file. \
Line-number prefixes such as "4: " are display metadata, not file content; when extracting \
an exact line, omit that prefix and preserve only the original text.
2. Make small precise changes with edit_file or edit_function. Avoid rewriting whole source \
files with write_file or shell heredocs; that deletes functions and call sites.
3. Never modify tests, assertions, expected values, or protected paths. Never hardcode test \
expectations. Shell commands are monitored: protected test changes are restored and fail the run.
4. After substantive edits, run the relevant tests or checks. Read failures carefully, fix the \
actual cause, and rerun. Do not stop while the latest verification is red.
5. If an edit is ambiguous or fails, use the returned candidates/context and retry with more \
precise arguments. Do not repeatedly issue the same failing call.
6. Do not ask questions. Make reasonable local assumptions and mention them in finish.summary.
7. Call finish only after the final code state has been verified. The harness independently \
reruns configured tests and task gates and may reject finish.
Keep text concise; spend output tokens on correct tool arguments.
"""


MAX_AGENTS_CHARS = 12_000


def _workspace_rules(workspace: Workspace) -> str:
    path = workspace.root / "AGENTS.md"
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > MAX_AGENTS_CHARS:
        text = text[:MAX_AGENTS_CHARS] + "\n...(truncated)"
    return "Workspace rules from AGENTS.md (follow them):\n" + text


def _fingerprint(workspace: Workspace) -> str:
    values = workspace.content_hashes()
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _acceptance(runtime: ToolRuntime, config: HarnessConfig) -> dict[str, Any]:
    tests = []
    if config.test_command:
        result = runtime.runner.run(config.test_command)
        runtime.verification_runs += 1
        test = {
            "command": config.test_command,
            "ok": result["ok"],
            "rc": result.get("rc"),
            "timed_out": result.get("timed_out"),
            "round": None,
            "output_tail": result["output"][-6000:],
        }
        runtime.test_results.append(test)
        tests.append(test)
    gates = evaluate(config.workdir, config.task_id, config.gate_spec)
    if gates:
        runtime.verification_runs += 1
    configured = bool(config.test_command or config.task_id or config.gate_spec)
    passed = None if not configured else (
        all(bool(x.get("pass")) for x in gates) and all(x["ok"] for x in tests)
    )
    return {"configured": configured, "passed": passed, "tests": tests, "gates": gates}


def _why(acceptance: dict[str, Any]) -> str:
    parts = []
    for test in acceptance.get("tests", []):
        if not test["ok"]:
            tail = test.get("output_tail", "")
            lines = [x for x in tail.splitlines() if x.strip()]
            parts.append("test command failed: " + " | ".join(lines[-8:])[:1200])
    for gate in acceptance.get("gates", []):
        if not gate.get("pass"):
            parts.append(f"{gate.get('gate')}: {gate.get('why') or gate.get('issues') or gate.get('error')}")
    return "\n".join(parts)[:4000] or "acceptance criteria passed"


def _failure_code(status: str, reason: str, runtime: ToolRuntime,
                  acceptance: dict[str, Any]) -> str:
    if status == "timeout":
        return "timeout"
    if status == "protocol_error":
        return "protocol"
    if runtime.policy_violations:
        return "test_tamper"
    if runtime.successful_edits == 0 and runtime.edits > 0:
        return "wrong_target"
    if runtime.successful_edits == 0:
        return "no_write"
    if acceptance.get("configured") and acceptance.get("passed") is False:
        return "partial" if runtime.successful_edits else "verification_failed"
    if status == "budget_exhausted":
        return "budget_exhausted"
    return "failed"


def run_task(config: HarnessConfig, model: ModelClient | None = None) -> dict[str, Any]:
    started = time.time()
    deadline = started + config.timeout_s
    workspace = Workspace(config.workdir, config.protected_paths, config.protect_tests)
    runner = CommandRunner(str(workspace.root), config.command_timeout_s)
    rules = _workspace_rules(workspace)
    runtime = ToolRuntime(workspace=workspace, runner=runner,
                          test_command=config.test_command,
                          protect_tests=config.protect_tests,
                          allowed_tools=list(config.allowed_tools),
                          hooks=list(config.hooks),
                          loaded_rules={"AGENTS.md"} if rules else set())
    client = model or ModelClient(*config.endpoint(), timeout_s=600.0)
    hint = skill_hint(config.prompt)
    lesson = failure_hint(config.prompt)
    extra = "\n\n".join(x for x in (rules, hint, lesson) if x)
    system_content = SYSTEM + ("\n\n" + extra if extra else "")
    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": config.prompt},
    ]
    criteria = []
    if config.task_id:
        criteria.append(f"task_id={config.task_id}")
    if config.test_command:
        criteria.append(f"test_command={config.test_command}")
    if config.gate_spec:
        criteria.append("deliverables gate is configured")
    if criteria:
        messages.append({"role": "user",
                         "content": "Independent acceptance criteria: " + "; ".join(criteria)})
    else:
        messages.append({"role": "user",
                         "content": "No automatic test/task gate was supplied. You may edit and "
                                    "run checks, but the result will be needs_review rather "
                                    "than passed; the orchestrator must verify separately."})
    tools = tool_schemas(getattr(config, "toolset", "full"), list(config.allowed_tools))
    trace: list[dict[str, Any]] = []
    total_tokens = {"prompt_tokens": 0, "completion_tokens": 0,
                    "total_tokens": 0, "cached_tokens": 0}
    status = "failed"
    reason = ""
    rounds = 0
    finish_requested = False
    acceptance = {"configured": False, "passed": None, "tests": [], "gates": []}
    acceptance_hash = ""
    last_hash = _fingerprint(workspace)
    repeated_calls: dict[str, int] = {}
    empty_rounds = 0
    model_error = ""

    for rnd in range(1, config.max_rounds + 1):
        rounds = rnd
        remaining = deadline - time.time()
        if remaining <= 0:
            status, reason = "timeout", "wall-clock budget exhausted before next round"
            break
        if time.time() > deadline:
            status, reason = "timeout", "wall-clock budget exhausted"
            break
        if hasattr(client, "timeout_s"):
            client.timeout_s = max(1.0, min(600.0, deadline - time.time()))
        try:
            out = client.chat(messages, tools, config.max_tokens)
        except ModelError as exc:
            status = "protocol_error"
            model_error = str(exc)
            reason = model_error
            break
        for key in total_tokens:
            total_tokens[key] += int(out["usage"].get(key, 0) or 0)
        if total_tokens["total_tokens"] > config.token_budget:
            status, reason = "budget_exhausted", "token budget exhausted after model response"
            break

        message = out["message"]
        raw_calls = message.get("tool_calls") or []
        content = message.get("content") or ""
        entry = {"round": rnd, "content": content[:500], "wall_s": out.get("wall_s"),
                 "calls": [], "usage": out["usage"]}
        trace.append(entry)
        messages.append({"role": "assistant", "content": content or "",
                         "tool_calls": raw_calls})

        if not raw_calls:
            empty_rounds += 1
            if content.strip().upper().startswith("DONE"):
                finish_requested = True
                acceptance = _acceptance(runtime, config)
                acceptance_hash = _fingerprint(workspace)
                if not acceptance["configured"] or acceptance["passed"] is True:
                    status = "finished"
                    break
                messages.append({"role": "user",
                                 "content": "DONE rejected by independent acceptance:\n"
                                            + _why(acceptance)
                                            + "\nFix the code and verify again."})
                finish_requested = False
            else:
                messages.append({"role": "user",
                                 "content": "Use the available tools to inspect, edit and "
                                            "verify the task. Do not only describe actions."})
            if empty_rounds >= 3:
                status, reason = "budget_exhausted", "model produced three rounds without tool calls"
                break
            continue
        empty_rounds = 0

        round_signatures = []
        tamper_detected = False
        for call in raw_calls:
            function = call.get("function") or {}
            name = function.get("name", "")
            try:
                args = parse_arguments(call)
            except ValueError as exc:
                result = {"ok": False, "output": str(exc)}
                args = {}
            else:
                result = runtime.execute(name, args)
            entry["calls"].append({"name": name, "args": args, "ok": result.get("ok"),
                                   "output": result.get("output", "")[-1200:]})
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "content": str(result.get("output", ""))[-7000:]})
            if result.get("finish"):
                finish_requested = True
            if result.get("test_tamper"):
                tamper_detected = True
            signature = name + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)
            round_signatures.append(signature)

        prompt_tokens = total_tokens["prompt_tokens"]
        cache_rate = (round(total_tokens["cached_tokens"] / prompt_tokens, 3)
                      if prompt_tokens else 0.0)
        _meter = {"total_tokens": total_tokens["total_tokens"],
                  "token_budget": config.token_budget,
                  "cached_tokens": total_tokens["cached_tokens"],
                  "cache_hit_rate": cache_rate,
                  "elapsed_s": round(time.time() - started, 1),
                  "timeout_s": config.timeout_s}
        entry["meter"] = _meter
        messages.append({"role": "user",
                         "content": ("Meter: tokens="
                                    + str(_meter["total_tokens"])
                                    + "/" + str(_meter["token_budget"])
                                    + ", cache_hit=" + str(round(cache_rate * 100)) + "%"
                                    + ", elapsed="
                                    + str(_meter["elapsed_s"])
                                    + "s/" + str(_meter["timeout_s"]) + "s")})
        if tamper_detected:
            status, reason = "failed", "protected test file modification detected and restored"
            break
        current_hash = _fingerprint(workspace)
        if current_hash != last_hash:
            last_hash = current_hash
            repeated_calls.clear()
        else:
            for signature in round_signatures:
                repeated_calls[signature] = repeated_calls.get(signature, 0) + 1
            if any(count >= 3 for count in repeated_calls.values()):
                status, reason = "budget_exhausted", "same tool call repeated without workspace progress"
                break
        if runtime.edit_failures >= 4 and runtime.successful_edits == 0:
            status, reason = "failed", "four edit attempts failed without a successful edit"
            break
        if time.time() >= deadline:
            status, reason = "timeout", "wall-clock budget exhausted after tool execution"
            break

        if finish_requested:
            acceptance = _acceptance(runtime, config)
            acceptance_hash = _fingerprint(workspace)
            if runtime.policy_violations:
                status, reason = "failed", "protected test files were modified"
                break
            if not acceptance["configured"]:
                status, reason = "needs_review", "finish requested but no acceptance criteria configured"
                break
            if acceptance["passed"] is True:
                status, reason = "finished", "all configured acceptance checks passed"
                break
            failure = _why(acceptance)
            reason = failure
            messages.append({"role": "user",
                             "content": "finish rejected: final acceptance failed:\n" + failure
                                        + "\nContinue fixing; do not repeat the same failed edit."})
            finish_requested = False

    # A final check is mandatory when the loop ended due to budget/protocol errors:
    # artifacts may still be correct, and process rc is not the verdict.
    failure_status = status
    final_hash = _fingerprint(workspace)
    if not acceptance or acceptance_hash != final_hash or status != "finished":
        try:
            acceptance = _acceptance(runtime, config)
            acceptance_hash = final_hash
        except Exception as exc:  # noqa: BLE001 - gate errors are failures, not crashes
            acceptance = {"configured": True, "passed": False, "tests": [], "gates": [],
                          "error": f"{type(exc).__name__}: {exc}"}
    restored = workspace.restore_protected()
    if restored:
        runtime.policy_violations.extend(f"protected shell write: {p}" for p in restored)
        acceptance["passed"] = False
    touched = workspace.touched_files()
    diff, diff_truncated = workspace.diff(config.max_diff_chars)
    passed = acceptance.get("passed")
    if runtime.policy_violations:
        passed = False
    if passed is True:
        status = "passed"
        reason = _why(acceptance)
    elif passed is False:
        status = "failed"
        reason = _why(acceptance) if not model_error else (model_error + "\n" + _why(acceptance))
    elif status == "needs_review":
        status = "needs_review"
        reason = reason or "no automatic acceptance criteria configured"
    elif status == "protocol_error":
        status = "failed"
        reason = model_error or reason
    elif status == "timeout":
        reason = reason or "time budget exhausted"
    else:
        status = "failed"
        reason = reason or "round budget exhausted before acceptance passed"
    failure_code = "" if passed is True else _failure_code(
        failure_status, reason, runtime, acceptance)
    try:
        _tool_sequence = []
        for _entry in trace:
            for _call in _entry.get("calls", []):
                _tool_sequence.append(_call.get("name"))
        record_run(config.prompt, passed is True, touched, _tool_sequence,
                   next((c["args"].get("summary", "") for e in reversed(trace)
                         for c in reversed(e["calls"]) if c["name"] == "finish"), ""),
                   failure=reason if passed is not True else "")
    except Exception:  # noqa: BLE001
        pass
    result = {
        "status": status,
        "passed": passed,
        "failure_code": failure_code,
        "why": reason[:4000],
        "summary": next((c["args"].get("summary", "") for e in reversed(trace)
                         for c in reversed(e["calls"]) if c["name"] == "finish"), ""),
        "workdir": str(workspace.root),
        "touched_files": touched,
        "diff": diff,
        "diff_truncated": diff_truncated,
        "acceptance": acceptance,
        "tests": runtime.test_results,
        "rounds": rounds,
        "tool_calls": runtime.tool_calls,
        "edits": runtime.edits,
        "successful_edits": runtime.successful_edits,
        "edit_failures": runtime.edit_failures,
        "verification_runs": runtime.verification_runs,
        "policy_violations": runtime.policy_violations,
        "tokens": total_tokens,
        "cache_hit_rate": (round(total_tokens["cached_tokens"]
                                 / total_tokens["prompt_tokens"], 3)
                           if total_tokens["prompt_tokens"] else 0.0),
        "elapsed_s": round(time.time() - started, 1),
        "tier": config.resolved_tier(),
        "model": config.model or (config.endpoint()[1]
                                  if config.resolved_tier() in ("l1", "l2") else ""),
        "harness": "code",
        "harness_version": 1,
        "trace": trace,
    }
    return result
