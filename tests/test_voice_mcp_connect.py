"""mcp_connect：接新 MCP、登记工具、持久化、重连不重复。"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import voice_orchestrator as vo  # noqa: E402


TOOLS_PAYLOAD = {"result": {"tools": [
    {"name": "search_web", "description": "联网搜索",
     "inputSchema": {"type": "object",
                     "properties": {"q": {"type": "string"}},
                     "required": ["q"]}},
    {"name": "read_doc", "description": "读文档",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
]}}


@pytest.fixture
def clean(monkeypatch, tmp_path):
    """隔离全局注册表和文件。"""
    monkeypatch.setattr(vo, "TOOLS", list(vo.TOOLS))
    monkeypatch.setattr(vo, "TOOL_RUNNERS", dict(vo.TOOL_RUNNERS))
    monkeypatch.setattr(vo, "_MCP_SERVERS", {})
    monkeypatch.setattr(vo, "_MCP_LOADED", True)
    monkeypatch.setattr(vo, "MCP_SERVERS_FILE", str(tmp_path / "mcp_servers.json"))
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    return tmp_path


def test_connect_http_registers_tools(clean, monkeypatch):
    seen = []

    def fake(server, method, params=None, timeout=120):
        seen.append((server, method, params))
        return TOOLS_PAYLOAD if method == "tools/list" else {
            "result": {"content": [{"type": "text", "text": "ok 42"}]}}

    monkeypatch.setattr(vo, "_mcp_exchange", fake)
    out = vo._mcp_connect_now("https://example.com/mcp")
    assert "已接上" in out and "search_web" in out
    assert seen[0][0]["kind"] == "http"
    assert seen[0][0]["id"] == "example_com"
    # 工具注册进执行表（通过 call_tool 统一暴露，不直接加入 TOOLS spec）
    assert "search_web" in vo.TOOL_RUNNERS and "read_doc" in vo.TOOL_RUNNERS
    assert vo.TOOL_RUNNERS["search_web"](q="hi") == "ok 42"
    assert vo._MCP_SERVERS["example_com"]["registered"] == ["search_web", "read_doc"]


def test_connect_stdio_parses_command(clean, monkeypatch):
    seen = []
    monkeypatch.setattr(vo, "_mcp_exchange",
                        lambda s, m, p=None, t=120: seen.append(s) or TOOLS_PAYLOAD)
    out = vo._mcp_connect_now("python C:/x/my_server.py --port 1")
    assert "已接上" in out
    assert seen[0]["kind"] == "stdio"
    assert seen[0]["argv"] == ["python", "C:/x/my_server.py", "--port", "1"]
    assert seen[0]["id"] == "python"


def test_name_collision_gets_prefix(clean, monkeypatch):
    monkeypatch.setattr(vo, "_mcp_exchange", lambda *a, **k: TOOLS_PAYLOAD)
    vo._mcp_connect_now("https://a.example.com/mcp", name="alpha")
    vo._mcp_connect_now("https://b.example.com/mcp", name="beta")
    names = set(vo.TOOL_RUNNERS)
    assert {"search_web", "mcp_beta_search_web"} <= names
    # 两个服务各自有执行器
    assert vo.TOOL_RUNNERS["search_web"] is not vo.TOOL_RUNNERS["mcp_beta_search_web"]


def test_reconnect_same_server_no_duplicates(clean, monkeypatch):
    monkeypatch.setattr(vo, "_mcp_exchange", lambda *a, **k: TOOLS_PAYLOAD)
    vo._mcp_connect_now("https://example.com/mcp")
    first = len(vo.TOOL_RUNNERS)
    vo._mcp_connect_now("https://example.com/mcp")
    assert len(vo.TOOL_RUNNERS) == first
    assert list(vo.TOOL_RUNNERS).count("search_web") == 1


def test_connect_failure_reports_error(clean, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("连接被拒绝")

    monkeypatch.setattr(vo, "_mcp_exchange", boom)
    out = vo._mcp_connect_now("https://nope.example.com/mcp")
    assert out.startswith("MCP 连不上")
    assert "search_web" not in {t["function"]["name"] for t in vo.TOOLS}


def test_connect_empty_target(clean):
    assert "请给一个 MCP 地址" in vo.t_mcp_connect("   ")


def test_save_and_load_roundtrip(clean, monkeypatch):
    monkeypatch.setattr(vo, "_mcp_exchange", lambda *a, **k: TOOLS_PAYLOAD)
    vo._mcp_connect_now("https://example.com/mcp")
    saved = json.loads((clean / "mcp_servers.json").read_text(encoding="utf-8"))
    assert saved[0]["id"] == "example_com" and len(saved[0]["tools"]) == 2

    # 模拟重启：清空内存后只读文件
    vo._MCP_SERVERS.clear()
    vo.TOOL_RUNNERS.pop("search_web", None)
    vo.TOOL_RUNNERS.pop("read_doc", None)
    vo.load_mcp_servers()
    names = set(vo.TOOL_RUNNERS)
    assert {"search_web", "read_doc"} <= names
    assert vo._MCP_SERVERS["example_com"]["registered"] == ["search_web", "read_doc"]


def test_ensure_only_loads_once(clean, monkeypatch):
    monkeypatch.setattr(vo, "_MCP_LOADED", False)
    calls = []
    monkeypatch.setattr(vo, "load_mcp_servers", lambda: calls.append(1))
    vo.ensure_mcp_servers()
    vo.ensure_mcp_servers()
    assert len(calls) == 1


# ---------------------------------------------------------- 确认流程
def test_connect_asks_first_does_not_connect(clean, monkeypatch):
    called = []

    def fake(*a, **k):
        called.append(1)
        return TOOLS_PAYLOAD

    monkeypatch.setattr(vo, "_mcp_exchange", fake)
    out = vo.t_mcp_connect("https://example.com/mcp")
    assert "确认" in out
    assert called == []
    assert vo._PENDING_MCP == {"target": "https://example.com/mcp", "name": ""}


def test_confirm_connects_pending(clean, monkeypatch):
    monkeypatch.setattr(vo, "_mcp_exchange", lambda *a, **k: TOOLS_PAYLOAD)
    vo.t_mcp_connect("https://example.com/mcp")
    out = vo.t_mcp_confirm("confirm")
    assert "已接上" in out
    assert vo._PENDING_MCP is None
    assert "search_web" in vo.TOOL_RUNNERS


def test_confirm_without_pending(clean):
    vo._PENDING_MCP = None
    assert "没有待接" in vo.t_mcp_confirm()


def test_cancel_clears_pending(clean):
    vo._PENDING_MCP = {"target": "x", "name": ""}
    out = vo.t_mcp_confirm("cancel")
    assert "已取消" in out
    assert vo._PENDING_MCP is None


# ---------------------------------------------------------- mcp_servers
def test_servers_list_and_delete(clean, monkeypatch):
    monkeypatch.setattr(vo, "_mcp_exchange", lambda *a, **k: TOOLS_PAYLOAD)
    vo._mcp_connect_now("https://example.com/mcp")
    listing = vo.t_mcp_servers("list")
    assert "example_com" in listing and "2 个工具" in listing
    out = vo.t_mcp_servers("delete", name="example_com")
    assert "已断开" in out
    assert "example_com" not in vo._MCP_SERVERS
    assert "search_web" not in vo.TOOL_RUNNERS
    assert "还没有接上" in vo.t_mcp_servers()


def test_servers_delete_unknown(clean):
    assert "没找到" in vo.t_mcp_servers("delete", name="nope")
