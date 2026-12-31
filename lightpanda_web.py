#!/usr/bin/env python3
"""Lightpanda 轻量网页工具：读取 JS 渲染页面和填表，不做图形渲染。

命令行 lp-web：
  lp-web read URL [--mode markdown|html|text] [--max-chars N] [--json]
  lp-web form URL [--fill SEL=VALUE ...] [--select SEL=VALUE ...]
                 [--click SEL ...] [--press KEY ...] [--wait SEL]
                 [--dump markdown|html|text|none] [--max-chars N] [--json]
  lp-web forms URL [--json]
  lp-web cookies import-firefox DOMAIN [--profile PATH] [--json]

也可作为模块被 voice_orchestrator 导入，复用同一套逻辑和常驻 MCP 会话。
分工：Lightpanda 负责读页、填表等无画面操作；Firefox 负责渲染、登录、扫码。
登录态桥接：用户在 Firefox 登录后，用 cookies import-firefox 把该网站 Cookie
导入 Lightpanda 的会话和本地 Cookie 文件；只迁移 Cookie，不含 localStorage。
"""
from __future__ import annotations

import argparse
import base64
import configparser
import glob
import json
import os
import queue
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit


class LightpandaError(RuntimeError):
    """Lightpanda 调用失败，消息可直接给用户或模型看。"""


DEFAULT_MAX_CHARS = 6000
MAX_CHARS_LIMIT = 20000
_DUMP_MODES = {
    "markdown": "markdown",
    "md": "markdown",
    "html": "html",
    "text": "semantic_tree_text",
    "tree": "semantic_tree_text",
}


def _lp_wsl_distro() -> str:
    """Windows 下承载 lightpanda 的 WSL 发行版（可用环境变量覆盖）。"""
    return os.environ.get("LIGHTPANDA_WSL_DISTRO", "").strip() or "Ubuntu-24.04"


_WSL_BIN_CACHE = {"path": ""}


def _wsl_lightpanda_bin() -> str:
    """在 WSL 里找 lightpanda 的 Linux 路径并缓存；找不到返回空串。"""
    if _WSL_BIN_CACHE["path"]:
        return _WSL_BIN_CACHE["path"]
    # base64 传输脚本，绕开 PowerShell → wsl.exe 的引号重排
    script = ('b="$(command -v lightpanda)"; '
              '[ -z "$b" ] && b="$HOME/.local/bin/lightpanda"; '
              'if [ -x "$b" ]; then printf "%s" "$b"; else exit 1; fi')
    encoded = base64.b64encode(script.encode()).decode()
    try:
        r = subprocess.run(
            ["wsl", "-d", _lp_wsl_distro(), "--", "bash", "-c",
             f"echo {encoded} | base64 -d | bash"],
            capture_output=True, timeout=25)
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        if r.returncode == 0 and out.startswith("/"):
            _WSL_BIN_CACHE["path"] = out
            return out
    except Exception:  # noqa: BLE001
        pass
    return ""


def lightpanda_bin() -> str:
    env = os.environ.get("LIGHTPANDA_BIN", "").strip()
    if env:
        return env
    found = shutil.which("lightpanda")
    if found:
        return found
    cand = os.path.expanduser("~/.local/bin/lightpanda")
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    if os.name == "nt":
        # Lightpanda 无原生 Windows 版：装在 WSL 里，返回其 Linux 路径
        wsl_bin = _wsl_lightpanda_bin()
        if wsl_bin:
            return wsl_bin
        raise LightpandaError(
            "未找到 lightpanda：请在 WSL（Ubuntu-24.04）里安装到 "
            "~/.local/bin/lightpanda，或设置 LIGHTPANDA_BIN")
    raise LightpandaError("未找到 lightpanda，请安装到 ~/.local/bin/lightpanda")


