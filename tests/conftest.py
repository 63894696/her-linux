"""Isolate tests from real user data directories.

Skill cards and code-harness skills must never be written to the real
``~/.local/share/assistant`` or ``~/.config/prisiragent`` paths when tests run.
"""
from __future__ import annotations

import atexit
import shutil
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="her-tests-"))
atexit.register(shutil.rmtree, _TMP, True)

import assistant_skills as _assistant_skills

_assistant_skills.SKILLS_DIR = _TMP / "assistant_skills"
_assistant_skills.CANDIDATES_DIR = _assistant_skills.SKILLS_DIR / "candidates"
_assistant_skills.INDEX_FILE = _assistant_skills.SKILLS_DIR / "index.json"

import code_harness.skills as _code_skills

_code_skills._store_path = lambda: _TMP / "code_harness_skills.json"
