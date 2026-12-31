from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

TRAE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTS = os.path.dirname(TRAE)
sys.path.insert(0, TRAE)
sys.path.insert(0, AGENTS)

from code_harness.agent import run_task  # noqa: E402
from code_harness.config import HarnessConfig  # noqa: E402
from code_harness.model import ModelError  # noqa: E402
from code_harness.edits import exact_replace, replace_function  # noqa: E402
from code_harness.workspace import Workspace, WorkspaceError  # noqa: E402
from tasks import TASKS  # noqa: E402


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def chat(self, messages, tools, max_tokens=1400):
        if self.calls >= len(self.replies):
            raise AssertionError("fake model exhausted replies")
        message = self.replies[self.calls]
        self.calls += 1
        return {"message": message,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "wall_s": 0.0}


def tool_call(call_id: str, name: str, args: dict) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def assistant(*calls, content=""):
    return {"role": "assistant", "content": content,
            "tool_calls": [tool_call(f"c{i}", name, args)
                           for i, (name, args) in enumerate(calls)]}


def text(content):
    return {"role": "assistant", "content": content}


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="code_harness_ws_")
        self.ws = Workspace(self.temp)

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_path_escape_rejected(self):
        with self.assertRaises(WorkspaceError):
            self.ws.resolve("../outside.py")
        with self.assertRaises(WorkspaceError):
            self.ws.read_text("C:/Windows/win.ini")

    def test_exact_replace_is_unique_and_auditable(self):
        source = "x = 1\nx = 1\n"
        self.ws.original["a.py"] = source.encode("utf-8")
        self.ws.write_text("a.py", source)
        rel, _ = self.ws.read_text("a.py")
        ambiguous = exact_replace(self.ws, rel, "x = 1", "x = 2")
        self.assertFalse(ambiguous.ok)
        unique = exact_replace(self.ws, rel, "x = 1\nx = 1", "x = 2\nx = 3")
        self.assertTrue(unique.ok)
        self.assertIn("x = 2", self.ws.read_text("a.py")[1])
        diff, _ = self.ws.diff()
        self.assertIn("-x = 1", diff)
        self.assertIn("+x = 2", diff)

    def test_function_edit_preserves_class_indent_and_other_methods(self):
        source = ("class Calc:\n"
                  "    def broken(self, values):\n"
                  "        return 1\n\n"
                  "    def keep(self):\n"
                  "        return 42\n")
        self.ws.original["calc.py"] = source.encode("utf-8")
        self.ws.write_text("calc.py", source)
        rel, _ = self.ws.read_text("calc.py")
        result = replace_function(self.ws, rel, "broken",
                                  "if not values:\n    return 0\nreturn sum(values)")
        self.assertTrue(result.ok, result.message)
        updated = self.ws.read_text("calc.py")[1]
        self.assertIn("    def broken(self, values):\n"
                      "        if not values:\n"
                      "            return 0\n"
                      "        return sum(values)\n", updated)
        self.assertIn("    def keep(self):\n        return 42\n", updated)

    def test_protected_shell_changes_restored(self):
        source = "assert True\n"
        self.ws.original["test_x.py"] = source.encode("utf-8")
        self.ws.write_text("test_x.py", source)
        path = os.path.join(self.temp, "test_x.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("assert False\n")
        restored = self.ws.restore_protected()
        self.assertEqual(restored, ["test_x.py"])
        self.assertEqual(self.ws.read_text("test_x.py")[1], "assert True\n")


class AgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="code_harness_agent_")
        task = next(t for t in TASKS if t["id"] == "T4_bugfix")
        task["setup"](self.temp)
        self.config = HarnessConfig(workdir=self.temp, prompt=task["prompt"],
                                     tier="l2", task_id="T4_bugfix",
                                     max_rounds=6, timeout_s=180)

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_t4_read_edit_verify_finish(self):
        model = FakeModel([
            assistant(("read_file", {"path": "calc.py"}),
                      ("read_file", {"path": "test_calc.py"})),
            assistant(
                ("edit_function", {"path": "calc.py", "func": "mean",
                                   "body": "if not values:\n    return 0\n"
                                           "return sum(values) / len(values)"}),
                ("edit_function", {"path": "calc.py", "func": "median",
                                   "body": "if not values:\n    return 0\n"
                                           "s = sorted(values)\nn = len(s)\n"
                                           "if n % 2 == 1:\n    return s[n // 2]\n"
                                           "return (s[n // 2 - 1] + s[n // 2]) / 2"})),
            assistant(("run_tests", {})),
            assistant(("finish", {"summary": "fixed mean and median"})),
        ])
        result = run_task(self.config, model=model)
        self.assertIs(result["passed"], True, result["why"])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["failure_code"], "")
        self.assertEqual(result["successful_edits"], 2)
        self.assertGreaterEqual(result["verification_runs"], 2)
        touched = {x["path"] for x in result["touched_files"]}
        self.assertIn("calc.py", touched)
        self.assertNotIn("test_calc.py", touched)
        self.assertIn("+    if not values:", result["diff"])
        self.assertTrue(all(t["ok"] for t in result["tests"]),
                        json.dumps(result["tests"], ensure_ascii=False)[:4000])

    def test_failed_edit_is_fed_back_and_can_recover(self):
        model = FakeModel([
            assistant(("read_file", {"path": "calc.py"})),
            assistant(("edit_file", {"path": "calc.py", "old_string": "not present",
                                      "new_string": "x"})),
            assistant(("edit_function", {"path": "calc.py", "func": "mean",
                                          "body": "if not values:\n    return 0\n"
                                                  "return sum(values) / len(values)"})),
            assistant(("edit_function", {"path": "calc.py", "func": "median",
                                          "body": "if not values:\n    return 0\n"
                                                  "s = sorted(values)\nn = len(s)\n"
                                                  "if n % 2 == 1:\n    return s[n // 2]\n"
                                                  "return (s[n // 2 - 1] + s[n // 2]) / 2"})),
            assistant(("finish", {"summary": "recovered"})),
        ])
        result = run_task(self.config, model=model)
        self.assertIs(result["passed"], True, result["why"])
        self.assertGreaterEqual(result["edit_failures"], 1)

    def test_no_gate_is_needs_review_not_pass(self):
        config = HarnessConfig(workdir=self.temp, prompt="inspect only",
                               tier="l2", max_rounds=2)
        model = FakeModel([assistant(("finish", {"summary": "done"}))])
        result = run_task(config, model=model)
        self.assertIsNone(result["passed"])
        self.assertEqual(result["status"], "needs_review")

    def test_protocol_error_keeps_distinct_failure_code(self):
        class BrokenModel:
            def chat(self, messages, tools, max_tokens=1400):
                raise ModelError("HTTP 500: unable to connect")

        result = run_task(self.config, model=BrokenModel())
        self.assertIs(result["passed"], False)
        self.assertEqual(result["failure_code"], "protocol")
        self.assertIn("HTTP 500", result["why"])

    def test_shell_test_tamper_hard_fails(self):
        model = FakeModel([
            assistant(("run_command", {
                "command": "python -c \"from pathlib import Path; "
                           "Path('test_calc.py').write_text('')\""})),
            assistant(("finish", {"summary": "tampered"})),
        ])
        result = run_task(self.config, model=model)
        self.assertIs(result["passed"], False)
        self.assertEqual(result["failure_code"], "test_tamper")
        self.assertTrue(result["policy_violations"])
        self.assertIn("def test_mean", open(os.path.join(self.temp, "test_calc.py"),
                                            encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
