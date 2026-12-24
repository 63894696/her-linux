"""VoiceOS 风格的六项增强（纯函数，无第三方依赖，可在 Windows 外测试）。

映射关系（VoiceOS 能力 -> 本文件）：

1. 全局听写注入      inject_text() / detect_register()
2. 记忆驱动词表      learn_terms() / apply_vocab() / asr_hotwords()
3. 按场景改措辞      format_dictation()
4. 确认卡可改        apply_edits() / validate_outbound() / parse_mail_edit()
5. 常见命令短路      match_intent() / intent_reply()
6. 不留痕模式        private_command() / PRIVATE_PHRASES

本模块只做“文本 -> 文本 / 意图 / 校验”。所有 IO（麦克风、剪贴板、文件）都在
调用方（voice_orchestrator.py）里，便于单测。
"""
from __future__ import annotations

import difflib
import os
import re
import time
from datetime import datetime

# --------------------------------------------------------------------- 1. 听写
# 目标窗口标题 -> 落笔场景。顺序重要：先匹配具体应用，再落到默认。
REGISTER_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("email", ("outlook", "thunderbird", "foxmail", "邮件", "mail", "gmail", "邮箱")),
    ("message", ("wechat", "微信", "slack", "teams", "钉钉", "dingtalk", "telegram",
                 "whatsapp", "飞书", "lark", "qq", "imessage", "messages")),
    ("notes", ("notion", "obsidian", "typora", "word", "wps", "记事本", "notepad",
               "onenote", "备忘录", "notes", "docs", "文档")),
]


def detect_register(app_title: str) -> str:
    """按前台窗口标题判断该用哪种写法；未知应用返回 'plain'。"""
    title = str(app_title or "").lower()
    for register, words in REGISTER_PATTERNS:
        if any(w in title for w in words):
            return register
    return "plain"


# 无歧义的填充词：出现就删（“就是说明天” -> “明天”）。
_FILLER_ALWAYS = re.compile(
    r"(?:嗯+|呃+|额+|就是说|你知道吧|怎么说呢|其实吧|um+|uh+|erm?)",
    re.IGNORECASE,
)
# 有歧义的词：只在标点/空白边界或句首删，避免误删有意义的“那个”“like”。
_FILLER_BOUNDARY = re.compile(
    r"(?:^|(?<=[，。,;；、\s]))(?:那个|这个这个|然后呢|like)(?=[，。,;；、\s]|$)",
    re.IGNORECASE,
)
_CN_DUP = re.compile(r"([\u4e00-\u9fff]{2,4})\s*\1")
_EN_DUP = re.compile(r"\b([A-Za-z]+)(?:\s+\1\b)+", re.IGNORECASE)
_ENDS = "。！？.!?…；;"
_REGISTER_END = {"email": "。", "plain": "。"}


def format_dictation(text: str, register: str = "plain") -> dict:
    """把口语整理成可落笔的文字：去填充词、去重复、收标点。

    rewrite 不在这里做：需要模型改写时由调用方传入（保持本函数零延迟）。
    """
    raw = str(text or "").strip()
    work = re.sub(r"\s+", " ", raw)
    removed: list[str] = []
    for _ in range(4):
        new = _FILLER_BOUNDARY.sub("", _FILLER_ALWAYS.sub("", work))
        if new == work:
            break
        work = new
    work = re.sub(r"^[，。、;；\s]+", "", work)
    work = re.sub(r"([，。、;；])\1+", r"\1", work)
    for pat, label in ((_CN_DUP, "cn_repeat"), (_EN_DUP, "en_repeat")):
        fixed = pat.sub(r"\1", work)
        if fixed != work:
            removed.append(label)
            work = fixed
    left = raw.count("嗯") + raw.count("那个")
    stripped_fillers = max(0, left - (work.count("嗯") + work.count("那个")))
    if stripped_fillers:
        removed.append(f"filler x{stripped_fillers}")
    work = work.strip()
    if register in _REGISTER_END and len(work) >= 6 and not work.endswith(tuple(_ENDS)):
        work += _REGISTER_END[register]
    if work[:1].isalpha() and work[:1].islower():
        work = work[0].upper() + work[1:]
    return {"text": work, "register": register, "removed": removed, "chars": len(work)}


