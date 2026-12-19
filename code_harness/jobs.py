from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
TRAE_ROOT = os.path.dirname(HERE)
DEFAULT_JOB_DIR = os.path.join(TRAE_ROOT, "runs", "jobs")


class JobStore:
    def __init__(self, job_dir: str = ""):
        self.job_dir = os.path.abspath(job_dir or DEFAULT_JOB_DIR)
        os.makedirs(self.job_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._workers: dict[str, threading.Thread] = {}
        self._secrets: dict[str, str] = {}
        self._cancelled: set[str] = set()

    def _paths(self, job_id: str) -> dict[str, str]:
        if not job_id or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
                             for ch in job_id):
            raise ValueError("invalid job_id")
        directory = os.path.join(self.job_dir, job_id)
        return {
            "dir": directory,
            "request": os.path.join(directory, "request.json"),
            "record": os.path.join(directory, "job.json"),
            "result": os.path.join(directory, "result.json"),
            "stdout": os.path.join(directory, "runner.out.log"),
            "stderr": os.path.join(directory, "runner.err.log"),
        }

    def _write_json(self, path: str, data: dict[str, Any]) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        from .config import HarnessConfig  # noqa: PLC0415
        config = HarnessConfig.from_dict(request)
        if not os.path.isdir(config.workdir):
            raise ValueError(f"workdir does not exist: {config.workdir}")
        job_id = time.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:10]
        paths = self._paths(job_id)
        os.makedirs(paths["dir"], exist_ok=False)
        safe_request = config.public_dict()
        safe_request["api_key"] = ""
        safe_request["workdir"] = os.path.abspath(config.workdir)
        safe_request["job_dir"] = paths["dir"]
        self._secrets[job_id] = config.api_key
        self._write_json(paths["request"], safe_request)
        record = {
            "job_id": job_id,
            "status": "queued",
            "submitted_at": time.time(),
            "workdir": safe_request["workdir"],
            "tier": config.tier,
            "task_id": config.task_id,
            "pid": None,
        }
        self._write_json(paths["record"], record)
        thread = threading.Thread(target=self._run, args=(job_id,), daemon=True,
                                  name=f"code-job-{job_id}")
        with self._lock:
            self._workers[job_id] = thread
        thread.start()
        return self.get(job_id, include_result=False)

    def _run(self, job_id: str) -> None:
        paths = self._paths(job_id)
        record = self._read_json(paths["record"])
        record.update({"status": "running", "started_at": time.time()})
        self._write_json(paths["record"], record)
        argv = [sys.executable, "-m", "code_harness.cli",
                "--request", paths["request"], "--output", paths["result"]]
        env = dict(os.environ)
        secret = self._secrets.pop(job_id, "")
        if secret:
            env["CODE_HARNESS_API_KEY"] = secret
        try:
            with open(paths["stdout"], "w", encoding="utf-8", errors="replace") as out, \
                    open(paths["stderr"], "w", encoding="utf-8", errors="replace") as err:
                proc = subprocess.Popen(argv, cwd=TRAE_ROOT, stdout=out, stderr=err, env=env)
                record["pid"] = proc.pid
                self._write_json(paths["record"], record)
                rc = proc.wait()
            record["runner_rc"] = rc
            if job_id in self._cancelled:
                record["status"] = "cancelled"
            elif not os.path.exists(paths["result"]):
                record["status"] = "failed"
                record["error"] = f"runner exited rc={rc} without result.json"
            else:
                record["status"] = "done"
        except Exception as exc:  # noqa: BLE001 - persisted for polling caller
            record["status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
        record["finished_at"] = time.time()
        self._cancelled.discard(job_id)
        self._write_json(paths["record"], record)

    def cancel(self, job_id: str) -> dict[str, Any]:
        paths = self._paths(job_id)
        record = self._read_json(paths["record"])
        if record.get("status") in ("done", "failed", "cancelled"):
            return record
        pid = record.get("pid")
        if not pid:
            raise ValueError("job has not started yet; poll and retry cancellation")
        self._cancelled.add(job_id)
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=20)
        record["status"] = "cancelled"
        record["finished_at"] = time.time()
        self._secrets.pop(job_id, None)
        self._write_json(paths["record"], record)
        return record

    def _read_json(self, path: str) -> dict[str, Any]:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def get(self, job_id: str, include_result: bool = True,
            include_trace: bool = False) -> dict[str, Any]:
        paths = self._paths(job_id)
        if not os.path.exists(paths["record"]):
            raise ValueError(f"unknown job_id: {job_id}")
        record = self._read_json(paths["record"])
        if record.get("status") == "done" and os.path.exists(paths["result"]):
            try:
                result = self._read_json(paths["result"])
                if include_result:
                    if not include_trace:
                        result.pop("trace", None)
                    record["result"] = result
                else:
                    record["summary"] = {
                        key: result.get(key) for key in (
                            "status", "passed", "failure_code", "why", "rounds",
                            "tool_calls", "successful_edits", "edit_failures",
                            "verification_runs", "tokens", "elapsed_s", "touched_files",
                            "policy_violations",
                        )
                    }
            except (OSError, json.JSONDecodeError) as exc:
                record["status"] = "finalizing"
                record["error"] = f"result is not readable yet: {exc}"
        if record.get("status") == "failed" and os.path.exists(paths["stderr"]):
            try:
                with open(paths["stderr"], encoding="utf-8", errors="replace") as fh:
                    record["stderr_tail"] = fh.read()[-3000:]
            except OSError:
                pass
        return record

    def wait(self, job_id: str, wait_s: float = 0, include_trace: bool = False) -> dict:
        # 原实现写死 min(wait_s, 30.0)：l2 code harness 跑一道 T4 要 3–6 分钟，
        # 导致云端被迫轮询 11 次、把历史撑到 49420 token。改为可传入较长等待，
        # 封顶 900s 与 config.timeout_s 对齐（阻塞等待发生在服务端线程，不占云端 token）。
        deadline = time.time() + max(0.0, min(wait_s, 900.0))
        while True:
            record = self.get(job_id, include_result=True, include_trace=include_trace)
            if record.get("status") in ("done", "failed", "cancelled") or time.time() >= deadline:
                return record
            time.sleep(0.5)
