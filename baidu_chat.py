#!/usr/bin/env python3
"""百度对话后端：用真实 Firefox（Selenium）打开 chat.baidu.com 做多轮问答。

原理：把用户默认 Firefox 配置复制到临时目录（保留登录态和浏览记录），
用 geckodriver 启动真实 Firefox ESR，匿名或带登录态访问百度文心助手 chat.baidu.com，
在输入框里提问并读取回答。同一会话里连续提问就是百度原生的多轮对话，
不需要像其它后端那样拼接上一轮问题。
遇到百度验证码页时本模块暂停一段时间并直接提示用户。

命令行：
  python trae/baidu_chat.py "问题" [--max-chars N] [--json]
  python trae/baidu_chat.py            # 多轮对话，空行退出
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

BAIDU_CHAT_URL = "https://chat.baidu.com/"
INPUT_CSS = "textarea#chat-textarea"
SUBMIT_CSS = "span.ci-submit-button"
SUBMIT_IMG_CSS = "img#ci-submit-button-ai"
ANSWER_CSS = ".cosd-markdown-content"

MIN_INTERVAL = 3.0          # 两次提问的最小间隔
RATE_BLOCK = 300.0          # 被验证码拦住后的暂停时间（秒）
ANSWER_TIMEOUT = 120.0      # 等待一次回答的最长时间（秒）
POLL_INTERVAL = 1.0         # 轮询回答的间隔（秒）
STABLE_SECONDS = 2.5        # 回答文本稳定多久算生成完成（秒）
INPUT_SETTLE = 1.2          # 输入问题后等多久再点发送（秒）
BOX_TIMEOUT = 25.0          # 打开对话页后等输入框出现的最长时间（秒）
DEFAULT_MAX_CHARS = 1600
MAX_QUESTION_CHARS = 1000

_ZERO_WIDTH = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\u200e\u200f\ufeff\u2060"), None)

_LOCK = threading.Lock()
_STATE = {"last_request": 0.0, "blocked_until": 0.0}
_SESSION_LOCK = threading.Lock()
_PERSISTENT = {"session": None}


class BaiduChatError(RuntimeError):
    """百度对话失败，消息可直接给用户看。"""


def _reset_state_for_tests() -> None:
    with _LOCK:
        _STATE["last_request"] = 0.0
        _STATE["blocked_until"] = 0.0


def _truncate(text: str, max_chars) -> str:
    try:
        n = int(max_chars)
    except (TypeError, ValueError):
        n = DEFAULT_MAX_CHARS
    n = max(200, min(n, 6000))
    if len(text) <= n:
        return text
    return text[:n].rstrip() + "…"


def clean_answer(raw) -> str:
    """清理百度回答：去零宽字符、合并空白、去掉固定页脚。"""
    text = str(raw or "").translate(_ZERO_WIDTH)
    lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"[ \t\u00a0]+", " ", line).strip()
        if not line:
            continue
        if line in ("回答完成", "内容由AI生成，仅供参考《用户协议》",
                    "内容由AI生成，仅供参考"):
            continue
        if line.startswith("内容由AI生成，仅供参考"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _looks_blocked(text: str, url: str = "") -> bool:
    low = str(url or "").lower()
    if any(k in low for k in ("wappass.baidu.com", "tuxing", "/captcha",
                              "captcha?")):
        return True
    s = str(text or "")
    return any(k in s for k in (
        "百度安全验证", "拖动左侧滑块", "Baidu Security Verification",
        "请完成验证", "wappass.baidu.com/static/captcha",
    ))


def _block(msg: str = "") -> BaiduChatError:
    with _LOCK:
        _STATE["blocked_until"] = time.time() + RATE_BLOCK
    detail = f"（{msg[:40]}）" if msg else ""
    return BaiduChatError(f"百度暂时要求人机验证{detail}，请隔几分钟再试")


def _wait_turn() -> None:
    """限流检查 + 最小提问间隔。"""
    while True:
        with _LOCK:
            now = time.time()
            if now < _STATE["blocked_until"]:
                left = int(_STATE["blocked_until"] - now) + 1
                raise BaiduChatError(f"百度刚才要求验证，请 {left} 秒后再试")
            wait = MIN_INTERVAL - (now - _STATE["last_request"])
            if wait <= 0:
                _STATE["last_request"] = now
                return
        time.sleep(min(wait, 0.5))


def firefox_profile_dir(profile: str = "") -> str:
    """找要复制的 Firefox 配置目录；默认用系统默认 profile。"""
    prof = str(profile or os.environ.get("HER_BAIDU_FF_PROFILE") or "").strip()
    prof = prof.strip('"').strip("'")
    if prof:
        path = os.path.expanduser(prof)
        if os.path.isdir(path):
            return path
        if os.path.isfile(path) and os.path.basename(path) == "cookies.sqlite":
            return os.path.dirname(path)
        raise BaiduChatError("Firefox 配置目录不存在")
    try:
        import lightpanda_web
        db = lightpanda_web.firefox_cookie_db("")
        return os.path.dirname(db)
    except Exception as exc:  # noqa: BLE001
        raise BaiduChatError(
            "未找到 Firefox 配置目录，请先打开 Firefox 或传 profile 路径") from exc


def _find_firefox_binary() -> str:
    cand = str(os.environ.get("HER_BAIDU_FIREFOX") or "").strip()
    if cand:
        return cand
    if os.name == "nt":
        for p in (r"C:\Program Files\Mozilla Firefox\firefox.exe",
                  r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"):
            if os.path.isfile(p):
                return p
        path = shutil.which("firefox")
        if path:
            return path
        raise BaiduChatError(
            "未找到 Firefox，请安装到默认路径或设置 HER_BAIDU_FIREFOX")
    for name in ("firefox-esr", "firefox"):
        path = shutil.which(name)
        if path:
            return path
    raise BaiduChatError("未找到 Firefox（firefox-esr / firefox），请先安装")


def _find_geckodriver() -> str:
    cand = str(os.environ.get("HER_GECKODRIVER") or "").strip()
    if cand:
        return cand
    path = shutil.which("geckodriver")
    if path:
        return path
    if os.name == "nt":
        # 与 Firefox 同放的常规位置 + 用户工具目录
        for p in (r"C:\Program Files\Mozilla Firefox\geckodriver.exe",
                  os.path.expanduser(r"~\.local\bin\geckodriver.exe"),
                  os.path.expanduser(r"~\geckodriver.exe")):
            if os.path.isfile(p):
                return p
        raise BaiduChatError(
            "未找到 geckodriver，请下载 Windows 版放到 PATH、"
            r"~\.local\bin\ 或 Firefox 目录，或设置 HER_GECKODRIVER")
    local = os.path.expanduser("~/.local/bin/geckodriver")
    if os.path.isfile(local):
        return local
    raise BaiduChatError(
        "未找到 geckodriver，请安装到 ~/.local/bin 或设置 HER_GECKODRIVER")


def _copy_profile(src: str) -> str:
    dst = tempfile.mkdtemp(prefix="her-baidu-ff-")
    ignore = shutil.ignore_patterns(
        "lock", ".parentlock", "parent.lock", "*.sqlite-wal",
        "*.sqlite-shm", "cache2", "startupCache", "minidumps", "crashes",
        "saved-telemetry-pings", "sessionstore-backups")
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)
        for name in ("lock", ".parentlock", "parent.lock"):
            try:
                os.remove(os.path.join(dst, name))
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(dst, ignore_errors=True)
        raise BaiduChatError(f"复制 Firefox 配置失败：{exc}") from exc
    return dst


def _by_css():
    # Selenium 的 By.CSS_SELECTOR 就是字符串 "css selector"，
    # 这样单元测试不用安装 selenium 也能跑通假驱动。
    return "css selector"


class FirefoxChatSession:
    """真实 Firefox（Selenium）驱动 chat.baidu.com 的常驻会话，懒启动。"""

    def __init__(self, profile: str = "", headless=None, driver=None,
                 answer_timeout=None):
        self.profile = profile
        self.headless = headless
        self.answer_timeout = float(
            answer_timeout if answer_timeout is not None else ANSWER_TIMEOUT)
        self._driver = driver
        self._tmpdir = None
        self._started = False
        self._lock = threading.RLock()

    # --- 启动 / 关闭 ---
    def _create_driver(self):
        try:
            from selenium import webdriver
            from selenium.webdriver.firefox.options import Options
            from selenium.webdriver.firefox.service import Service
        except ImportError as exc:
            raise BaiduChatError(
                "没有安装 selenium，请先安装 selenium 和 geckodriver") from exc
        binary = _find_firefox_binary()
        gecko = _find_geckodriver()
        src = firefox_profile_dir(self.profile)
        tmpdir = _copy_profile(src)
        try:
            opts = Options()
            opts.binary_location = binary
            opts.add_argument("-profile")
            opts.add_argument(tmpdir)
            opts.add_argument("-no-remote")
            opts.add_argument("--width=1000")
            opts.add_argument("--height=900")
            opts.page_load_strategy = "eager"
            opts.set_preference("browser.sessionstore.resume_from_crash", False)
            opts.set_preference("browser.startup.page", 0)
            opts.set_preference("browser.startup.homepage", "about:blank")
            opts.set_preference("browser.shell.checkDefaultBrowser", False)
            headless = self.headless
            if headless is None:
                has_display = bool(
                    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
                headless = not (has_display or sys.platform in ("win32", "darwin"))
            if headless:
                opts.add_argument("-headless")
            service = Service(executable_path=gecko, log_output=os.devnull)
            driver = webdriver.Firefox(service=service, options=opts)
            driver.set_page_load_timeout(50)
            driver.set_script_timeout(20)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise BaiduChatError(
                f"启动 Firefox 失败：{type(exc).__name__}: {str(exc)[:160]}"
            ) from exc
        self._tmpdir = tmpdir
        atexit.register(self.close)
        return driver

    def _ensure_started(self) -> None:
        if self._started:
            return
        if self._driver is None:
            self._driver = self._create_driver()
        self._open_new_chat()
        self._started = True

    def _open_new_chat(self) -> None:
        try:
            self._driver.get(BAIDU_CHAT_URL)
        except Exception as exc:  # noqa: BLE001
            raise BaiduChatError(f"打开百度对话页失败：{str(exc)[:160]}") from exc
        deadline = time.time() + BOX_TIMEOUT
        while True:
            self._raise_if_blocked()
            if self._find_first(INPUT_CSS) is not None:
                return
            if time.time() >= deadline:
                raise BaiduChatError("打开百度对话页失败：没有找到输入框")
            time.sleep(0.3)

    def reset_conversation(self) -> None:
        """在同一个浏览器里新开一个百度对话。"""
        with self._lock:
            if not self._started:
                return
            self._open_new_chat()

    def close(self) -> None:
        with self._lock:
            driver, self._driver = self._driver, None
            tmpdir, self._tmpdir = self._tmpdir, None
            self._started = False
            if driver is not None:
                try:
                    driver.quit()
                except Exception:  # noqa: BLE001
                    pass
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    # --- 页面操作 ---
    def _page_text(self) -> str:
        try:
            txt = self._driver.execute_script(
                "return document.body ? document.body.innerText : ''")
            return str(txt or "")
        except Exception:  # noqa: BLE001
            return ""

    def _raise_if_blocked(self) -> None:
        url = str(getattr(self._driver, "current_url", "") or "")
        if _looks_blocked("", url) or _looks_blocked(self._page_text()[:4000]):
            raise _block("页面要求人机验证")

    def _find_first(self, css: str):
        By = _by_css()
        try:
            elements = self._driver.find_elements(By, css)
        except Exception:  # noqa: BLE001
            return None
        for el in elements:
            try:
                if el.is_displayed():
                    return el
            except Exception:  # noqa: BLE001
                continue
        return None

    def _answer_texts(self) -> list[str]:
        By = _by_css()
        out: list[str] = []
        try:
            elements = self._driver.find_elements(By, ANSWER_CSS)
        except Exception:  # noqa: BLE001
            return out
        for el in elements:
            try:
                if not el.is_displayed():
                    continue
                text = clean_answer(el.text)
            except Exception:  # noqa: BLE001
                continue
            if text:
                out.append(text)
        return out

    def _submit(self, question: str) -> None:
        box = self._find_first(INPUT_CSS)
        if box is None:
            raise BaiduChatError("没有找到百度输入框")
        try:
            box.click()
            box.clear()
        except Exception:  # noqa: BLE001
            pass
        box.send_keys(question)
        time.sleep(INPUT_SETTLE)
        btn = self._find_first(SUBMIT_CSS) or self._find_first(SUBMIT_IMG_CSS)
        if btn is None:
            raise BaiduChatError("没有找到百度发送按钮")
        try:
            self._driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'})", btn)
        except Exception:  # noqa: BLE001
            pass
        try:
            btn.click()
        except Exception:  # noqa: BLE001
            try:
                self._driver.execute_script("arguments[0].click()", btn)
            except Exception as exc:  # noqa: BLE001
                raise BaiduChatError(f"点击百度发送按钮失败：{exc}") from exc

    def _wait_answer(self, before_count: int) -> str:
        deadline = time.time() + self.answer_timeout
        last = ""
        since = 0.0
        while True:
            self._raise_if_blocked()
            texts = self._answer_texts()
            if len(texts) > before_count:
                # chat.baidu.com 一个回答会渲染成多段 .cosd-markdown-content
                # （正文 + 追问建议），只取本轮新增的第一段作为主答案。
                cur = texts[before_count] if before_count < len(texts) else texts[-1]
                if cur and "正在搜索" not in cur and "停止生成" not in cur:
                    now = time.time()
                    if cur == last:
                        if now - since >= STABLE_SECONDS:
                            return cur
                    else:
                        last = cur
                        since = now
            if time.time() >= deadline:
                raise BaiduChatError("等待百度回答超时")
            time.sleep(POLL_INTERVAL)

    def ask_question(self, question) -> str:
        """在当前百度对话里提问一次，返回回答文本。"""
        q = " ".join(str(question or "").split()).strip()
        if not q:
            raise BaiduChatError("问题为空")
        q = q[:MAX_QUESTION_CHARS]
        with self._lock:
            self._ensure_started()
            self._raise_if_blocked()
            before = len(self._answer_texts())
            self._submit(q)
            return self._wait_answer(before)


# --- 常驻会话管理（her 进程内复用） ---
def persistent_session() -> FirefoxChatSession:
    with _SESSION_LOCK:
        sess = _PERSISTENT["session"]
        if sess is None:
            sess = FirefoxChatSession()
            _PERSISTENT["session"] = sess
        return sess


def close_session() -> None:
    """关闭常驻浏览器会话并释放内存。"""
    with _SESSION_LOCK:
        sess = _PERSISTENT["session"]
        _PERSISTENT["session"] = None
    if sess is not None:
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass


def reset_conversation() -> bool:
    """新开一个百度对话；会话没启动时不做事。返回是否重置了已有会话。"""
    with _SESSION_LOCK:
        sess = _PERSISTENT["session"]
    if sess is None:
        return False
    try:
        sess.reset_conversation()
        return True
    except Exception:  # noqa: BLE001
        close_session()
        return False


def ask(question, history=None, max_chars=DEFAULT_MAX_CHARS,
        session=None) -> dict:
    """问百度一个问题，返回 {ok, text, kind, query}；不抛异常。

    history 只为和对话后端接口保持一致；百度在同一个页面里原生记住上下文。
    """
    q = " ".join(str(question or "").split()).strip()
    if not q:
        return {"ok": False, "text": "百度对话失败：问题为空",
                "kind": "error", "query": ""}
    try:
        _wait_turn()
        sess = session if session is not None else persistent_session()
        text = _truncate(clean_answer(sess.ask_question(q)), max_chars)
        if not text:
            return {"ok": False, "text": "百度没有返回可读的答案，请再试一次。",
                    "kind": "error", "query": q}
        return {"ok": True, "text": text, "kind": "chat", "query": q}
    except BaiduChatError as exc:
        if session is None:
            close_session()
        else:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": False, "text": f"百度对话失败：{exc}",
                "kind": "error", "query": q}
    except Exception as exc:  # noqa: BLE001
        if session is None:
            close_session()
        else:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": False,
                "text": f"百度对话失败：{type(exc).__name__}: {str(exc)[:120]}",
                "kind": "error", "query": q}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="baidu-chat",
        description="用真实 Firefox 打开百度文心助手做多轮问答")
    parser.add_argument("question", nargs="*", help="问题；不传进入多轮对话")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--new", action="store_true",
                        help="先用新浏览器会话和新的百度对话")
    args = parser.parse_args(argv)
    if args.new:
        close_session()
    if args.question:
        res = ask(" ".join(args.question), max_chars=args.max_chars)
        print(json.dumps(res, ensure_ascii=False)
              if args.as_json else res["text"])
        close_session()
        return 0 if res.get("ok") else 1
    print("百度对话：输入问题回车；直接回车退出。", flush=True)
    history: list[dict] = []
    code = 0
    try:
        while True:
            try:
                text = input("你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not text:
                break
            res = ask(text, history=history, max_chars=args.max_chars)
            print("百度>", res["text"], flush=True)
            if res.get("ok"):
                history.append({"q": text, "a": res["text"]})
                del history[:-6]
            else:
                code = 1
    finally:
        close_session()
    return code


if __name__ == "__main__":
    sys.exit(main())