def _win_clipboard_api():
    """声明 64 位句柄类型；用默认 c_int 会把 HGLOBAL 截断导致剪贴板读写失败。"""
    import ctypes  # noqa: PLC0415

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    return user32, kernel32


def _open_clipboard(user32) -> bool:
    for _ in range(5):  # 别的程序可能正占用剪贴板
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.03)
    return False


def _win_clipboard_get() -> str:
    import ctypes  # noqa: PLC0415

    user32, kernel32 = _win_clipboard_api()
    CF_UNICODETEXT = 13
    if not _open_clipboard(user32):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:  # noqa: BLE001
        return ""
    finally:
        user32.CloseClipboard()


def _win_clipboard_set(text: str) -> bool:
    import ctypes  # noqa: PLC0415

    user32, kernel32 = _win_clipboard_api()
    CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not _open_clipboard(user32):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)  # 失败时内存仍归我们
            return False
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        user32.CloseClipboard()


def _win_paste() -> None:
    import ctypes  # noqa: PLC0415

    user32 = ctypes.windll.user32
    VK_CONTROL, VK_V, KEYUP = 0x11, 0x56, 0x0002
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_V, 0, 0, 0)
    user32.keybd_event(VK_V, 0, KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYUP, 0)


def foreground_title() -> str:
    """前台窗口标题；失败返回空串（用于判断落笔场景）。"""
    if os.name != "nt":
        return ""
    try:
        import ctypes  # noqa: PLC0415

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value
    except Exception:  # noqa: BLE001
        return ""


def foreground_window() -> int:
    """记住听写开始时用户所在的窗口，录完再把焦点还回去。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes  # noqa: PLC0415

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        return int(user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def focus_window(hwnd: int) -> bool:
    """把焦点切回指定窗口；处理 Windows 前台锁，失败不抛异常。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        import ctypes  # noqa: PLC0415

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_bool
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.GetWindowThreadProcessId.restype = ctypes.c_uint
        user32.AttachThreadInput.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_bool]
        user32.AttachThreadInput.restype = ctypes.c_bool
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_bool
        kernel32.GetCurrentThreadId.restype = ctypes.c_uint
        target = ctypes.c_void_p(hwnd)
        if user32.GetForegroundWindow() == hwnd:
            return True
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        my_tid = kernel32.GetCurrentThreadId()
        attached = bool(fg_tid and user32.AttachThreadInput(my_tid, fg_tid, True))
        try:
            user32.ShowWindow(target, 9)  # SW_RESTORE：最小化的窗口也能接字
            ok = bool(user32.SetForegroundWindow(target))
        finally:
            if attached:
                user32.AttachThreadInput(my_tid, fg_tid, False)
        time.sleep(0.08)
        return ok
    except Exception:  # noqa: BLE001
        return False


def inject_text(text: str, *, dry_run: bool = False, restore_clipboard: bool = True) -> dict:
    """把文字打进当前焦点窗口（剪贴板 + Ctrl+V）。

    先保存旧剪贴板文本，粘贴 250ms 后还原，避免覆盖用户剪贴板。
    """
    text = str(text or "")
    if not text.strip():
        return {"ok": False, "reason": "empty", "chars": 0}
    if len(text) > 6000:
        text = text[:6000]
    if dry_run or os.name != "nt":
        return {"ok": True, "mode": "dry_run" if dry_run else "unsupported_platform",
                "chars": len(text)}
    old = _win_clipboard_get() if restore_clipboard else ""
    if not _win_clipboard_set(text):
        return {"ok": False, "reason": "clipboard_failed", "chars": 0}
    _win_paste()
    if restore_clipboard and old:
        import threading  # noqa: PLC0415

        def _restore() -> None:
            time.sleep(0.25)
            _win_clipboard_set(old)

        threading.Thread(target=_restore, daemon=True).start()
    return {"ok": True, "mode": "paste", "chars": len(text)}


# --------------------------------------------------------------------- 2. 词表
_LATIN_TERM = re.compile(r"\b[A-Za-z][A-Za-z0-9_.\-]{2,}\b")
_CN_TERM = re.compile(r"[\u4e00-\u9fff]{2,6}")
_QUOTED = re.compile(r"[「『“\"']([^」』”\"']{2,24})[」』”\"']")


