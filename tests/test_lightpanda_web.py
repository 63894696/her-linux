"""Lightpanda 网页工具与 her 接入的聚焦测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lightpanda_web as lw
import voice_orchestrator as vo


def test_normalize_url_and_errors():
    assert lw.normalize_url("example.com") == "https://example.com"
    assert lw.normalize_url("http://127.0.0.1:8000/a?b=1") == "http://127.0.0.1:8000/a?b=1"
    with pytest.raises(lw.LightpandaError):
        lw.normalize_url("")
    with pytest.raises(lw.LightpandaError):
        lw.normalize_url("exa mple.com")
    with pytest.raises(lw.LightpandaError):
        lw.normalize_url("https://x.test/" + "a" * 2000)


def test_read_page_builds_fetch_command(monkeypatch):
    calls = {}

    def fake_run(cmd, capture_output=True, timeout=45):
        calls["cmd"] = cmd
        calls["timeout"] = timeout
        return types.SimpleNamespace(returncode=0, stdout=b"# title\n" + b"x" * 300, stderr=b"")

    monkeypatch.setattr(lw.subprocess, "run", fake_run)
    monkeypatch.setattr(lw, "lightpanda_bin", lambda: "/bin/lightpanda")
    monkeypatch.setattr(lw, "cookie_jar_path", lambda: "/nonexistent/lp-cookies.json")
    # 模拟 Linux 直连调用（Windows 上真实调用经 wsl 包装，此处测的是参数逻辑）
    monkeypatch.setattr(lw, "_lp_argv", lambda b, args: [b] + list(args))
    monkeypatch.setattr(lw, "_lp_path_arg", lambda p: p)
    out = lw.read_page("example.com", mode="markdown", max_chars=200)
    assert calls["cmd"] == [
        "/bin/lightpanda", "fetch", "--log-level", "warn",
        "--dump", "markdown", "https://example.com"]
    assert out.startswith("# title")
    assert "已截断" in out


def test_read_page_modes_and_failure(monkeypatch):
    cmds = []

    def fake_run(cmd, capture_output=True, timeout=45):
        cmds.append(cmd)
        if "fail.test" in cmd[-1]:
            return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom line\n")
        if "empty.test" in cmd[-1]:
            return types.SimpleNamespace(returncode=0, stdout=b"  ", stderr=b"")
        return types.SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(lw.subprocess, "run", fake_run)
    monkeypatch.setattr(lw, "lightpanda_bin", lambda: "lp")
    monkeypatch.setattr(lw, "cookie_jar_path", lambda: "/nonexistent/lp-cookies.json")
    assert lw.read_page("https://a.test/", mode="html") == "ok"
    assert cmds[-1][cmds[-1].index("--dump") + 1] == "html"
    assert lw.read_page("https://a.test/", mode="text") == "ok"
    assert cmds[-1][cmds[-1].index("--dump") + 1] == "semantic_tree_text"
    with pytest.raises(lw.LightpandaError, match="boom line"):
        lw.read_page("https://fail.test/")
    with pytest.raises(lw.LightpandaError, match="没有可读内容"):
        lw.read_page("https://empty.test/")
    with pytest.raises(lw.LightpandaError, match="mode"):
        lw.read_page("https://a.test/", mode="nope")


class _FakeSession:
    def __init__(self, page="https://example.com/start"):
        self.calls = []
        self.page = page
        self.closed = False

    def call(self, tool, args=None, timeout=30):
        self.calls.append((tool, dict(args or {})))
        if tool == "getUrl":
            return self.page
        if tool == "goto":
            self.page = args["url"]
            return "Navigated."
        if tool in ("markdown", "html", "tree"):
            return "结果正文"
        return "ok"

    def close(self):
        self.closed = True


def test_form_page_order_and_text():
    sess = _FakeSession()
    out = lw.form_page(
        url="example.com/login", fill={"#user": "alice"},
        select={"#lang": "zh"}, click=["button.go"], press=["Enter"],
        wait="#done", dump="markdown", max_chars=100, session=sess)
    tools = [name for name, _ in sess.calls]
    assert tools == ["goto", "fill", "selectOption", "click", "press",
                     "waitForSelector", "getUrl", "markdown"]
    assert sess.calls[0][1] == {"url": "https://example.com/login"}
    assert sess.calls[1][1] == {"selector": "#user", "value": "alice"}
    assert sess.calls[2][1] == {"selector": "#lang", "value": "zh"}
    assert sess.calls[3][1] == {"selector": "button.go"}
    assert sess.calls[4][1] == {"key": "Enter"}
    assert sess.calls[5][1] == {"selector": "#done"}
    assert out["ok"] is True
    assert "已完成" in out["text"]
    assert "当前页面：https://example.com/login" in out["text"]
    assert "结果正文" in out["text"]
    assert sess.closed is False


def test_form_page_accepts_cli_style_pairs_and_json_strings():
    sess = _FakeSession()
    lw.form_page(url="https://a.test/", fill=["#q=hello=world"],
                 click="button", select='{"#lang": "en"}', dump="none",
                 session=sess)
    assert sess.calls[1][1] == {"selector": "#q", "value": "hello=world"}
    assert sess.calls[2][1] == {"selector": "#lang", "value": "en"}
    assert sess.calls[3][1] == {"selector": "button"}
    assert all(name not in ("markdown", "html", "tree") for name, _ in sess.calls)
    with pytest.raises(lw.LightpandaError, match="格式"):
        lw._as_pairs(["#q"], "fill")


def test_form_page_without_url_needs_open_page():
    sess = _FakeSession(page="")
    with pytest.raises(lw.LightpandaError, match="需要网址"):
        lw.form_page(fill={"#q": "x"}, session=sess)
    sess2 = _FakeSession(page="https://cur.test/")
    lw.form_page(fill={"#q": "x"}, session=sess2)
    assert [n for n, _ in sess2.calls][0] == "getUrl"


def test_form_page_closes_own_session(monkeypatch):
    sess = _FakeSession()

    def fake_session():
        return sess

    monkeypatch.setattr(lw, "LightpandaSession", fake_session)
    out = lw.form_page(url="https://a.test/", dump="markdown")
    assert out["ok"] is True
    assert sess.closed is True


def test_her_lightpanda_tools_registered_and_guarded(monkeypatch):
    for name in ("lightpanda_read", "lightpanda_form", "lightpanda_import_cookies"):
        assert name in vo.TOOL_RUNNERS
        assert name in vo.CLOUD_TOOLS
        assert name in vo.SYSTEM
    assert "lightpanda_import_cookies" in vo.SYSTEM_HYBRID

    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    monkeypatch.setattr(lw, "read_page", lambda url, mode="markdown", max_chars=6000: "页面正文")
    assert vo.t_lightpanda_read("example.com") == "页面正文"

    def boom(*a, **k):
        raise lw.LightpandaError("goto failed")

    monkeypatch.setattr(lw, "read_page", boom)
    assert vo.t_lightpanda_read("example.com").startswith("FAIL Lightpanda 读页失败")

    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.discard("act")
        assert "权限不足" in vo.t_lightpanda_form("example.com", fill={"#q": "x"})
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)


def test_her_lightpanda_form_uses_persistent_session(monkeypatch):
    sess = _FakeSession(monkeypatch_default_page := "https://example.com/")

    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    monkeypatch.setattr(lw, "persistent_session", lambda: sess)
    out = vo.t_lightpanda_form("example.com", fill={"#q": "hi"},
                               click="button", dump="markdown")
    assert "已完成" in out and "结果正文" in out
    assert [n for n, _ in sess.calls] == [
        "goto", "fill", "click", "getUrl", "markdown"]
    assert sess.closed is False


def _make_firefox_profile(tmp_path, now):
    prof = tmp_path / "ffprofile"
    prof.mkdir()
    conn = sqlite3.connect(prof / "cookies.sqlite")
    conn.execute("""CREATE TABLE moz_cookies (
        id INTEGER PRIMARY KEY, originAttributes TEXT NOT NULL DEFAULT '',
        name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER,
        lastAccessed INTEGER, creationTime INTEGER, isSecure INTEGER,
        isHttpOnly INTEGER, inBrowserElement INTEGER DEFAULT 0,
        sameSite INTEGER, schemeMap INTEGER DEFAULT 0,
        isPartitionedAttributeSet INTEGER DEFAULT 0, updateTime INTEGER DEFAULT 0)""")
    rows = [
        ("", "sid", "secret-a", "example.com", "/", now + 3600, 1, 1, 1),
        ("", "pref", "secret-b", ".example.com", "/", 0, 0, 0, 256),
        ("", "old", "x", "example.com", "/", now - 10, 0, 0, 1),
        ("", "other", "x", "other.com", "/", now + 100, 0, 0, 1),
        ("^userContextId=1", "box", "x", "example.com", "/", now + 100, 0, 0, 1),
        ("", "deep", "x", "a.example.com", "/", now + 100, 0, 0, 1),
        ("", "part", "x", "example.com", "/", now + 100, 0, 0, 1),
    ]
    for row in rows:
        partitioned = 1 if row[1] == "part" else 0
        conn.execute(
            "INSERT INTO moz_cookies (originAttributes, name, value, host, path, "
            "expiry, isSecure, isHttpOnly, sameSite, isPartitionedAttributeSet) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (*row, partitioned))
    conn.commit()
    conn.close()
    return prof


def test_normalize_domain_and_firefox_discovery(tmp_path, monkeypatch):
    assert lw.normalize_domain("https://Example.COM:443/x?y=1") == "example.com"
    assert lw.normalize_domain("example.com/path") == "example.com"
    assert lw.normalize_domain(" .example.com ") == "example.com"
    for bad in ("", "exa mple.com", "http://", "a..b"):
        with pytest.raises(lw.LightpandaError):
            lw.normalize_domain(bad)

    root = tmp_path / "ffroot"
    root.mkdir()
    prof = _make_firefox_profile(tmp_path, now=1000000)
    prof.rename(root / "p1")
    (root / "profiles.ini").write_text(
        "[Profile0]\nName=default\nIsRelative=1\nPath=p1\nDefault=1\n",
        encoding="utf-8")
    monkeypatch.setattr(lw, "_FIREFOX_ROOTS", (str(root),))
    assert lw.firefox_cookie_db() == str(root / "p1" / "cookies.sqlite")
    assert lw.firefox_cookie_db(str(root / "p1")) == str(root / "p1" / "cookies.sqlite")
    with pytest.raises(lw.LightpandaError, match="cookies.sqlite"):
        lw.firefox_cookie_db(str(tmp_path / "missing"))


def test_firefox_cookies_filters_domain_contexts_and_expiry(tmp_path):
    now = 1000000
    prof = _make_firefox_profile(tmp_path, now)
    cookies = lw.firefox_cookies("example.com", profile=str(prof), now=now)
    by_name = {c["name"]: c for c in cookies}
    assert set(by_name) == {"sid", "pref"}
    assert by_name["sid"] == {
        "name": "sid", "value": "secret-a", "domain": "example.com",
        "path": "/", "secure": True, "httpOnly": True,
        "sameSite": "lax", "expires": now + 3600}
    assert by_name["pref"]["domain"] == ".example.com"
    assert by_name["pref"]["sameSite"] == "none"
    assert "expires" not in by_name["pref"]

    # host-only cookie (no leading dot) 只发给完全相同的域名
    www = lw.firefox_cookies("https://www.example.com/x", profile=str(prof), now=now)
    assert {c["name"] for c in www} == {"pref"}
    sub = lw.firefox_cookies("a.example.com", profile=str(prof), now=now)
    assert {c["name"] for c in sub} == {"pref", "deep"}
    assert {c["name"] for c in lw.firefox_cookies("b.a.example.com", profile=str(prof), now=now)} == {"pref"}


def test_import_firefox_cookies_merges_jar_and_injects_session(tmp_path, monkeypatch):
    now = 1000000
    prof = _make_firefox_profile(tmp_path, now)
    jar = tmp_path / "state" / "jar.json"
    jar.parent.mkdir()
    jar.write_text(json.dumps([{"name": "keep", "value": "v", "domain": "other.org",
                                "path": "/"}]), encoding="utf-8")
    sess = _FakeSession()
    out = lw.import_firefox_cookies("example.com", profile=str(prof),
                                    session=sess, jar=str(jar), now=now)
    assert out == {"ok": True, "domain": "example.com", "count": 2, "jar": str(jar)}
    set_calls = [args for name, args in sess.calls if name == "setCookies"]
    assert len(set_calls) == 1 and len(set_calls[0]["cookies"]) == 2
    saved = json.loads(jar.read_text(encoding="utf-8"))
    assert {c["name"] for c in saved} == {"keep", "sid", "pref"}
    if os.name != "nt":  # Windows 的 os.chmod 不提供 POSIX 位，无法收紧到 0600
        assert stat.S_IMODE(jar.stat().st_mode) == 0o600
    assert "secret-a" not in json.dumps(out)

    with pytest.raises(lw.LightpandaError, match="请先在 Firefox 登录"):
        lw.import_firefox_cookies("none.test", profile=str(prof), jar=str(jar), now=now)

    class _BoomSession:
        def call(self, *a, **k):
            raise lw.LightpandaError("setCookies failed")

    with pytest.raises(lw.LightpandaError, match="注入当前 Lightpanda 会话失败"):
        lw.import_firefox_cookies("example.com", profile=str(prof),
                                  session=_BoomSession(), jar=str(jar), now=now)


def test_cookies_cli_and_read_page_uses_jar(tmp_path, monkeypatch, capsys):
    now = int(time.time())
    prof = _make_firefox_profile(tmp_path, now)
    jar = tmp_path / "jar.json"
    monkeypatch.setenv("LIGHTPANDA_COOKIE_JAR", str(jar))
    assert lw.main(["cookies", "import-firefox", "example.com",
                    "--profile", str(prof)]) == 0
    output = capsys.readouterr().out
    assert "导入 2 条 example.com" in output
    assert "secret-a" not in output and "secret-b" not in output
    assert jar.is_file()

    cmds = []

    def fake_run(cmd, capture_output=True, timeout=45):
        cmds.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(lw.subprocess, "run", fake_run)
    monkeypatch.setattr(lw, "lightpanda_bin", lambda: "lp")
    monkeypatch.setattr(lw, "_lp_argv", lambda b, args: [b] + list(args))
    monkeypatch.setattr(lw, "_lp_path_arg", lambda p: p)
    assert lw.read_page("https://example.com/") == "ok"
    assert cmds[-1][:4] == ["lp", "fetch", "--log-level", "warn"]
    idx = cmds[-1].index("--cookie")
    assert cmds[-1][idx + 1] == str(jar)
    assert cmds[-1][-1] == "https://example.com/"


def test_session_command_loads_cookie_jar(tmp_path, monkeypatch):
    jar = tmp_path / "jar.json"
    jar.write_text("[]", encoding="utf-8")
    cmds = []

    def fake_popen(cmd, **kwargs):
        cmds.append(cmd)
        raise OSError("no binary")

    monkeypatch.setattr(lw.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(lw, "_lp_argv", lambda b, args: [b] + list(args))
    monkeypatch.setattr(lw, "_lp_path_arg", lambda p: p)
    with pytest.raises(lw.LightpandaError):
        lw.LightpandaSession(binary="lp", cookie_jar=str(jar))
    assert cmds[-1] == ["lp", "mcp", "--log-level", "warn", "--cookie", str(jar)]
    with pytest.raises(lw.LightpandaError):
        lw.LightpandaSession(binary="lp", cookie_jar=str(tmp_path / "none.json"))
    assert cmds[-1] == ["lp", "mcp", "--log-level", "warn"]


def test_her_import_cookies_tool(monkeypatch):
    monkeypatch.setattr(vo, "cua_activity", lambda *a, **k: None)
    original = set(vo._HER_PERMISSION_SCOPES)
    try:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.discard("act")
        assert "权限不足" in vo.t_lightpanda_import_cookies("example.com")
    finally:
        with vo._HER_PERMISSION_LOCK:
            vo._HER_PERMISSION_SCOPES.clear()
            vo._HER_PERMISSION_SCOPES.update(original)

    sess = _FakeSession()
    seen = {}

    def fake_import(domain, profile="", session=None):
        seen.update(domain=domain, profile=profile, session=session)
        return {"ok": True, "domain": "example.com", "count": 3, "jar": "x"}

    monkeypatch.setattr(lw, "persistent_session", lambda: sess)
    monkeypatch.setattr(lw, "import_firefox_cookies", fake_import)
    out = vo.t_lightpanda_import_cookies("https://example.com/x", profile="/p")
    assert "已从 Firefox 导入 3 条 example.com" in out
    assert seen == {"domain": "https://example.com/x", "profile": "/p", "session": sess}

    def boom(*a, **k):
        raise lw.LightpandaError("未找到 Firefox")

    monkeypatch.setattr(lw, "import_firefox_cookies", boom)
    assert vo.t_lightpanda_import_cookies("example.com").startswith(
        "FAIL 导入 Firefox Cookie 失败")
