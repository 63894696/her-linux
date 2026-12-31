"""voice_ext 单测：VoiceOS 六项增强的纯函数。"""
from __future__ import annotations

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import voice_ext as vx  # noqa: E402


# ---------------------------------------------------------------- 1. 听写
def test_detect_register():
    assert vx.detect_register("收件箱 - Gmail") == "email"
    assert vx.detect_register("微信") == "message"
    assert vx.detect_register("Untitled - Notepad") == "notes"
    assert vx.detect_register("某个未知窗口") == "plain"
    assert vx.detect_register("") == "plain"


def test_format_dictation_strips_fillers_and_repeats():
    out = vx.format_dictation("嗯，那个，我们我们明天，就是说明天开会", register="email")
    assert out["text"] == "我们明天，明天开会。"
    assert out["chars"] == len(out["text"])
    assert out["removed"]


def test_format_dictation_register_endings():
    email = vx.format_dictation("把设计稿发我一份", register="email")["text"]
    chat = vx.format_dictation("把设计稿发我一份", register="message")["text"]
    assert email.endswith("。")
    assert not chat.endswith("。")


def test_inject_text_guards():
    assert vx.inject_text("")["ok"] is False
    dry = vx.inject_text("你好", dry_run=True)
    assert dry["ok"] is True and dry["chars"] == 2


# ---------------------------------------------------------------- 2. 词表
def test_learn_terms_from_memories():
    memories = [
        {"category": "people", "summary": "普瑞亚是我同事", "detail": ""},
        {"category": "things_you_love", "summary": "在用 WakoAI 做语音", "detail": ""},
        {"category": "things_you_love", "summary": '项目代号叫「夜莺」', "detail": ""},
        {"category": "places", "summary": "常去的那家咖啡馆", "detail": ""},
    ]
    terms = vx.learn_terms(memories)
    assert "WakoAI" in terms
    assert "夜莺" in terms
    assert any(t.startswith("普瑞亚") for t in terms)


def test_apply_vocab_fixes_similar_names_only():
    terms = ["WakoAI", "Priya", "夜莺"]
    out = vx.apply_vocab("wakoi 和 priya 在讨论夜莺", terms)
    assert out["text"] == "WakoAI 和 Priya 在讨论夜莺"
    assert len(out["fixes"]) == 2
    # 普通词不被改
    assert vx.apply_vocab("ok 好的", terms)["text"] == "ok 好的"
    # 中文必须等长才改
    assert vx.apply_vocab("夜莺计划", ["夜萤"])["text"] == "夜莺计划"


def test_merge_terms_dedupes():
    merged = vx.merge_terms(["WakoAI"], ["wakoi", "Priya", "WakoAI"])
    assert merged == ["WakoAI", "Priya"]


def test_asr_hotwords_limits():
    assert vx.asr_hotwords(["a", "A", "b"], limit=2) == ["a", "b"]


# ---------------------------------------------------------------- 3/4. 编辑
def test_apply_edits_respects_allowed_fields():
    send = {"kind": "send", "to": ["a@b.com"], "subject": "s", "text": "t"}
    edited = vx.apply_edits(send, {"to": "c@d.com, e@f.com", "subject": "新", "text": "正文", "kind": "reply"})
    assert edited["kind"] == "send"
    assert edited["to"] == ["c@d.com", "e@f.com"]
    assert edited["subject"] == "新"

    reply = {"kind": "reply", "message_id": "m1", "subject": "s", "text": "旧"}
    edited_reply = vx.apply_edits(reply, {"to": "x@y.com", "text": "新正文"})
    assert edited_reply["text"] == "新正文"
    assert "to" not in edited_reply


