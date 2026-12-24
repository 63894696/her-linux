"""受保护路径、accept_rate 与 SASH 压缩辅助函数的针对性测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def test_is_protected_write_path_only_test_files(monkeypatch, tmp_path):
    # test files by name are protected
    assert vo._is_protected_write_path(str(tmp_path / "test_foo.py")) is True
    assert vo._is_protected_write_path(str(tmp_path / "foo_test.py")) is True
    # a normal file inside a tests/ directory is NOT protected
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    assert vo._is_protected_write_path(str(tests_dir / "helper.py")) is False
    # a normal file is not protected
    assert vo._is_protected_write_path(str(tmp_path / "foo.py")) is False
    # env patterns extend matching
    monkeypatch.setenv("HER_PROTECTED_WRITE_PATTERNS", "*.secret")
    assert vo._is_protected_write_path(str(tmp_path / "a.secret")) is True


def test_protect_writes_toggle(monkeypatch):
    monkeypatch.delenv("HER_PROTECT_WRITES", raising=False)
    monkeypatch.setattr(vo, "_HER_PROTECT_WRITES", {"on": False})
    assert vo._her_protect_writes_enabled() is False
    monkeypatch.setattr(vo, "_HER_PROTECT_WRITES", {"on": True})
    assert vo._her_protect_writes_enabled() is True
    monkeypatch.setenv("HER_PROTECT_WRITES", "true")
    assert vo._her_protect_writes_enabled() is True


def test_accept_rate_only_passing_rounds(monkeypatch):
    monkeypatch.setattr(vo, "_HER_ACCEPT_RATE",
                        {"on": True, "edits": 0, "passed": 0, "pending": 0})
    # passed without preceding edit does not count
    vo._her_accept_rate_record(passed=True)
    assert vo._her_accept_rate() == 0.0
    assert vo._HER_ACCEPT_RATE["passed"] == 0
    # one edit then passing test counts
    vo._her_accept_rate_record(edit=True)
    vo._her_accept_rate_record(passed=True)
    assert vo._her_accept_rate() == 1.0
    # a second passing run with no new edit does not inflate
    vo._her_accept_rate_record(passed=True)
    assert vo._HER_ACCEPT_RATE["passed"] == 1
    # failing round discards pending edits
    vo._her_accept_rate_record(edit=True)
    assert vo._HER_ACCEPT_RATE["pending"] == 1
    if vo._her_accept_rate_enabled():
        vo._HER_ACCEPT_RATE["pending"] = 0
    assert vo._HER_ACCEPT_RATE["passed"] == 1


def test_accept_rate_multiple_edits_one_pass(monkeypatch):
    monkeypatch.setattr(vo, "_HER_ACCEPT_RATE",
                        {"on": True, "edits": 0, "passed": 0, "pending": 0})
    vo._her_accept_rate_record(edit=True)
    vo._her_accept_rate_record(edit=True)
    assert vo._HER_ACCEPT_RATE["edits"] == 2
    vo._her_accept_rate_record(passed=True)
    # both pending edits count as accepted after one passing test run
    assert vo._HER_ACCEPT_RATE["passed"] == 2
    assert vo._her_accept_rate() == 1.0


def test_accept_rate_disabled_default():
    # default global is off
    assert vo._her_accept_rate_enabled() is False


def test_sash_compress_readonly():
    msgs = [{"role": "user", "content": "目标：修 bug"}, {"role": "assistant", "content": "ok"}]
    original = [dict(m) for m in msgs]
    out = vo._her_sash_compress(msgs)
    assert isinstance(out, list)
    assert msgs == original  # input not mutated
    # returns new objects
    assert out is not msgs


def test_sash_compress_empty():
    assert vo._her_sash_compress([]) == []
    assert vo._her_sash_compress(None) == []