def _lp_argv(bin_path: str, args: list) -> list:
    """构建 lightpanda 命令行；Windows 上经 wsl.exe 调 WSL 内的 Linux 二进制。"""
    if os.name == "nt":
        return ["wsl", "-d", _lp_wsl_distro(), "--", bin_path] + list(args)
    return [bin_path] + list(args)


def _lp_path_arg(path: str) -> str:
    """传给 WSL 侧进程的路径：Windows 绝对路径转 /mnt/<盘>/ 形式。"""
    if os.name != "nt":
        return path
    p = str(path)
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m:
        rest = m.group(2).replace("\\", "/")
        return f"/mnt/{m.group(1).lower()}/{rest}"
    return p


def normalize_url(url) -> str:
    target = str(url or "").strip().strip('"').strip("'")
    if not target:
        raise LightpandaError("需要网址 url")
    if any(ch.isspace() or ord(ch) < 32 for ch in target):
        raise LightpandaError("网址不能包含空白或控制字符")
    if not target.lower().startswith(("http://", "https://")):
        target = "https://" + target
    if len(target) > 2000:
        raise LightpandaError("网址过长")
    return target


def _clamp_chars(max_chars) -> int:
    try:
        n = int(max_chars)
    except (TypeError, ValueError):
        n = DEFAULT_MAX_CHARS
    return max(200, min(n, MAX_CHARS_LIMIT))


def _truncate(text: str, max_chars) -> str:
    n = _clamp_chars(max_chars)
    if len(text) <= n:
        return text
    return text[:n] + f"\n…（已截断，共 {len(text)} 字符）"


def read_page(url, mode: str = "markdown", max_chars=DEFAULT_MAX_CHARS,
              timeout: int = 45) -> str:
    """用 lightpanda fetch 抓取单个页面，返回 markdown、html 或文字树。"""
    target = normalize_url(url)
    dump = _DUMP_MODES.get(str(mode or "markdown").strip().lower())
    if not dump:
        raise LightpandaError("mode 只能是 markdown/html/text")
    cmd = _lp_argv(lightpanda_bin(), ["fetch", "--log-level", "warn",
                                      "--dump", dump])
    jar = cookie_jar_path()
    if os.path.isfile(jar) and os.path.getsize(jar) > 0:
        cmd += ["--cookie", _lp_path_arg(jar)]
    cmd.append(target)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise LightpandaError(f"抓取超时（{int(timeout)} 秒）") from exc
    except OSError as exc:
        raise LightpandaError(f"启动 lightpanda 失败：{exc}") from exc
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        err_lines = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        detail = err_lines[-1] if err_lines else f"退出码 {proc.returncode}"
        raise LightpandaError(detail[:200])
    if not out:
        raise LightpandaError("页面没有可读内容")
    return _truncate(out, max_chars)


