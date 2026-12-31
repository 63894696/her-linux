from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

TRAE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTS = os.path.dirname(TRAE)
sys.path.insert(0, AGENTS)
sys.path.insert(0, TRAE)

import local_mcp_server as mcp  # noqa: E402
from code_harness.commands import bash_path  # noqa: E402
from code_harness.jobs import JobStore  # noqa: E402


class CloudCodeMcpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="cloud_code_mcp_")
        self.workdir = os.path.join(self.temp, "job")
        os.makedirs(self.workdir)
        self.old_root = mcp.ROOT
        self.old_profile = mcp.PROFILE
        self.old_store = mcp._CODE_STORE
        mcp.ROOT = self.temp
        mcp.PROFILE = "cloud-code"
        self.store = JobStore(os.path.join(self.temp, "jobs"))
        mcp._CODE_STORE = self.store

    def tearDown(self):
        mcp.ROOT = self.old_root
        mcp.PROFILE = self.old_profile
        mcp._CODE_STORE = self.old_store
        import shutil
        shutil.rmtree(self.temp, ignore_errors=True)

    def _job(self, request):
        job_id = "verify_test"
        paths = self.store._paths(job_id)
        os.makedirs(paths["dir"], exist_ok=True)
        with open(paths["request"], "w", encoding="utf-8") as fh:
            json.dump(request, fh)
        with open(paths["record"], "w", encoding="utf-8") as fh:
            json.dump({"job_id": job_id, "status": "done"}, fh)
        return job_id

    def _write(self, name, text):
        with open(os.path.join(self.workdir, name), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def test_cloud_code_profile_filters_list_and_blocks_hidden_call(self):
        response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {x["name"] for x in response["result"]["tools"]}
        self.assertEqual(names, set(mcp.CLOUD_CODE_TOOLS))
        blocked = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "write_file", "arguments": {}}})
        self.assertTrue(blocked["result"]["isError"])

    def test_verify_runs_fixed_test_command_and_passes(self):
        self._write("calc.py", "def add(a, b):\n    return a + b\n")
        self._write("test_calc.py", "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
        command = f"{bash_path(sys.executable)} -m pytest -q"
        job_id = self._job({"workdir": self.workdir, "test_command": command,
                            "protect_tests": True})
        result = json.loads(mcp.t_code_verify(job_id))
        self.assertIs(result["passed"], True, result)
        self.assertEqual(result["workdir"], self.workdir)

    def test_verify_fails_on_red_tests(self):
        self._write("calc.py", "def add(a, b):\n    return a - b\n")
        self._write("test_calc.py", "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
        command = f"{bash_path(sys.executable)} -m pytest -q"
        job_id = self._job({"workdir": self.workdir, "test_command": command,
                            "protect_tests": True})
        result = json.loads(mcp.t_code_verify(job_id))
        self.assertIs(result["passed"], False)
        self.assertFalse(result["tests"][0]["ok"])

    def test_verify_rejects_workdir_outside_root(self):
        outside = tempfile.mkdtemp(prefix="cloud_code_outside_")
        try:
            job_id = self._job({"workdir": outside, "test_command": "pytest -q"})
            result = json.loads(mcp.t_code_verify(job_id))
            self.assertIs(result["passed"], False)
            self.assertIn("越界", result["error"])
        finally:
            import shutil
            shutil.rmtree(outside, ignore_errors=True)

    def test_dispatch_rejects_non_loopback_custom_endpoint(self):
        before = set(os.listdir(os.path.join(self.temp, "jobs")))
        result = mcp.t_code_dispatch(
            prompt="test", workdir=self.workdir, tier="custom",
            base_url="https://api.example.com/v1", model="external-model")
        self.assertTrue(result.startswith("[error]"), result)
        self.assertEqual(set(os.listdir(os.path.join(self.temp, "jobs"))), before)

    def test_cloud_job_and_cancel_reject_outside_root(self):
        outside = tempfile.mkdtemp(prefix="cloud_code_job_outside_")
        try:
            job_id = self._job({"workdir": outside, "test_command": "pytest -q"})
            with self.assertRaises(ValueError):
                mcp.t_code_job(job_id)
            with self.assertRaises(ValueError):
                mcp.t_code_cancel(job_id)
        finally:
            import shutil
            shutil.rmtree(outside, ignore_errors=True)

    def test_verify_ignores_arbitrary_command_argument(self):
        marker = os.path.join(self.temp, "must_not_exist.txt")
        job_id = self._job({"workdir": self.workdir, "gate_spec": {}})
        response = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                               "params": {"name": "code_verify",
                                           "arguments": {"job_id": job_id,
                                                         "command": f"touch {marker}"}}})
        self.assertFalse(os.path.exists(marker))
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertIsNone(payload["passed"])


if __name__ == "__main__":
    unittest.main()