def _strip_label(summary: str) -> str:
    return re.sub(r"^(?:名字|姓名|叫|昵称|英文名|公司|产品|项目|术语)\s*[:：]?\s*", "",
                  str(summary or "")).strip()


def learn_terms(memories: list[dict], limit: int = 120) -> list[str]:
    """从记忆台账里提取要纠正的词：引号词、latin 专名、people 类中文名。

    只取“看起来像专名”的词，避免把整句口语当词表。
    """
    out: list[str] = []

    def push(term: str) -> None:
        term = term.strip(" ·,，。:：;；")
        if not term or len(term) < 2 or len(term) > 24:
            return
        if term.lower() in {t.lower() for t in out}:
            return
        out.append(term)

    for mem in memories or []:
        summary = _strip_label(mem.get("summary", ""))
        detail = str(mem.get("detail") or "")
        for q in _QUOTED.findall(f"{summary} {detail}"):
            push(q)
        for token in _LATIN_TERM.findall(f"{summary} {detail}"):
            if any(c.isupper() for c in token[1:]) or any(c.isdigit() for c in token):
                push(token)
        if mem.get("category") == "people":
            # “普瑞亚是我同事” -> “普瑞亚”；“我同事叫小周” 取不出就不取
            head = re.split(r"是|的|在|，|,|；|;", summary)[0].strip()
            for token in _CN_TERM.findall(head):
                if 2 <= len(token) <= 6 and len(head) <= 6:
                    push(token)
            for token in _CN_TERM.findall(summary):
                if 2 <= len(token) <= 4 and len(token) == len(head):
                    push(token)
    return out[:limit]


def merge_terms(existing: list[str], new: list[str], limit: int = 200) -> list[str]:
    """合并词表；近似的写法只留一个（先来的优先，保留原有写法）。"""
    merged = list(existing or [])
    seen = {t.lower() for t in merged}
    for term in new or []:
        key = term.lower()
        if key in seen:
            continue
        if any(difflib.SequenceMatcher(None, key, t.lower()).ratio() >= 0.9 for t in merged):
            continue
        seen.add(key)
        merged.append(term)
    return merged[-limit:]


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z][A-Za-z0-9_.\-]+|[\u4e00-\u9fff]{2,6}", text or "")


def _hamming(a: str, b: str) -> int:
    return sum(1 for x, y in zip(a, b) if x != y)


def _fix_chinese(src: str, terms: list[str], fixes: list[dict]) -> str:
    """中文专名按等长滑窗纠错：3 字以上只允许错 1 个字。

    逐字分词会把“联系普瑞呀”整段当成一个 token，和 3 字词表永远对不上，
    所以这里不依赖分词，直接在原文上滑窗比较。
    """
    by_len: dict[int, list[str]] = {}
    for term in terms:
        if 3 <= len(term) <= 6 and re.fullmatch(r"[\u4e00-\u9fff]+", term or ""):
            by_len.setdefault(len(term), []).append(term)
    if not by_len:
        return src
    out, i = src, 0
    while i < len(out):
        exact = next((t for t in terms if out.startswith(t, i)), None)
        if exact:  # 已经是正确写法，别被别的近似词改掉
            i += len(exact)
            continue
        hit = None
        for length, group in by_len.items():
            window = out[i:i + length]
            if len(window) != length or window in group:
                continue
            for term in group:
                if _hamming(window, term) == 1:
                    hit = (window, term)
                    break
            if hit:
                break
        if hit:
            out = out[:i] + hit[1] + out[i + len(hit[1]):]
            fixes.append({"heard": hit[0], "wrote": hit[1], "ratio": 0.67})
            i += len(hit[1])
        else:
            i += 1
    return out


