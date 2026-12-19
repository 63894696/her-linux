from __future__ import annotations

import os
import sys
from typing import Any

AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if AGENT_ROOT not in sys.path:
    sys.path.insert(0, AGENT_ROOT)


def task_gate(workdir: str, task_id: str) -> dict[str, Any]:
    """Reuse tasks.py checks without changing the MCP server's global ROOT."""
    try:
        from tasks import TASKS  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        TASKS = []
    task = next((x for x in TASKS if x["id"] == task_id), None)
    if task is None:
        return {"pass": False, "gate": "task",
                "error": f"unknown task_id: {task_id}"}
    ok, why = task["check"](workdir)
    return {"pass": bool(ok), "gate": "task", "task_id": task_id, "why": why}


def deliverables_gate(workdir: str, spec: dict[str, Any]) -> dict[str, Any]:
    from agent_fleet.mechanical_gate import deliverables_gate as check  # noqa: PLC0415
    result = check(workdir, spec)
    result["gate"] = "deliverables"
    return result


def evaluate(workdir: str, task_id: str = "",
             gate_spec: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    results = []
    if task_id:
        results.append(task_gate(workdir, task_id))
    if gate_spec:
        results.append(deliverables_gate(workdir, gate_spec))
    return results
