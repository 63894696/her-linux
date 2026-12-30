import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code_harness.agent import run_task
from code_harness.config import HarnessConfig, route_tier
from code_harness.jobs import JobStore
from code_harness.model import ModelClient
from code_harness.tools import ToolRuntime, tool_schemas
from code_harness.workspace import Workspace


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, messages, tools, max_tokens=1400):
        self.calls.append({"messages": messages, "tools": tools})
        return self.responses.pop(0)


def _response(message, cached=0, prompt=100, completion=20):
    total = prompt + completion
    return {
        "message": message,
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": total, "cached_tokens": cached},
        "wall_s": 0.1,
    }


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n",
                                           encoding="utf-8")
        (self.root / "notes.txt").write_text("alpha\nbeta\nalpha two\n",
                                             encoding="utf-8")

    def _config(self, **kwargs):
        data = {"workdir": self.tmp, "prompt": "do task", "timeout_s": 30}
        data.update(kwargs)
        return HarnessConfig.from_dict(data)

    def test_route_tier_and_auto_endpoint(self):
        self.assertEqual(route_tier("fix typo"), "l1")
        self.assertEqual(route_tier("refactor the module"), "l2")
        self.assertEqual(route_tier("x" * 601), "l2")
        config = self._config(tier="auto", prompt="fix typo")
        self.assertEqual(config.resolved_tier(), "l1")
        self.assertEqual(config.endpoint()[1], "dr-tulu2-4b")
        complex_config = self._config(tier="auto", prompt="refactor the module")
        self.assertEqual(complex_config.endpoint()[1], "minicpm5")

    def test_search_text_groups_hits(self):
        ws = Workspace(self.tmp)
        out = ws.search_text("alpha")
        self.assertIn("[search] hits=2 files=1", out)
        self.assertIn("notes.txt (2 hits)", out)
        self.assertIn("  1: alpha", out)
        self.assertIn("  3: alpha two", out)
        self.assertNotIn("beta", out)
        ws2 = Workspace(self.tmp)
        out_limited = ws2.search_text("alpha", max_results=1)
        self.assertIn("truncated at 1", out_limited)

    def test_tool_whitelist_filters_schema_and_blocks_calls(self):
        schemas = tool_schemas("full", ["read_file", "finish"])
        names = [s["function"]["name"] for s in schemas]
        self.assertEqual(names, ["read_file", "finish"])
        ws = Workspace(self.tmp)
        runtime = ToolRuntime(workspace=ws, runner=None, allowed_tools=["read_file"])
        blocked = runtime.execute("write_file", {"path": "x.py", "content": "x"})
        self.assertFalse(blocked["ok"])
        self.assertIn("tool not allowed", blocked["output"])
        allowed = runtime.execute("read_file", {"path": "calc.py"})
        self.assertTrue(allowed["ok"])

    def test_lazy_agents_md_loaded_per_directory(self):
        sub = self.root / "pkg"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("pkg rules only", encoding="utf-8")
        (sub / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        ws = Workspace(self.tmp)
        runtime = ToolRuntime(workspace=ws, runner=None, loaded_rules={"AGENTS.md"})
        first = runtime.execute("read_file", {"path": "pkg/mod.py"})
        self.assertIn("pkg/AGENTS.md", first["output"])
        self.assertIn("pkg rules only", first["output"])
        second = runtime.execute("read_file", {"path": "pkg/mod.py"})
        self.assertNotIn("pkg rules only", second["output"])

    def test_pre_hook_blocks_and_post_hook_annotates(self):
        ws = Workspace(self.tmp)
        hooks = [
            {"phase": "pre", "matcher": "write_file", "name": "deny-write",
             "command": "cat >/dev/null; echo blocked; exit 1"},
            {"phase": "post", "matcher": "read_file", "name": "note",
             "command": "cat >/dev/null; echo hook-note"},
        ]
        runtime = ToolRuntime(workspace=ws, runner=None, hooks=hooks)
        blocked = runtime.execute("write_file", {"path": "new.py", "content": "x"})
        self.assertFalse(blocked["ok"])
        self.assertIn("[hook blocked] deny-write", blocked["output"])
        self.assertFalse((self.root / "new.py").exists())
        read = runtime.execute("read_file", {"path": "calc.py"})
        self.assertTrue(read["ok"])
        self.assertIn("[hook note rc=0] hook-note", read["output"])

    def test_run_task_reports_cache_hit_rate_and_whitelist(self):
        (self.root / "out.txt").write_text("old", encoding="utf-8")
        client = FakeClient([
            _response({"role": "assistant", "content": "",
                       "tool_calls": [{"id": "1", "function": {
                           "name": "read_file",
                           "arguments": json.dumps({"path": "out.txt"})}}]}, cached=80),
            _response({"role": "assistant", "content": "",
                       "tool_calls": [{"id": "2", "function": {
                           "name": "finish",
                           "arguments": json.dumps({"summary": "done"})}}]}),
        ])
        config = self._config(allowed_tools=["read_file", "finish"],
                              test_command="true")
        result = run_task(config, model=client)
        self.assertEqual(result["status"], "passed")
        self.assertGreater(result["cache_hit_rate"], 0)
        self.assertEqual(result["tokens"]["cached_tokens"], 80)
        self.assertEqual(result["tier"], "l2")
        tool_names = [t["function"]["name"] for t in client.calls[0]["tools"]]
        self.assertEqual(tool_names, ["read_file", "finish"])

    def test_model_client_parses_cached_tokens(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                              "total_tokens": 12,
                              "prompt_tokens_details": {"cached_tokens": 7}},
                }).encode("utf-8")

        client = ModelClient("http://x", "m")
        with patch("urllib.request.urlopen", return_value=FakeResponse()):
            out = client.chat([], [])
        self.assertEqual(out["usage"]["cached_tokens"], 7)

    def test_jobstore_detects_workdir_and_file_conflicts(self):
        job_dir = os.path.join(self.tmp, "jobs")
        store = JobStore(job_dir)
        # Running job on the same workdir is reported as a conflict at submit.
        store._active_workdirs["a_job"] = self.tmp
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        record = {"job_id": "old_job", "status": "done", "workdir": self.tmp,
                  "touched_files": ["calc.py"]}
        os.makedirs(os.path.join(job_dir, "old_job"))
        with open(os.path.join(job_dir, "old_job", "job.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(record, fh)
        conflicts = store._conflicts_for(self.tmp, "new_job", ["calc.py", "x.py"])
        self.assertEqual(conflicts, [{"job_id": "old_job", "files": ["calc.py"]}])
        self.assertEqual(store._conflicts_for(other, "x", ["calc.py"]), [])
        # Active conflict check uses the same workdir filter.
        self.assertEqual(
            [jid for jid, wd in store._active_workdirs.items() if wd == self.tmp],
            ["a_job"])


if __name__ == "__main__":
    unittest.main()
