from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRAE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTS = os.path.dirname(TRAE)
sys.path.insert(0, TRAE)
sys.path.insert(0, AGENTS)

from code_harness.jobs import JobStore  # noqa: E402
from tasks import TASKS  # noqa: E402


def call(name, args):
    return {"id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def message(tool_calls):
    return {"choices": [{"message": {"role": "assistant", "content": "",
                                      "tool_calls": tool_calls}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


REPLIES = [
    message([call("read_file", {"path": "calc.py"}),
             call("read_file", {"path": "test_calc.py"})]),
    message([
        call("edit_function", {"path": "calc.py", "func": "mean",
                               "body": "if not values:\n    return 0\n"
                                       "return sum(values) / len(values)"}),
        call("edit_function", {"path": "calc.py", "func": "median",
                               "body": "if not values:\n    return 0\n"
                                       "s = sorted(values)\nn = len(s)\n"
                                       "if n % 2 == 1:\n    return s[n // 2]\n"
                                       "return (s[n // 2 - 1] + s[n // 2]) / 2"}),
    ]),
    message([call("run_tests", {})]),
    message([call("finish", {"summary": "fixed"})]),
]


class FakeState:
    lock = threading.Lock()
    index = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        with FakeState.lock:
            reply = REPLIES[min(FakeState.index, len(REPLIES) - 1)]
            FakeState.index += 1
        body = json.dumps(reply).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class JobAndMcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeState.index = 0
        self.temp = tempfile.mkdtemp(prefix="code_harness_job_")
        self.workdir = os.path.join(self.temp, "work")
        os.makedirs(self.workdir)
        task = next(t for t in TASKS if t["id"] == "T4_bugfix")
        task["setup"](self.workdir)
        self.jobdir = os.path.join(self.temp, "jobs")

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_subprocess_job_reaches_passed(self):
        store = JobStore(self.jobdir)
        record = store.submit({
            "workdir": self.workdir,
            "prompt": "fix calc.py",
            "tier": "custom",
            "base_url": self.base_url,
            "model": "fake-model",
            "task_id": "T4_bugfix",
            "max_rounds": 6,
            "timeout_s": 120,
        })
        final = store.wait(record["job_id"], wait_s=30)
        self.assertEqual(final["status"], "done", final.get("error"))
        result = final["result"]
        self.assertIs(result["passed"], True, result.get("why"))
        with open(os.path.join(self.jobdir, record["job_id"], "request.json"),
                  encoding="utf-8") as fh:
            request_data = json.load(fh)
        self.assertEqual(request_data["api_key"], "")

    def test_mcp_dispatch_and_job_summary(self):
        import local_mcp_server as MCP
        store = JobStore(os.path.join(self.jobdir, "mcp"))
        old_root, old_store = MCP.ROOT, MCP._CODE_STORE
        MCP.ROOT = self.workdir
        MCP._CODE_STORE = store
        try:
            raw = MCP.t_code_dispatch(
                prompt="fix calc.py", workdir=".", tier="custom",
                task_id="T4_bugfix", base_url=self.base_url,
                model="fake-model", wait_s=30)
            record = json.loads(raw)
            self.assertEqual(record["status"], "done", record.get("error"))
            self.assertIs(record["result"]["passed"], True)
            raw_job = MCP.t_code_job(record["job_id"])
            job = json.loads(raw_job)
            self.assertNotIn("diff", job["result"])
            self.assertNotIn("trace", job["result"])
        finally:
            MCP.ROOT = old_root
            MCP._CODE_STORE = old_store


if __name__ == "__main__":
    unittest.main(verbosity=2)