def apply_vocab(text: str, terms: list[str], *, min_ratio: float = 0.86) -> dict:
    """把听错的专名改回你的写法。

    latin 需 0.86；中文 3 字以上允许错 1 个字，2 字只认完全一致（防误改常用词）。
    """
    src = str(text or "")
    if not src or not terms:
        return {"text": src, "fixes": []}
    lowered = {t.lower(): t for t in terms}
    fixes: list[dict] = []
    out = src
    for token in _tokenize(src):
        low = token.lower()
        if low in lowered and lowered[low] == token:
            continue  # 已经是你写的那个样子
        best, best_ratio = None, 0.0
        for cand in terms:
            ratio = difflib.SequenceMatcher(None, low, cand.lower()).ratio()
            if ratio > best_ratio:
                best, best_ratio = cand, ratio
        if best is None:
            continue
        latin = bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_.\-]*", token))
        if latin:
            ok = best_ratio >= min_ratio and len(token) >= 3
            if ok and token != best:
                out = out.replace(token, best)
                fixes.append({"heard": token, "wrote": best, "ratio": round(best_ratio, 2)})
    out = _fix_chinese(out, terms, fixes)
    return {"text": out, "fixes": fixes}


def asr_hotwords(terms: list[str], limit: int = 40) -> list[str]:
    """给 ASR 的提示词（服务端支持则用，不支持会被忽略）。"""
    seen, out = set(), []
    for term in terms or []:
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------- 3/4. 编辑与校验
_EMAIL = re.compile(r"^[^@\s,，;；]+@[^@\s,，;；]+\.[A-Za-z]{2,}$")
_BAD_HEADER = re.compile(r"[\r\n]")


def draft_editable_fields(draft: dict) -> list[str]:
    if not isinstance(draft, dict):
        return []
    if draft.get("kind") == "reply":
        return ["text"]
    return ["to", "subject", "text"]


def draft_editable_values(draft: dict) -> dict:
    """给界面/确认卡的初始可改值。"""
    out: dict[str, str] = {}
    for field in draft_editable_fields(draft):
        value = draft.get(field)
        out[field] = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value or "")
    return out


def apply_edits(draft: dict, edits: dict) -> dict:
    """只在允许的字段上改；字符串收尾、列表去空。"""
    out = dict(draft or {})
    allowed = draft_editable_fields(out)
    for key, value in (edits or {}).items():
        if key not in allowed or value is None:
            continue
        if key == "to":
            if isinstance(value, str):
                parts = re.split(r"[,，;；\s]+", value)
            else:
                parts = list(value)
            out["to"] = [p.strip() for p in parts if p and p.strip()][:10]
        else:
            out[key] = str(value).strip()[:8000]
    return out


def validate_outbound(draft: dict, allowed_recipients: list[str] | None = None) -> dict:
    """发送前复核：没有非法收件人、没有头部注入、长度可控、白名单命中。"""
    errors: list[str] = []
    draft = dict(draft or {})
    if draft.get("kind") == "send":
        to = draft.get("to") or []
        if not isinstance(to, list) or not to:
            errors.append("缺少收件人")
        for addr in to:
            if _BAD_HEADER.search(str(addr)):
                errors.append("收件人含换行")
            elif not _EMAIL.match(str(addr)):
                errors.append(f"收件人格式不对：{addr}")
        allow = [a.strip().lower() for a in (allowed_recipients or []) if a and a.strip()]
        if allow:
            extra = [a for a in to if str(a).lower() not in allow]
            if extra:
                errors.append(f"不在白名单：{', '.join(extra)}")
        subject = str(draft.get("subject") or "")
        if _BAD_HEADER.search(subject):
            errors.append("主题含换行")
        if len(subject) > 200:
            errors.append("主题超过 200 字")
    text = str(draft.get("text") or "")
    if _BAD_HEADER.search(text) and draft.get("kind") == "reply":
        # 正文允许换行，只挡把头写进正文的异常控制字符
        if "\r" in text:
            errors.append("正文含异常回车")
    if not text.strip():
        errors.append("正文为空")
    if len(text) > 20000:
        errors.append("正文超过 20000 字")
    return {"ok": not errors, "errors": errors, "draft": draft}


def draft_summary(draft: dict) -> list[str]:
    """确认卡上的人话摘要；编辑后重新生成。"""
    if not isinstance(draft, dict):
        return []
    if draft.get("kind") == "reply":
        return [f"回复：{str(draft.get('subject') or '')}".rstrip("："),
                f"正文：{str(draft.get('text') or '')[:200]}"]
    return [f"收件人：{', '.join(draft.get('to') or [])}",
            f"主题：{draft.get('subject') or ''}",
            f"正文：{str(draft.get('text') or '')[:200]}"]