class LightpandaSession:
    """常驻 lightpanda mcp 会话：页面和 cookie 在多次调用之间保留。"""

    def __init__(self, binary: str | None = None, cookie_jar: str | None = None):
        self.binary = binary or lightpanda_bin()
        self.cookie_jar = cookie_jar or None
        self._lock = threading.RLock()
        self._next_id = 0
        self._buf = b""
        cmd = _lp_argv(self.binary, ["mcp", "--log-level", "warn"])
        if self.cookie_jar and os.path.isfile(self.cookie_jar):
            cmd += ["--cookie", _lp_path_arg(self.cookie_jar)]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as exc:
            raise LightpandaError(f"启动 lightpanda mcp 失败：{exc}") from exc
        # Windows 管道不支持 select 轮询：起一个后台读线程喂 queue
        self._q = queue.Queue() if os.name == "nt" else None
        if self._q is not None:
            self._reader = threading.Thread(
                target=self._reader_loop, daemon=True)
            self._reader.start()
        try:
            self._request("initialize", {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "her-lightpanda", "version": "1.0"},
            }, timeout=15)
            self._notify("notifications/initialized")
        except Exception:
            self.close()
            raise

    def alive(self) -> bool:
        return bool(self._proc) and self._proc.poll() is None

    def close(self) -> None:
        proc, self._proc = getattr(self, "_proc", None), None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            pass

    def _send(self, obj: dict) -> None:
        if not self.alive():
            raise LightpandaError("lightpanda mcp 已退出")
        try:
            self._proc.stdin.write(
                (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except OSError as exc:
            raise LightpandaError(f"写入 lightpanda mcp 失败：{exc}") from exc

    def _notify(self, method: str, params: dict | None = None) -> None:
        obj = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            obj["params"] = params
        self._send(obj)

    def _reader_loop(self) -> None:
        """Windows 专用：阻塞读子进程 stdout，塞进 queue；EOF 塞 b""。"""
        try:
            while self._proc and self._proc.poll() is None:
                chunk = os.read(self._proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                self._q.put(chunk)
        except OSError:
            pass
        finally:
            self._q.put(b"")

    def _recv(self, want_id: int, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        fd = self._proc.stdout.fileno()
        while True:
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == want_id:
                    return msg
            left = deadline - time.monotonic()
            if left <= 0:
                raise LightpandaError(f"lightpanda mcp 超时（{int(timeout)} 秒）")
            if self._q is not None:
                try:
                    chunk = self._q.get(timeout=min(left, 0.5))
                except queue.Empty:
                    continue
                if not chunk:
                    raise LightpandaError("lightpanda mcp 无响应")
                self._buf += chunk
                continue
            ready, _, _ = select.select([fd], [], [], min(left, 0.5))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise LightpandaError("lightpanda mcp 无响应")
            self._buf += chunk

    def _request(self, method: str, params: dict | None = None,
                 timeout: float = 30) -> dict:
        with self._lock:
            self._next_id += 1
            mid = self._next_id
            self._send({"jsonrpc": "2.0", "id": mid, "method": method,
                        "params": params or {}})
            msg = self._recv(mid, timeout)
        if msg.get("error"):
            err = msg["error"]
            detail = err.get("message") if isinstance(err, dict) else err
            raise LightpandaError(str(detail or err)[:300])
        return msg.get("result") or {}

    def call(self, tool: str, args: dict | None = None, timeout: float = 30) -> str:
        """调用一个 MCP 工具，返回文本；isError 时抛 LightpandaError。"""
        try:
            result = self._request(
                "tools/call", {"name": tool, "arguments": args or {}}, timeout)
        except Exception:
            if not self.alive():
                self.close()
            raise
        parts = [str(c.get("text") or "") for c in (result.get("content") or [])
                 if isinstance(c, dict)]
        text = "\n".join(p for p in parts if p).strip()
        if result.get("isError"):
            raise LightpandaError(text or f"{tool} 执行失败")
        return text


_SESSION: LightpandaSession | None = None
_SESSION_LOCK = threading.Lock()


def persistent_session() -> LightpandaSession:
    """her 进程内复用的 MCP 会话；进程退出后自动重启。"""
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None or not _SESSION.alive():
            _SESSION = LightpandaSession(cookie_jar=cookie_jar_path())
        return _SESSION


def reset_persistent_session() -> None:
    global _SESSION
    with _SESSION_LOCK:
        sess, _SESSION = _SESSION, None
    if sess is not None:
        sess.close()


def cookie_jar_path() -> str:
    """Lightpanda 持久 Cookie 文件路径（JSON 数组，只给本用户读写）。"""
    env = os.environ.get("LIGHTPANDA_COOKIE_JAR", "").strip()
    if env:
        return os.path.expanduser(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_STATE_HOME", "").strip() \
            or os.path.expanduser("~/.local/state")
    return os.path.join(base, "her", "lightpanda_cookies.json")


def normalize_domain(value) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    if not raw:
        raise LightpandaError("需要网站域名，比如 example.com")
    if "://" in raw:
        host = urlsplit(raw).hostname or ""
    else:
        host = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if host.count(":") == 1:
            host = host.split(":", 1)[0]
    host = host.strip().lower().rstrip(".")
    if host.startswith("."):
        host = host[1:]
    if (not host or len(host) > 253
            or any(ch.isspace() or ord(ch) < 32 for ch in host)
            or not re.fullmatch(r"[a-z0-9.\-:]+", host) or ".." in host):
        raise LightpandaError("域名格式不对")
    return host


_FIREFOX_ROOTS = (
    "~/.config/mozilla/firefox",
    "~/.mozilla/firefox",
    "~/snap/firefox/common/.mozilla/firefox",
    "~/.var/app/org.mozilla.firefox/.mozilla/firefox",
    "~/.var/app/org.mozilla.firefox/config/mozilla/firefox",
    "~/AppData/Roaming/Mozilla/Firefox",  # Windows
)


def _profiles_ini_defaults(root: str) -> list[str]:
    ini = os.path.join(root, "profiles.ini")
    if not os.path.isfile(ini):
        return []
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(ini, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return []
    out: list[str] = []
    for sec in parser.sections():
        if sec.startswith("Install"):
            d = parser.get(sec, "Default", fallback="").strip()
            if d:
                out.append(d)
    for sec in parser.sections():
        if sec.startswith("Profile") and parser.get(sec, "Default", fallback="") == "1":
            p = parser.get(sec, "Path", fallback="").strip()
            if p:
                if parser.get(sec, "IsRelative", fallback="1") != "0":
                    p = os.path.join(root, p)
                out.append(p)
    return out


def firefox_cookie_db(profile: str = "") -> str:
    prof = str(profile or "").strip().strip('"').strip("'")
    if prof:
        path = os.path.expanduser(prof)
        if os.path.isfile(path):
            return path
        db = os.path.join(path, "cookies.sqlite")
        if os.path.isfile(db):
            return db
        raise LightpandaError("Firefox 配置目录里没有 cookies.sqlite")
    fallback: list[str] = []
    for root in _FIREFOX_ROOTS:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            continue
        for cand in _profiles_ini_defaults(root):
            if not os.path.isabs(cand):
                cand = os.path.join(root, cand)
            db = os.path.join(cand, "cookies.sqlite")
            if os.path.isfile(db):
                return db
        fallback.extend(glob.glob(os.path.join(root, "*", "cookies.sqlite")))
    if fallback:
        fallback.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return fallback[0]
    raise LightpandaError("未找到 Firefox 的 cookies.sqlite，请先打开 Firefox 登录网站，或传 profile 路径")


def firefox_cookies(domain, profile: str = "", now=None) -> list[dict]:
    """从 Firefox 的 cookies.sqlite 读出会发给指定网站的未过期 Cookie。"""
    d = normalize_domain(domain)
    db = firefox_cookie_db(profile)
    stamp = time.time() if now is None else float(now)
    tmpdir = tempfile.mkdtemp(prefix="lp-ffcookies-")
    try:
        for suffix in ("", "-wal", "-shm"):
            src = db + suffix
            if os.path.isfile(src):
                shutil.copyfile(src, os.path.join(tmpdir, "cookies.sqlite" + suffix))
        conn = sqlite3.connect(os.path.join(tmpdir, "cookies.sqlite"))
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(moz_cookies)")}
            need = {"name", "value", "host", "path", "expiry",
                    "isSecure", "isHttpOnly", "sameSite"}
            if not need.issubset(cols):
                raise LightpandaError("Firefox Cookie 数据库格式不认识")
            select_cols = [c for c in (
                "name", "value", "host", "path", "expiry", "isSecure",
                "isHttpOnly", "sameSite", "originAttributes",
                "isPartitionedAttributeSet") if c in cols]
            rows = conn.execute(
                "SELECT " + ", ".join(select_cols) + " FROM moz_cookies").fetchall()
        except sqlite3.Error as exc:
            raise LightpandaError(f"读取 Firefox Cookie 失败：{exc}") from exc
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    cookies: dict[tuple[str, str, str], dict] = {}
    idx = {c: i for i, c in enumerate(select_cols)}
    same_site_map = {1: "lax", 2: "strict", 256: "none"}
    for row in rows:
        host = str(row[idx["host"]] or "").strip().lower()
        name = str(row[idx["name"]] or "")
        base = host.lstrip(".")
        if not base or not name:
            continue
        if host.startswith("."):
            if not (d == base or d.endswith("." + base)):
                continue
        elif d != host:
            continue
        if "originAttributes" in idx and str(row[idx["originAttributes"]] or ""):
            continue
        if "isPartitionedAttributeSet" in idx and row[idx["isPartitionedAttributeSet"]]:
            continue
        try:
            expiry = int(row[idx["expiry"]] or 0)
        except (TypeError, ValueError):
            expiry = 0
        if expiry > 0 and expiry <= stamp:
            continue
        raw_val = row[idx["value"]]
        if isinstance(raw_val, bytes):
            value = raw_val.decode("utf-8", "replace")
        else:
            value = "" if raw_val is None else str(raw_val)
        cookie = {
            "name": name,
            "value": value,
            "domain": host,
            "path": str(row[idx["path"]] or "/"),
            "secure": bool(row[idx["isSecure"]]),
            "httpOnly": bool(row[idx["isHttpOnly"]]),
        }
        if expiry > 0:
            cookie["expires"] = expiry
        try:
            ss = same_site_map.get(int(row[idx["sameSite"]] or 0))
        except (TypeError, ValueError):
            ss = None
        if ss:
            cookie["sameSite"] = ss
        cookies[(name, host, cookie["path"])] = cookie
    return list(cookies.values())


def _load_cookie_jar(path: str) -> list[dict]:
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [c for c in data if isinstance(c, dict)
            and c.get("name") and c.get("domain")]


def _save_cookie_jar(path: str, cookies: list[dict]) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _merge_cookie_lists(base, extra, now=None) -> list[dict]:
    merged: dict[tuple[str, str, str], dict] = {}
    stamp = time.time() if now is None else float(now)
    for item in list(base or []) + list(extra or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        dom = str(item.get("domain") or "")
        path = str(item.get("path") or "/")
        if not name or not dom:
            continue
        key = (name, dom, path)
        try:
            exp = item.get("expires")
            if exp is not None and float(exp) > 0 and float(exp) <= stamp:
                merged.pop(key, None)
                continue
        except (TypeError, ValueError):
            pass
        merged[key] = item
    return list(merged.values())


def import_firefox_cookies(domain, profile: str = "", session=None,
                           jar: str | None = None, now=None) -> dict:
    """把 Firefox 里目标网站的 Cookie 导入 Lightpanda 会话和本地 Cookie 文件。

    只迁移 Cookie（含 HttpOnly），不含 localStorage；不返回 Cookie 值。
    """
    target = normalize_domain(domain)
    cookies = firefox_cookies(target, profile=profile, now=now)
    if not cookies:
        raise LightpandaError(
            f"Firefox 里没有 {target} 的未过期 Cookie，请先在 Firefox 登录该网站")
    jar_path = jar or cookie_jar_path()
    existing = _load_cookie_jar(jar_path)
    _save_cookie_jar(jar_path, _merge_cookie_lists(existing, cookies, now=now))
    if session is not None:
        try:
            session.call("setCookies", {"cookies": cookies}, timeout=20)
        except LightpandaError as exc:
            raise LightpandaError(
                f"Cookie 已写入文件，但注入当前 Lightpanda 会话失败：{str(exc)[:160]}")
    return {"ok": True, "domain": target, "count": len(cookies), "jar": jar_path}


def _maybe_json(value):
    if isinstance(value, str):
        raw = value.strip()
        if raw[:1] in ("{", "["):
            try:
                return json.loads(raw)
            except ValueError:
                return value
    return value


def _as_pairs(value, name: str) -> list[tuple[str, str]]:
    value = _maybe_json(value)
    if value is None or value == "":
        return []
    if isinstance(value, dict):
        raw = list(value.items())
    elif isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise LightpandaError(f"{name} 需要 {{选择器: 值}} 或 '选择器=值'")
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, dict) and "selector" in item:
            sel, val = item.get("selector"), item.get("value", "")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            sel, val = item
        elif isinstance(item, str) and "=" in item:
            sel, val = item.split("=", 1)
        else:
            raise LightpandaError(f"{name} 项格式不对，用 选择器=值")
        sel = str(sel or "").strip()
        if not sel:
            raise LightpandaError(f"{name} 缺少选择器")
        pairs.append((sel, "" if val is None else str(val)))
    return pairs


def _as_list(value, name: str) -> list[str]:
    value = _maybe_json(value)
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise LightpandaError(f"{name} 需要字符串或列表")
    return [str(x).strip() for x in value if str(x or "").strip()]


def form_page(url: str = "", fill=None, select=None, click=None, press=None,
              wait: str = "", dump: str = "markdown",
              max_chars=DEFAULT_MAX_CHARS,
              session: LightpandaSession | None = None,
              timeout: int = 90) -> dict:
    """打开页面并按顺序填表/下拉/点击/按键/等待，最后读取页面内容。

    session 传入时复用常驻页面（保留 cookie）；不传则本次新建并关闭。
    返回 {"ok", "url", "actions", "dump", "text"}。
    """
    del timeout  # 每个 MCP 请求各自带超时
    target = normalize_url(url) if str(url or "").strip() else ""
    fills = _as_pairs(fill, "fill")
    selects = _as_pairs(select, "select")
    clicks = _as_list(click, "click")
    presses = _as_list(press, "press")
    wait_sel = str(wait or "").strip()
    dump_mode = str(dump or "markdown").strip().lower()
    if dump_mode == "none":
        dump_mode = ""
    if dump_mode and dump_mode not in _DUMP_MODES:
        raise LightpandaError("dump 只能是 markdown/html/text/none")
    own = session is None
    sess = session or LightpandaSession()
    actions: list[str] = []
    try:
        if target:
            sess.call("goto", {"url": target}, timeout=35)
            actions.append(f"打开 {target}")
        else:
            cur = ""
            try:
                cur = sess.call("getUrl", {}, timeout=10).strip()
            except LightpandaError:
                cur = ""
            if not cur:
                raise LightpandaError("当前没有已打开的页面，需要网址 url")
        for sel, val in fills:
            sess.call("fill", {"selector": sel, "value": val}, timeout=20)
            actions.append(f"填写 {sel}")
        for sel, val in selects:
            sess.call("selectOption", {"selector": sel, "value": val}, timeout=20)
            actions.append(f"选择 {sel}")
        for sel in clicks:
            sess.call("click", {"selector": sel}, timeout=25)
            actions.append(f"点击 {sel}")
        for key in presses:
            sess.call("press", {"key": key}, timeout=20)
            actions.append(f"按键 {key}")
        if wait_sel:
            sess.call("waitForSelector", {"selector": wait_sel}, timeout=20)
            actions.append(f"等待 {wait_sel}")
        current = ""
        try:
            current = sess.call("getUrl", {}, timeout=10).strip()
        except LightpandaError:
            current = ""
        dump_text = ""
        if dump_mode:
            dump_args = {"maxBytes": _clamp_chars(max_chars) * 6}
            if dump_mode == "html":
                dump_text = sess.call("html", dump_args, timeout=25)
            elif dump_mode == "text":
                dump_text = sess.call("tree", dump_args, timeout=25)
            else:
                dump_text = sess.call("markdown", dump_args, timeout=25)
            dump_text = _truncate(dump_text.strip(), max_chars)
        lines: list[str] = []
        if actions:
            lines.append("已完成：" + "；".join(actions))
        if current:
            lines.append(f"当前页面：{current}")
        if dump_text:
            lines.append("")
            lines.append(dump_text)
        text = "\n".join(lines).strip()
        return {"ok": True, "url": current, "actions": actions,
                "dump": dump_text, "text": text or "完成"}
    finally:
        if own:
            sess.close()


def list_forms(url, max_chars=DEFAULT_MAX_CHARS) -> str:
    """列出页面里的表单和字段，便于填表前确认选择器。"""
    target = normalize_url(url)
    sess = LightpandaSession()
    try:
        sess.call("goto", {"url": target}, timeout=35)
        text = sess.call("detectForms", {}, timeout=25)
    finally:
        sess.close()
    return _truncate(text.strip() or "页面没有表单", max_chars)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lp-web", description="Lightpanda 网页读页/填表（不渲染画面）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_read = sub.add_parser("read", help="抓取页面并输出正文/HTML/文字树")
    p_read.add_argument("url")
    p_read.add_argument("--mode", default="markdown",
                        choices=["markdown", "html", "text"])
    p_read.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    p_read.add_argument("--json", action="store_true", dest="as_json")
    p_form = sub.add_parser("form", help="打开页面并填表/点击/按键后读取结果")
    p_form.add_argument("url", nargs="?", default="")
    p_form.add_argument("--fill", action="append", default=[],
                        metavar="SEL=VALUE")
    p_form.add_argument("--select", action="append", default=[],
                        metavar="SEL=VALUE")
    p_form.add_argument("--click", action="append", default=[], metavar="SEL")
    p_form.add_argument("--press", action="append", default=[], metavar="KEY")
    p_form.add_argument("--wait", default="", metavar="SEL")
    p_form.add_argument("--dump", default="markdown",
                        choices=["markdown", "html", "text", "none"])
    p_form.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    p_form.add_argument("--json", action="store_true", dest="as_json")
    p_forms = sub.add_parser("forms", help="列出页面表单字段")
    p_forms.add_argument("url")
    p_forms.add_argument("--json", action="store_true", dest="as_json")
    p_cookies = sub.add_parser("cookies", help="管理 Lightpanda 的 Cookie")
    csub = p_cookies.add_subparsers(dest="cookies_cmd", required=True)
    p_imp = csub.add_parser("import-firefox",
                            help="从 Firefox 导入指定网站的 Cookie")
    p_imp.add_argument("domain")
    p_imp.add_argument("--profile", default="",
                       help="Firefox 配置目录或 cookies.sqlite 路径")
    p_imp.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "read":
            text = read_page(args.url, mode=args.mode, max_chars=args.max_chars)
            payload = {"ok": True, "text": text}
            print(json.dumps(payload, ensure_ascii=False)
                  if args.as_json else text)
        elif args.cmd == "form":
            out = form_page(
                url=args.url, fill=args.fill, select=args.select,
                click=args.click, press=args.press, wait=args.wait,
                dump=args.dump, max_chars=args.max_chars)
            print(json.dumps(out, ensure_ascii=False)
                  if args.as_json else out["text"])
        elif args.cmd == "forms":
            text = list_forms(args.url)
            payload = {"ok": True, "text": text}
            print(json.dumps(payload, ensure_ascii=False)
                  if args.as_json else text)
        elif args.cmd == "cookies":
            out = import_firefox_cookies(args.domain, profile=args.profile)
            text = (f"已从 Firefox 导入 {out['count']} 条 {out['domain']} 的 Cookie "
                    f"到 {out['jar']}，Lightpanda 下次启动会自动加载")
            payload = {"ok": True, "text": text, **out}
            print(json.dumps(payload, ensure_ascii=False)
                  if args.as_json else text)
        return 0
    except LightpandaError as exc:
        if getattr(args, "as_json", False):
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False))
        else:
            print(f"FAIL {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
