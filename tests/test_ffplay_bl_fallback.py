"""Tests for Linux fallback in Speaker._ffplay and Speaker._bl_cmd."""
from __future__ import annotations

import os
import shutil
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import voice_orchestrator as vo


def test_ffplay_uses_installed_binary(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffplay" if name == "ffplay" else None)
    monkeypatch.setattr(os.path, "exists", lambda path: False)
    assert vo.Speaker._ffplay() == "/usr/bin/ffplay"


def test_ffplay_falls_back_to_name_when_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(os.path, "exists", lambda path: False)
    assert vo.Speaker._ffplay() == "ffplay"


def test_bl_cmd_uses_installed_bl(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/bl" if name == "bl" else None)
    monkeypatch.setattr(os, "name", "posix")
    assert vo.Speaker._bl_cmd(["x", "y"]) == ["/usr/bin/bl", "x", "y"]


def test_bl_cmd_falls_back_to_bl_on_linux(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(os, "name", "posix")
    assert vo.Speaker._bl_cmd(["x", "y"]) == ["bl", "x", "y"]