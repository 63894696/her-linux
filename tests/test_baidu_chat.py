"""百度对话后端的聚焦测试（不访问网络、不启动浏览器）。"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import baidu_chat
import voice_orchestrator as vo


@pytest.fixture(autouse=True)
def _fast_baidu(monkeypatch):
    monkeypatch.setattr(baidu_chat, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(baidu_chat, "RATE_BLOCK", 300.0)
    monkeypatch.setattr(baidu_chat, "POLL_INTERVAL", 0.005)
    monkeypatch.setattr(baidu_chat, "STABLE_SECONDS", 0.02)
    monkeypatch.setattr(baidu_chat, "INPUT_SETTLE", 0.0)
    monkeypatch.setattr(baidu_chat, "BOX_TIMEOUT", 1.0)
    baidu_chat._reset_state_for_tests()
    yield
    baidu_chat._reset_state_for_tests()
    baidu_chat.close_session()


def test_clean_answer_removes_zero_width_and_footer():
    raw = "柏林\u200c\n\n回答完成\n内容由AI生成，仅供参考《用户协议》\n"
    assert baidu_chat.clean_answer(raw) == "柏林"


def test_looks_blocked_detects_captcha():
    assert baidu_chat._looks_blocked("", "https://wappass.baidu.com/static/captcha/tuxing_v2.html")
    assert baidu_chat._looks_blocked("百度安全验证 拖动左侧滑块", "")
    assert not baidu_chat._looks_blocked("正常回答", "https://chat.baidu.com/")


def test_truncate_basic():
    assert baidu_chat._truncate("abcd", 10) == "abcd"
    out = baidu_chat._truncate("a" * 300, 200)
    assert len(out) == 201 and out.endswith("…")


def test_firefox_profile_dir_explicit(tmp_path):
    d = tmp_path / "prof"
    d.mkdir()
    assert baidu_chat.firefox_profile_dir(str(d)) == str(d)
    with pytest.raises(baidu_chat.BaiduChatError, match="不存在"):
        baidu_chat.firefox_profile_dir(str(tmp_path / "nope"))


def test_firefox_profile_dir_default(monkeypatch, tmp_path):
    prof = tmp_path / "p"
    prof.mkdir()
    monkeypatch.setattr("lightpanda_web.firefox_cookie_db", lambda x: str(prof / "cookies.sqlite"))
    monkeypatch.delenv("HER_BAIDU_FF_PROFILE", raising=False)
    assert baidu_chat.firefox_profile_dir() == str(prof)


# ---------- fake selenium driver ----------

class _FakeElement:
    def __init__(self, driver=None, on_click=None, displayed=True):
        self.driver = driver
        self.on_click = on_click
        self.displayed = displayed
        self.sent = []

    def is_displayed(self):
        return self.displayed

    def click(self):
        if self.on_click is not None:
            self.on_click()

    def clear(self):
        pass

    def send_keys(self, q):
        self.sent.append(q)
        if self.driver is not None:
            self.driver.sent.append(q)


class _FakeAnswerElement:
    def __init__(self, text, displayed=True):
        self._text = text
        self.displayed = displayed

    def is_displayed(self):
        return self.displayed

    @property
    def text(self):
        return self._text


class _FakeDriver:
    def __init__(self, answers, block_after=None):
        self.answers = list(answers)
        self.block_after = block_after
        self.answer_elements = []
        self.pages = []
        self.sent = []
        self.clicks = 0
        self.quit_called = False
        self.current_url = baidu_chat.BAIDU_CHAT_URL
        self._body = ""
        self._submitted = 0
        self.input_el = _FakeElement(driver=self, displayed=True)

    def get(self, url):
        self.pages.append(url)
        self.current_url = url

    def find_elements(self, by, css):
        if css == baidu_chat.INPUT_CSS:
            return [self.input_el]
        if css == baidu_chat.SUBMIT_CSS:
            btn = _FakeElement(driver=self, on_click=self._on_submit, displayed=True)
            return [btn]
        if css == baidu_chat.SUBMIT_IMG_CSS:
            return []
        if css == baidu_chat.ANSWER_CSS:
            return list(self.answer_elements)
        return []

    def _on_submit(self):
        self.clicks += 1
        if self.block_after is not None and self.clicks >= self.block_after:
            self.current_url = "https://wappass.baidu.com/static/captcha/tuxing_v2.html"
            self._body = "百度安全验证 拖动左侧滑块使图片为正"
            return
        idx = self._submitted
        self._submitted += 1
        txt = self.answers[idx] if idx < len(self.answers) else ""
        self.answer_elements.append(_FakeAnswerElement(txt))

    def execute_script(self, script, *args):
        if "document.body" in script and "innerText" in script:
            return self._body
        return None

    def quit(self):
        self.quit_called = True


def test_session_multi_turn():
    driver = _FakeDriver(["柏林", "柏林人口约 392 万"])
    sess = baidu_chat.FirefoxChatSession(driver=driver)
    t1 = sess.ask_question("德国的首都是哪里")
    assert t1 == "柏林"
    t2 = sess.ask_question("它有多少人口？")
    assert t2 == "柏林人口约 392 万"
    assert driver.sent == ["德国的首都是哪里", "它有多少人口？"]
    assert driver.pages == [baidu_chat.BAIDU_CHAT_URL]
    assert driver.clicks == 2
    sess.close()
    assert driver.quit_called


def test_session_reset_conversation():
    driver = _FakeDriver(["柏林"])
    sess = baidu_chat.FirefoxChatSession(driver=driver)
    sess.ask_question("q")
    pages_before = len(driver.pages)
    sess.reset_conversation()
    # reset opens a new chat page
    assert len(driver.pages) == pages_before + 1
    sess.close()


def test_ask_ok_and_truncate():
    driver = _FakeDriver(["柏林" + "x" * 300])
    sess = baidu_chat.FirefoxChatSession(driver=driver)
    res = baidu_chat.ask("德国的首都是哪里", session=sess, max_chars=200)
    assert res["ok"] is True
    assert res["kind"] == "chat"
    assert res["query"] == "德国的首都是哪里"
    assert len(res["text"]) == 201 and res["text"].endswith("…")
    sess.close()


def test_ask_empty_question():
    res = baidu_chat.ask("   ")
    assert res["ok"] is False
    assert "问题为空" in res["text"]


def test_ask_blocked_sets_cooldown():
    driver = _FakeDriver(["x"], block_after=1)
    sess = baidu_chat.FirefoxChatSession(driver=driver)
    res = baidu_chat.ask("q", session=sess)
    assert res["ok"] is False
    assert "百度对话失败" in res["text"]
    # second call hits cooldown without touching a browser
    res2 = baidu_chat.ask("q2")
    assert res2["ok"] is False
    assert ("秒后再试" in res2["text"]) or ("分钟后再试" in res2["text"])


def test_ask_timeout_raises_error(monkeypatch):
    # make answer never appear by providing no answer element
    driver = _FakeDriver([])
    # monkeypatch answer_timeout small
    sess = baidu_chat.FirefoxChatSession(driver=driver, answer_timeout=0.05)
    # ensure submit does not append answer: override _on_submit to append nothing
    orig = driver._on_submit

    def noop_submit():
        driver.clicks += 1

    driver._on_submit = noop_submit
    res = baidu_chat.ask("q", session=sess)
    assert res["ok"] is False
    assert "超时" in res["text"] or "百度对话失败" in res["text"]
    sess.close()


def test_cli_main_json(monkeypatch, capsys):
    def fake_ask(q, history=None, max_chars=baidu_chat.DEFAULT_MAX_CHARS, session=None):
        return {"ok": True, "text": "柏林", "kind": "chat", "query": q}

    monkeypatch.setattr(baidu_chat, "ask", fake_ask)
    monkeypatch.setattr(baidu_chat, "close_session", lambda: None)
    rc = baidu_chat.main(["德国的首都是哪里", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["text"] == "柏林"


def test_cli_main_interactive(monkeypatch, capsys):
    answers = iter(["德国的首都是哪里", ""])

    def fake_input(prompt):
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)
    def fake_ask(q, history=None, max_chars=baidu_chat.DEFAULT_MAX_CHARS, session=None):
        return {"ok": True, "text": "柏林", "kind": "chat", "query": q}
    monkeypatch.setattr(baidu_chat, "ask", fake_ask)
    monkeypatch.setattr(baidu_chat, "close_session", lambda: None)
    rc = baidu_chat.main([])
    assert rc == 0
    out = capsys.readouterr().out
    assert "百度>" in out


# ---------- her integration ----------

class _NoBrain:
    @property
    def supports_tools(self):
        return True

    def chat(self, *args, **kwargs):
        raise AssertionError("百度模式不应调用大脑")


def _setup_baidu_test(monkeypatch, ask=None, reset_sink=None, close_sink=None):
    monkeypatch.setattr(vo, "ensure_mcp_servers", lambda: None)
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(vo, "CHAT_BACKEND", {"name": "agent"})
    monkeypatch.setattr(vo, "BAIDU_CHAT", {"history": []})
    monkeypatch.setitem(vo.MODE, "name", "online")
    if ask is not None:
        monkeypatch.setattr(vo.baidu_chat, "ask", ask)
    if reset_sink is not None:
        monkeypatch.setattr(
            vo.baidu_chat, "reset_conversation",
            lambda: (reset_sink.append(1) or True))
    if close_sink is not None:
        monkeypatch.setattr(
            vo.baidu_chat, "close_session", lambda: close_sink.append(1))


def test_her_baidu_backend_switch_and_turn(monkeypatch):
    resets = []
    closes = []
    calls = []

    def fake_ask(question, history=None, **kwargs):
        calls.append((question, list(history or [])))
        if history:
            return {"ok": True, "text": "柏林人口约 392 万", "kind": "chat", "query": question}
        return {"ok": True, "text": "柏林", "kind": "chat", "query": question}

    _setup_baidu_test(monkeypatch, fake_ask, resets, closes)
    brain = _NoBrain()
    messages = [{"role": "system", "content": "sys"}]

    out = vo.process_turn(brain, messages, "百度模式", tts=False)
    assert "百度" in out
    assert vo.CHAT_BACKEND["name"] == "baidu"
    after_switch = len(messages)

    out = vo.process_turn(brain, messages, "德国的首都是哪里", tts=False)
    assert out == "柏林"
    assert vo.BAIDU_CHAT["history"][-1]["q"] == "德国的首都是哪里"
    assert len(messages) == after_switch

    out = vo.process_turn(brain, messages, "它有多少人口？", tts=False)
    assert out == "柏林人口约 392 万"
    assert vo.BAIDU_CHAT["history"][-1]["q"] == "它有多少人口？"
    assert calls[1][1]  # second call received history

    out = vo.process_turn(brain, messages, "新对话", tts=False)
    assert "重新开始" in out
    assert vo.BAIDU_CHAT["history"] == []
    assert resets

    out = vo.process_turn(brain, messages, "退出百度模式", tts=False)
    assert vo.CHAT_BACKEND["name"] == "agent"
    assert closes


def test_her_baidu_backend_blocks_offline(monkeypatch):
    def fail_ask(*args, **kwargs):
        raise AssertionError("离线时不应调用百度")

    _setup_baidu_test(monkeypatch, fail_ask)
    monkeypatch.setitem(vo.MODE, "name", "offline")
    brain = _NoBrain()
    messages = [{"role": "system", "content": "sys"}]
    vo.process_turn(brain, messages, "百度模式", tts=False)
    out = vo.process_turn(brain, messages, "德国的首都是哪里", tts=False)
    assert "离线模式" in out
    assert vo.BAIDU_CHAT["history"] == []


def test_her_baidu_turn_strips_screen_context(monkeypatch):
    seen = {}

    def fake_ask(question, history=None, **kwargs):
        seen["question"] = question
        return {"ok": True, "text": "柏林", "kind": "chat", "query": question}

    _setup_baidu_test(monkeypatch, fake_ask)
    brain = _NoBrain()
    messages = [{"role": "system", "content": "sys"}]
    vo.process_turn(brain, messages, "百度模式", tts=False)
    vo.process_turn(brain, messages, "[当前屏幕：桌面]\n德国的首都是哪里", tts=False)
    assert seen["question"] == "德国的首都是哪里"


def test_her_baidu_set_chat_backend_labels(monkeypatch):
    monkeypatch.setattr(vo, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(vo.baidu_chat, "reset_conversation", lambda: True)
    monkeypatch.setattr(vo.baidu_chat, "close_session", lambda: None)
    vo.CHAT_BACKEND["name"] = "agent"
    vo.BAIDU_CHAT["history"].clear()
    msg = vo.set_chat_backend("baidu")
    assert "百度模式" in msg
    assert vo.CHAT_BACKEND["name"] == "baidu"
    msg2 = vo.set_chat_backend("agent")
    assert "百度模式" in msg2 or "助手" in msg2
    assert vo.CHAT_BACKEND["name"] == "agent"
