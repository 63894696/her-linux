from __future__ import annotations

import fnmatch
import json
import shlex
import subprocess
from typing import Any

from .commands import find_git_bash

HOOK_TIMEOUT_S = 15.0


def _matches(spec: dict[str, Any], tool: str) -> bool:
    matcher = str(spec.get("matcher") or "").strip() or "*"
    if matcher == "*":
        return True
    return any(fnmatch.fnmatch(tool, part.strip())
               for part in matcher.split("|") if part.strip())


def _argv(command: str) -> list[str]:
    bash = find_git_bash()
    if bash:
        return [bash, "-c", command]
    return shlex.split(command)


def run_hooks(hooks: list[dict[str, Any]], phase: str, tool: str,
              args: dict[str, Any], cwd: str, output: str = "") -> dict[str, Any]:
    """Run deterministic pre/post tool hooks.

    Each hook is a dict with phase ("pre" or "post"), matcher (glob or
    "a|b"), and command. The command gets a JSON payload on stdin. A pre hook
    with a non-zero exit blocks the tool call; a post hook with a non-zero
    exit only annotates the tool output.
    """
    results: list[dict[str, Any]] = []
    blocked = False
    for spec in hooks or []:
        if not isinstance(spec, dict):
            continue
        if str(spec.get("phase") or "pre") != phase:
            continue
        if not _matches(spec, tool):
            continue
        command = str(spec.get("command") or "").strip()
        if not command:
            continue
        payload = {"phase": phase, "tool": tool, "args": args, "cwd": cwd,
                   "output": output[-2000:]}
        try:
            proc = subprocess.run(
                _argv(command), cwd=cwd,
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=HOOK_TIMEOUT_S,
            )
            rc = proc.returncode
            text = ((proc.stdout or "") + (proc.stderr or "")).strip()[-1000:]
        except subprocess.TimeoutExpired:
            rc = 124
            text = f"hook timed out after {HOOK_TIMEOUT_S:.0f}s"
        except Exception as exc:  # noqa: BLE001 - hook errors are reported, not crashes
            rc = 127
            text = f"{type(exc).__name__}: {exc}"
        name = str(spec.get("name") or command[:60])
        results.append({"name": name, "phase": phase, "rc": rc, "output": text})
        if phase == "pre" and rc != 0:
            blocked = True
            break
    return {"blocked": blocked, "results": results}
