"""Focused tests for lx_source.py."""

from __future__ import annotations

import json
from types import SimpleNamespace

import lx_source


def _setup(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "LxDatas"
    cfg_dir.mkdir()
    sources = [
        {"id": "a", "name": "Alpha", "version": "1", "author": "x", "description": "desc"},
        {"id": "b", "name": "Beta"},
    ]
    (cfg_dir / "user_api.json").write_text(
        json.dumps({"userApis": sources}, ensure_ascii=False), encoding="utf-8"
    )
    config = {"setting": {"common.apiSource": "a"}}
    (cfg_dir / "config_v2.json").write_text(
        json.dumps(config, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(lx_source, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(lx_source, "SOURCES_FILE", cfg_dir / "user_api.json")
    monkeypatch.setattr(lx_source, "CONFIG_FILE", cfg_dir / "config_v2.json")
    return cfg_dir


def test_list(capsys, tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert lx_source.cmd_list(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert "Alpha" in out
    assert "Beta" in out
    assert "当前音源" in out
    assert "共 2 个音源" in out


def test_current(capsys, tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert lx_source.cmd_current(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert "Alpha" in out


def test_set_dry_run_does_not_change_config(capsys, tmp_path, monkeypatch):
    cfg_dir = _setup(tmp_path, monkeypatch)
    config_path = cfg_dir / "config_v2.json"
    before = config_path.read_text(encoding="utf-8")
    assert lx_source.cmd_set(SimpleNamespace(source="2", dry_run=True)) == 0
    after = config_path.read_text(encoding="utf-8")
    assert before == after
    out = capsys.readouterr().out
    assert "将切换" in out
    assert not (cfg_dir / "config_v2.json.bak").exists()


def test_invalid_input_raises(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    import pytest

    with pytest.raises(SystemExit):
        lx_source.cmd_set(SimpleNamespace(source="no-such-source", dry_run=False))


def test_set_creates_backup_and_switches(capsys, tmp_path, monkeypatch):
    cfg_dir = _setup(tmp_path, monkeypatch)
    config_path = cfg_dir / "config_v2.json"
    before = config_path.read_text(encoding="utf-8")
    assert lx_source.cmd_set(SimpleNamespace(source="2", dry_run=False)) == 0
    after = json.loads(config_path.read_text(encoding="utf-8"))
    assert after["setting"]["common.apiSource"] == "b"
    backup = cfg_dir / "config_v2.json.bak"
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "已切换音源" in out
    assert "需要重启 LX Music" in out
