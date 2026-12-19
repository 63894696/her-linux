"""pseudo 工具调用解析与执行的聚焦回归测试。"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


def test_extract_pseudo_tool_calls_basic():
    text = '<calls>\ncall_tool("web_search", {"query": "hello world"})\n</assistant>'
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 1
    fn = calls[0]["function"]
    assert fn["name"] == "call_tool"
    payload = json.loads(fn["arguments"])
    assert payload == {"name": "web_search", "args": {"query": "hello world"}}


def test_extract_pseudo_tool_calls_handles_nested_and_escaped():
    text = 'call_tool("web_search", {"query": "a\\"b", "nested": {"x": [1, 2]}})'
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 1
    payload = json.loads(calls[0]["function"]["arguments"])
    assert payload["args"]["query"] == 'a"b'
    assert payload["args"]["nested"] == {"x": [1, 2]}


def test_extract_pseudo_tool_calls_multiple():
    text = (
        'call_tool("web_search", {"query": "q1"})\n'
        'call_tool("read_file", {"path": "/tmp/x"})'
    )
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 2
    names = [json.loads(c["function"]["arguments"])["name"] for c in calls]
    assert names == ["web_search", "read_file"]


def test_extract_pseudo_tool_calls_ignores_plain_text():
    assert vo._extract_pseudo_tool_calls("这里只是普通说明，没有调用。") == []
    assert vo._extract_pseudo_tool_calls("call_tool 但没有括号") == []


def test_extract_dsml_tool_calls():
    text = (
        '<｜DSML｜ calls>\n'
        '<｜DSML｜ invoke name="call_tool">\n'
        '<｜DSML｜ parameter name="args" string="false">'
        '{"command": "docker stats --no-stream"}</｜DSML｜ parameter>\n'
        '<｜DSML｜ parameter name="name" string="true">vps_exec</｜DSML｜ parameter>\n'
        '</｜DSML｜ invoke>\n'
        '</｜DSML｜ calls>'
    )
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 1
    fn = calls[0]["function"]
    assert fn["name"] == "call_tool"
    payload = json.loads(fn["arguments"])
    assert payload == {"name": "vps_exec", "args": {"command": "docker stats --no-stream"}}


def test_extract_dsml_direct_invoke_and_multiple():
    text = (
        '<｜DSML｜ calls>\n'
        '<｜DSML｜ invoke name="web_search">'
        '<｜DSML｜ parameter name="query" string="true">hello</｜DSML｜ parameter>'
        '</｜DSML｜ invoke>\n'
        '<｜DSML｜ invoke name="vps_exec">'
        '<｜DSML｜ parameter name="command" string="true">uptime</｜DSML｜ parameter>'
        '</｜DSML｜ invoke>\n'
        '</｜DSML｜ calls>'
    )
    calls = vo._extract_pseudo_tool_calls(text)
    assert len(calls) == 2
    payloads = [json.loads(c["function"]["arguments"]) for c in calls]
    assert payloads == [
        {"name": "web_search", "args": {"query": "hello"}},
        {"name": "vps_exec", "args": {"command": "uptime"}},
    ]


def test_strip_dsml_markup():
    text = '<｜DSML｜ calls>\n<｜DSML｜ invoke name="x">\n</｜DSML｜ invoke>\n</｜DSML｜ calls>'
    assert vo._strip_dsml_markup(text) == ""
    assert vo._strip_dsml_markup("正常回答") == "正常回答"


def test_process_turn_executes_dsml_call(monkeypatch):
    monkeypatch.setitem(vo.TOOL_RUNNERS, "vps_exec", lambda command: "VPS OK")
    vo.MODE["name"] = "online"

    class FakeBrain:
        supports_tools = True

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, max_tokens=100):
            self.calls += 1
            if self.calls == 1:
                return {
                    "role": "assistant",
                    "content": (
                        '<｜DSML｜ calls>\n'
                        '<｜DSML｜ invoke name="call_tool">\n'
                        '<｜DSML｜ parameter name="args" string="false">'
                        '{"command": "uptime"}</｜DSML｜ parameter>\n'
                        '<｜DSML｜ parameter name="name" string="true">vps_exec</｜DSML｜ parameter>\n'
                        '</｜DSML｜ invoke>\n'
                        '</｜DSML｜ calls>'
                    ),
                }
            return {"role": "assistant", "content": "done"}

        stream_chat = None

    msgs = [{"role": "system", "content": "sys"}]
    reply = vo.process_turn(FakeBrain(), msgs, "看下", speaker=None, tts=False)
    assert reply == "done"
    assert any(m.get("role") == "tool" for m in msgs)
    assert not any("DSML" in str(m.get("content", ""))
                  for m in msgs if m.get("role") != "system")


def test_process_turn_executes_pseudo_call(monkeypatch):
    monkeypatch.setitem(vo.TOOL_RUNNERS, "web_search", lambda query, count=5: "SEARCH OK")
    vo.MODE["name"] = "online"

    class FakeBrain:
        supports_tools = True

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, max_tokens=100):
            self.calls += 1
            if self.calls == 1:
                return {
                    "role": "assistant",
                    "content": '<calls>\ncall_tool("web_search", {"query": "q"})\n</assistant>',
                }
            return {"role": "assistant", "content": "done"}

        stream_chat = None

    msgs = [{"role": "system", "content": "sys"}]
    reply = vo.process_turn(FakeBrain(), msgs, "搜一下", speaker=None, tts=False)
    assert reply == "done"
    assert any(m.get("role") == "tool" for m in msgs)
    assert not any("call_tool(" in str(m.get("content", ""))
                  for m in msgs if m.get("role") != "system")