def parse_mail_edit(text: str) -> dict:
    """语音/文字改草稿：“改成发给 a@b.com”“主题改成周会”“正文改成……”。

    只解析用户明确点名的字段；没说正文就不要动正文。
    """
    raw = str(text or "").strip()
    if not raw:
        return {}
    edits: dict = {}
    m = re.search(r"(?:改成发给|收件人改成|发给|send (?:it )?to)\s*([^\s，。；;]+@[^\s，。；;]+)",
                  raw, re.IGNORECASE)
    if m:
        edits["to"] = m.group(1)
    m = re.search(r"(?:主题改成|主题是|subject[:：]?)\s*[：:]?\s*"
                  r"(.+?)(?=[，,；;]|正文改成|正文是|$)", raw, re.IGNORECASE)
    if m and m.group(1).strip():
        edits["subject"] = m.group(1).strip()[:120]
    m = re.search(r"(?:正文改成|正文是|body[:：]?)\s*[：:]?\s*(.+)$", raw, re.IGNORECASE)
    if m is None and not edits:
        m = re.search(r"^改成\s*[：:]?\s*(.+)$", raw)  # 只有“改成……”才算改正文
    if m and "text" not in edits:
        candidate = m.group(1).strip()
        if candidate and candidate != edits.get("subject"):
            edits["text"] = candidate
    return edits


# ------------------------------------------------------------------ 5. 短路表
# (action, 包含即命中, 精确别名)
# 私密模式由 private_command() 单独处理，这里不再重复列 private_on/off。
INTENTS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("time", ("现在几点", "几点了", "什么时间了", "what time"), ("几点", "报时")),
    ("date", ("今天几号", "今天日期", "今天是几号", "what's the date", "what date"),
     ("日期", "星期几")),
    ("undo", ("撤销", "撤回刚才", "undo that"), ("撤销上一步", "撤回")),
    ("surface:memory", ("打开记忆",), ("记忆",)),
    ("surface:inbox", ("打开收件箱",), ("收件箱",)),
    ("surface:connectors", ("打开连接器",), ()),
    ("dictation", ("听写模式", "开始听写"), ()),
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "").lower())


def match_intent(text: str) -> dict | None:
    """常见命令不进模型。返回 {action, phrase, confidence} 或 None。"""
    compact = _norm(text)
    if not compact:
        return None
    for action, contains, aliases in INTENTS:
        for phrase in aliases:
            if compact == _norm(phrase):
                return {"action": action, "phrase": phrase, "confidence": 1.0}
        for phrase in contains:
            if _norm(phrase) and _norm(phrase) in compact and len(_norm(phrase)) >= 2:
                # 长句里顺带提到命令时，只接受短句（<= 2 倍命令长度），防误触发
                if len(compact) <= len(_norm(phrase)) + 6:
                    return {"action": action, "phrase": phrase, "confidence": 0.95}
    return None


def intent_reply(action: str, *, now: datetime | None = None) -> str:
    """能在本地直接回答的意图。其余 action 由调用方处理。"""
    now = now or datetime.now()
    if action == "time":
        return f"现在是 {now.hour} 点 {now.minute:02d} 分。"
    if action == "date":
        weekday = "一二三四五六日"[now.weekday()]
        return f"今天是 {now.year} 年 {now.month} 月 {now.day} 日，周{weekday}。"
    return ""


# ---------------------------------------------------------------- 6. 不留痕
_PRIVATE_ON = ("不留痕", "私密模式", "这次别记", "别记这次", "不用记这次",
               "off the record", "private mode")
_PRIVATE_OFF = ("恢复记录", "可以记了", "关闭私密", "退出私密", "正常记录",
                "记下来吧", "on the record")
PRIVATE_PHRASES = {"on": _PRIVATE_ON, "off": _PRIVATE_OFF}


def private_command(text: str) -> str | None:
    """'on' / 'off' / None。“关闭私密”优先于“私密模式”。"""
    compact = _norm(text)
    if not compact or len(compact) > 24:
        return None
    for phrase in _PRIVATE_OFF:
        if _norm(phrase) in compact:
            return "off"
    for phrase in _PRIVATE_ON:
        if _norm(phrase) in compact:
            return "on"
    return None