def test_validate_outbound_blocks_bad_recipients():
    ok = vx.validate_outbound({"kind": "send", "to": ["a@b.com"], "subject": "hi", "text": "body"})
    assert ok["ok"] is True

    bad = vx.validate_outbound({"kind": "send", "to": ["not-an-email"], "subject": "hi", "text": "b"})
    assert bad["ok"] is False
    assert any("收件人" in e for e in bad["errors"])

    injected = vx.validate_outbound({"kind": "send", "to": ["a@b.com"], "subject": "hi\r\nBcc: x@y.com", "text": "b"})
    assert injected["ok"] is False

    allow = vx.validate_outbound({"kind": "send", "to": ["a@b.com"], "subject": "s", "text": "b"},
                                 allowed_recipients=["z@y.com"])
    assert allow["ok"] is False and any("白名单" in e for e in allow["errors"])

    empty = vx.validate_outbound({"kind": "reply", "text": "   "})
    assert empty["ok"] is False


def test_parse_mail_edit():
    assert vx.parse_mail_edit("改成发给 david@x.com")["to"] == "david@x.com"
    edits = vx.parse_mail_edit("主题改成周会")
    assert edits["subject"] == "周会"
    assert vx.parse_mail_edit("正文改成我晚十分钟")["text"] == "我晚十分钟"
    assert vx.parse_mail_edit("你好") == {}


def test_draft_summary_and_fields():
    reply = {"kind": "reply", "subject": "s", "text": "t"}
    assert vx.draft_editable_fields(reply) == ["text"]
    assert vx.draft_summary(reply)[1].startswith("正文：")
    assert vx.draft_editable_fields({"kind": "send"}) == ["to", "subject", "text"]


# ---------------------------------------------------------------- 5. 短路
def test_match_intent_common_commands():
    assert vx.match_intent("现在几点")["action"] == "time"
    assert vx.match_intent("撤销")["action"] == "undo"
    assert vx.match_intent("打开记忆")["action"] == "surface:memory"
    assert vx.match_intent("今天吃什么") is None
    # 长句里顺带提命令不触发
    assert vx.match_intent("我想知道为什么你刚才说现在几点的时候那么慢这个问题") is None


def test_private_command_off_wins():
    assert vx.private_command("关闭私密模式") == "off"
    assert vx.private_command("这次别记") == "on"
    assert vx.private_command("今天天气不错") is None


def test_intent_reply_format():
    when = datetime(2026, 12, 11, 9, 5)
    assert vx.intent_reply("time", now=when) == "现在是 9 点 05 分。"
    assert "2026 年 12 月 11 日" in vx.intent_reply("date", now=when)
    assert vx.intent_reply("undo") == ""


# ------------------------------------------------- 编排器粘合层（轻量集成）
def _vo():
    import voice_orchestrator as vo

    return vo


def test_private_mode_blocks_memory_writes(tmp_path, monkeypatch):
    vo = _vo()
    monkeypatch.setattr(vo, "MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr(vo, "PRIVATE", {"on": True})
    item = vo.add_memory("people", "普瑞亚是我同事")
    assert item.get("skipped") is True
    assert vo.load_memories() == []


def test_handle_extension_command_short_circuits():
    vo = _vo()
    assert "点" in vo.handle_extension_command("现在几点")
    assert vo.handle_extension_command("帮我把那个方案再想想") is None


def test_mail_edit_updates_pending_draft(monkeypatch):
    vo = _vo()
    monkeypatch.setattr(vo, "PENDING_MAIL", {
        "mail_x": {"kind": "send", "to": ["a@b.com"], "subject": "旧", "text": "正文"}})
    monkeypatch.setattr(vo, "BUS", {"pendingAction": {"id": "mail_x", "summaryLines": []}})
    reply = vo.apply_mail_edits("mail_x", {"to": "c@d.com", "subject": "新"})
    assert reply.startswith("改好了")
    assert vo.PENDING_MAIL["mail_x"]["to"] == ["c@d.com"]
    assert vo.BUS["pendingAction"]["editable"]["subject"] == "新"
    # 非法收件人：不改草稿
    bad = vo.apply_mail_edits("mail_x", {"to": "not-an-email"})
    assert bad.startswith("改不了")
    assert vo.PENDING_MAIL["mail_x"]["to"] == ["c@d.com"]
