import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code_harness.skills import (failure_hint, ingest_resource, record_run,
                                 skill_hint)


class SkillsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Path(self.tmp) / "skills.json"

    def _patch_store(self):
        return patch("code_harness.skills._store_path", return_value=self.store)

    def test_record_and_skill_hint(self):
        with self._patch_store():
            record_run("fix mean function", True, ["calc.py"], ["read_file", "edit_function"],
                       summary="fixed mean")
            hint = skill_hint("fix mean function")
            self.assertIn("fixed mean", hint)

    def test_failure_hint(self):
        with self._patch_store():
            record_run("fix median", False, [], [], failure="median empty list")
            hint = failure_hint("fix median")
            self.assertIn("median empty list", hint)

    def test_ingest_resource(self):
        with self._patch_store():
            ingest_resource("guide", "use exact replace")
            data = json.loads(self.store.read_text())
            self.assertTrue(any(x.get("kind") == "resource" for x in data))

    def test_empty_hint(self):
        with self._patch_store():
            self.assertEqual(skill_hint("zzzz"), "")
            self.assertEqual(failure_hint("zzzz"), "")


if __name__ == "__main__":
    unittest.main()
