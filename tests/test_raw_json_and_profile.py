"""Focused tests for raw JSON tool calls, streaming marker, and user profile."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def test_raw_json_write_file_extracted():
    text = '文件只有 38 行。\n\n{"path": "/tmp/x.md", "append": true, "content": "hi"}'
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 1
    payload = json.loads(calls[0]["function"]["arguments"])
    assert payload == {"name": "write_file",
                       "args": {"path": "/tmp/x.md", "content": "hi", "append": True}}


def test_raw_json_normal_prose_ignored():
    assert vo._extract_pseudo_tool_calls("这个文件的 path 和 content 需要确认") == []
    assert vo._extract_pseudo_tool_calls('说明：{"foo": 1}') == []


def test_raw_json_unknown_tool_ignored():
    text = '{"name": "not_a_tool", "args": {"x": 1}}'
    assert vo._extract_pseudo_tool_calls(text) == []


def test_raw_json_known_tool_extracted():
    text = '{"name": "web_search", "args": {"query": "hi"}}'
    # web_search is registered
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 1
    payload = json.loads(calls[0]["function"]["arguments"])
    assert payload == {"name": "web_search", "args": {"query": "hi"}}


def test_streaming_marker_raw_json():
    assert vo._has_pseudo_tool_marker('普通文本，没有 JSON') is False
    assert vo._has_pseudo_tool_marker('{"path": "/tmp/x", "content": "hi"}') is True


def test_user_profile_roundtrip(tmp_path, monkeypatch):
    profile_file = tmp_path / "profile.md"
    monkeypatch.setattr(vo, "ASSISTANT_PROFILE_FILE", str(profile_file))
    assert vo.load_assistant_profile() == ""
    vo.update_assistant_profile("喜欢简洁回答", "测试")
    content = vo.load_assistant_profile()
    assert "喜欢简洁回答" in content
    assert "测试" in content
    # duplicate should not append again
    vo.update_assistant_profile("喜欢简洁回答", "测试")
    assert vo.load_assistant_profile().count("喜欢简洁回答") == 1

def test_assistant_profile_update_tool(tmp_path, monkeypatch):
    profile_file = tmp_path / "profile.md"
    monkeypatch.setattr(vo, "ASSISTANT_PROFILE_FILE", str(profile_file))
    out = vo.t_assistant_profile_update("喜欢简洁回答", "测试")
    assert "已更新用户画像" in out
    assert "喜欢简洁回答" in vo.load_assistant_profile()
