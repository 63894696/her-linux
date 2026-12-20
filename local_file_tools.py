"""本机工具：供 her 助手和看屏 omni realtime 共用。

包括写文件、读文件、列目录、找文件和执行 bash 命令。
通用 agent 能力（如运行 git/python/node 等本机命令行工具）通过 run_command 提供。
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import time

WRITE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": (
            "把文字写入本地文本文件（UTF-8）。路径可写绝对路径，也可写相对桌面的"
            "文件名；append=true 时追加到末尾，否则覆盖。不能写系统或程序目录。"
            "用户要求保存/写入/记到文件时使用。"),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "文件路径，如 /home/debianuser/Desktop/笔记.txt 或 笔记.txt"},
                "content": {"type": "string", "description": "要写入的文本内容"},
                "append": {"type": "boolean",
                           "description": "true=追加到文件末尾，默认 false 覆盖写入"},
            },
            "required": ["path", "content"],
        },
    },
}

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "读取本机文本文件内容（UTF-8，最多返回约 6000 字符）。路径可用绝对路径，"
            "相对路径按桌面解析。可用 offset/limit 按行读取大文件。"),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "offset": {"type": "integer", "description": "起始行号（从 1 开始），默认 1"},
                "limit": {"type": "integer", "description": "最多读取行数，默认 200"},
            },
            "required": ["path"],
        },
    },
}

LIST_DIR_TOOL = {
    "type": "function",
    "function": {
        "name": "list_dir",
        "description": (
            "列出本机目录中的文件和子目录。目录名以 / 结尾。路径可写绝对路径，"
            "相对路径按桌面解析；不传 path 时列出用户主目录。"),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，默认用户主目录"},
            },
        },
    },
}

SEARCH_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "search_files",
        "description": (
            "按文件名在本机用户目录里查找文件（可用 * 通配符，如 *.js 或 rea*）。"
            "最多返回 30 条，跳过系统目录。"),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "文件名关键词或通配符"},
                "path": {"type": "string", "description": "搜索起始目录，默认用户主目录"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 30"},
            },
            "required": ["pattern"],
        },
    },
}

RUN_COMMAND_TOOL = {
    "type": "function",
    "function": {
        "name": "run_command",
        "description": (
            "在 bash 里执行一条命令并返回输出，可用于查询本机信息，或运行"
            "本机命令行工具（如 git、python、node、npm）。默认在用户主目录执行；"
            "删除、格式化、关机、结束进程等破坏性命令会被拒绝。"),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string",
                            "description": "bash 命令，如 ls 或 node --version"},
                "cwd": {"type": "string", "description": "可选：工作目录，默认用户主目录"},
                "timeout_s": {"type": "integer",
                              "description": "可选：超时秒数，默认 60，最大 180"},
            },
            "required": ["command"],
        },
    },
}

DELETE_PATH_TOOL = {
    "type": "function",
    "function": {
        "name": "delete_path",
        "description": (
            "删除本机的一个文件或文件夹。每次都会先在界面上请用户确认，允许后先把原文件"
            "完整备份到桌面的「灵犀删除备份」文件夹，再删除原文件，方便手动恢复。"
            "不能删除系统/程序目录、磁盘根目录、用户主目录、桌面或备份目录本身，"
            "不支持通配符。用户要求删除文件或文件夹时使用。"),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "要删除的文件或文件夹路径，推荐绝对路径"},
            },
            "required": ["path"],
        },
    },
}

# 通用本机工具（看屏实时会话使用）
GENERAL_TOOLS = [
    WRITE_FILE_TOOL,
    READ_FILE_TOOL,
    LIST_DIR_TOOL,
    SEARCH_FILES_TOOL,
    RUN_COMMAND_TOOL,
    DELETE_PATH_TOOL,
]

_BANNED_COMMAND_PARTS = (
    "shutdown", "reboot", "halt", "poweroff",
    "mkfs", "fdisk", "parted", "wipefs",
    "dd if=", "dd of=/dev/",
    "rm -rf /", "rm -rf /*", "chmod -R 777 /", "chown -R root",
    "init 0", "init 6", "telinit 0", "telinit 6",
    ":(){:|:&};:",
)

_SKIP_SEARCH_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv",
    ".cache", "lost+found",
}


def _home_dir() -> str:
    return os.path.expanduser("~")


def _default_dir() -> str:
    desktop = os.path.join(_home_dir(), "Desktop")
    return desktop if os.path.isdir(desktop) else _home_dir()


def _resolve_path(raw: str, default_dir: str | None = None) -> str:
    text = str(raw or "").strip().strip('"')
    if not text:
        return os.path.abspath(default_dir or _default_dir())
    if not os.path.isabs(text):
        text = os.path.join(default_dir or _default_dir(), text)
    return os.path.abspath(os.path.expanduser(os.path.expandvars(text)))


def _protected_roots() -> list[str]:
    roots = []
    for path in ("/bin", "/sbin", "/usr", "/etc", "/lib", "/lib64",
                 "/boot", "/proc", "/sys", "/dev", "/root", "/opt"):
        if os.path.exists(path):
            roots.append(os.path.abspath(path).lower())
    seen: set[str] = set()
    out: list[str] = []
    for root in roots:
        if root not in seen:
            seen.add(root)
            out.append(root)
    return out


def t_write_file(path: str, content: str = "", append: bool = False) -> str:
    raw = str(path or "").strip().strip('"')
    if not raw:
        return "没写入：缺少文件路径"
    if not os.path.isabs(raw):
        raw = os.path.join(_default_dir(), raw)
    target = os.path.abspath(os.path.expanduser(raw))
    low = target.lower()
    for root in _protected_roots():
        if low == root or low.startswith(root + os.sep.lower()):
            return "没写入：不能写系统或程序目录，请换到桌面或用户文件夹"
    if os.path.isdir(target):
        return f"没写入：{target} 是一个文件夹"
    text = "" if content is None else str(content)
    if len(text.encode("utf-8")) > 2 * 1024 * 1024:
        return "没写入：内容超过 2MB"
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "a" if append else "w", encoding="utf-8",
                  newline="\n") as fh:
            fh.write(text)
    except Exception as exc:  # noqa: BLE001
        return f"写文件失败：{type(exc).__name__}: {str(exc)[:160]}"
    verb = "已追加到" if append else "已写入"
    return f"{verb} {target}（{len(text)} 字）"


def t_read_file(path: str, offset: int = 1, limit: int = 200) -> str:
    raw = str(path or "").strip().strip('"')
    if not raw:
        return "没读取：缺少文件路径"
    target = _resolve_path(raw)
    if not os.path.exists(target):
        return f"文件不存在：{target}"
    if os.path.isdir(target):
        return f"{target} 是文件夹，请用 list_dir"
    try:
        with open(target, "rb") as fh:
            data = fh.read(200 * 1024)
    except Exception as exc:  # noqa: BLE001
        return f"读文件失败：{type(exc).__name__}: {str(exc)[:160]}"
    if b"\x00" in data[:2048]:
        return f"这是二进制文件，大小 {os.path.getsize(target)} 字节：{target}"
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    try:
        start = max(1, int(offset or 1))
        count = max(1, min(int(limit or 200), 1000))
    except (TypeError, ValueError):
        start, count = 1, 200
    selected = lines[start - 1:start - 1 + count]
    out = "\n".join(selected)
    total = len(lines)
    if len(out) > 6000:
        out = out[:6000] + "\n[内容过长，已截断]"
    if start + len(selected) <= total:
        out += f"\n[还有更多行，共 {total} 行；可用 offset 继续读]"
    if not out.strip():
        return f"文件为空或超出范围：{target}（共 {total} 行）"
    return out


def t_list_dir(path: str = "") -> str:
    raw = str(path or "").strip().strip('"')
    if raw:
        target = _resolve_path(raw)
    else:
        target = _resolve_path("", _home_dir())
    if not os.path.isdir(target):
        return f"目录不存在：{target}"
    try:
        entries = list(os.scandir(target))
    except Exception as exc:  # noqa: BLE001
        return f"列目录失败：{type(exc).__name__}: {str(exc)[:160]}"
    dirs = sorted((e.name for e in entries if e.is_dir()), key=str.lower)
    files = sorted((e.name for e in entries if not e.is_dir()), key=str.lower)
    lines = [d + "/" for d in dirs] + files
    if not lines:
        return f"空目录：{target}"
    shown = lines[:80]
    out = f"{target}\n" + "\n".join(shown)
    if len(lines) > len(shown):
        out += f"\n[共 {len(lines)} 项，只显示前 {len(shown)} 项]"
    return out


def t_search_files(pattern: str, path: str = "", limit: int = 30) -> str:
    pat = str(pattern or "").strip().strip('"')
    if not pat:
        return "没查找：缺少文件名关键词"
    root = (_resolve_path(path) if str(path or "").strip()
            else _resolve_path("", _home_dir()))
    if not os.path.isdir(root):
        return f"目录不存在：{root}"
    try:
        max_hits = max(1, min(int(limit or 30), 100))
    except (TypeError, ValueError):
        max_hits = 30
    low_pat = pat.lower()
    wildcard = any(ch in pat for ch in "*?")
    hits: list[str] = []
    deadline = time.monotonic() + 8.0
    timed_out = False
    for cur, dirs, files in os.walk(root):
        if time.monotonic() > deadline:
            timed_out = True
            break
        dirs[:] = [
            d for d in dirs
            if d.lower() not in _SKIP_SEARCH_DIRS and not d.startswith(".")
        ]
        for name in files:
            low = name.lower()
            if (fnmatch.fnmatch(low, low_pat) if wildcard else low_pat in low):
                hits.append(os.path.join(cur, name))
                if len(hits) >= max_hits:
                    break
        if len(hits) >= max_hits:
            break
    if not hits:
        return "没有找到匹配的文件" + ("（搜索超时，可缩小目录）" if timed_out else "")
    out = "\n".join(hits)
    if timed_out:
        out += "\n[搜索超时，只返回已找到的部分]"
    return out


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _decode_output(data) -> str:
    if not data:
        return ""
    if isinstance(data, str):
        return data
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _clip_output(text: str, limit: int = 5000) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return text[:head] + "\n...[输出过长，已省略中间部分]...\n" + text[-tail:]


def t_run_command(command: str, cwd: str = "", timeout_s: int = 60) -> str:
    cmd = str(command or "").strip()
    if not cmd:
        return "没执行：缺少命令"
    if _uses_delete_command(cmd):
        return "拒绝执行：删除请使用 delete_path 工具（会先备份并需要确认）"
    low = cmd.lower()
    for bad in _BANNED_COMMAND_PARTS:
        if bad in low:
            return f"拒绝执行：命令包含破坏性操作（{bad.strip()}）"
    raw_cwd = str(cwd or "").strip().strip('"')
    workdir = _resolve_path(raw_cwd, _home_dir()) if raw_cwd else _home_dir()
    if not os.path.isdir(workdir):
        return f"工作目录不存在：{workdir}"
    try:
        timeout = max(1, min(int(timeout_s or 60), 180))
    except (TypeError, ValueError):
        timeout = 60
    import sys as _sys
    if _sys.platform == "win32":
        script = ("$OutputEncoding=[Console]::OutputEncoding="
                  "[System.Text.Encoding]::UTF8; " + cmd)
        argv = ["powershell", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script]
    else:
        argv = ["bash", "-c", cmd]
    try:
        proc = subprocess.run(
            argv, cwd=workdir, env=_child_env(), capture_output=True,
            timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        partial = (_decode_output(exc.stdout) + _decode_output(exc.stderr)).strip()
        note = f"命令超时（{timeout} 秒），可以加大 timeout_s（最大 180）"
        return _clip_output((partial + "\n" + note).strip())
    except Exception as exc:  # noqa: BLE001
        return f"命令执行失败：{type(exc).__name__}: {str(exc)[:160]}"
    text = (_decode_output(proc.stdout) + _decode_output(proc.stderr)).strip()
    if not text:
        if proc.returncode == 0:
            return "(命令已执行，无输出)"
        return f"(命令无输出，退出码 {proc.returncode})"
    if proc.returncode != 0:
        text = f"{text}\n[退出码 {proc.returncode}]"
    return _clip_output(text)


# ---------------------------------------------------------------- 命令风险分类
# 只读查询可直接执行；写操作、运行外部程序等先由界面确认；破坏性命令直接拒绝。
_SAFE_COMMANDS = {
    "get-childitem", "gci", "dir", "ls",
    "get-content", "gc", "cat", "type",
    "get-item", "gi", "get-itemproperty", "gp",
    "test-path", "resolve-path", "select-string", "sls",
    "measure-object", "measure", "get-process", "ps", "get-service", "gsv",
    "get-location", "gl", "pwd", "get-date", "get-host", "get-computerinfo",
    "get-netipaddress", "get-netipconfiguration", "get-netroute",
    "ipconfig", "ping", "tracert", "netstat", "nslookup", "whoami",
    "hostname", "systeminfo", "tasklist", "where", "where.exe",
    "get-filehash", "get-acl", "get-command", "gcm", "get-help", "help",
    "man", "get-member", "gm", "get-variable", "gv", "get-psdrive",
    "get-volume", "get-disk", "write-output", "write-host", "echo",
    "out-host", "get-culture", "get-uiculture", "get-timezone",
    "get-executionpolicy", "get-module", "get-pssession",
}
_SAFE_PIPELINE = {
    "select-object", "select", "sort-object", "sort", "where-object",
    "where", "?", "measure-object", "measure", "format-table", "ft",
    "format-list", "fl", "format-wide", "fw", "out-string",
    "convertfrom-json", "convertfrom-csv", "convertto-json", "convertto-csv",
    "select-string", "sls", "get-unique", "group-object",
}
_RISKY_SYNTAX_RE = re.compile(
    r"(?<![<>=-])>{1,}|<(?![=-])|\$\(|`|"
    r"(?:^|[;\n])\s*\.\s+\S|(?:^|\s)&(?:\s|$)|\bInvoke-|[\s;]iex\b|"
    r"\bStart-Process\b|"
    r"\bcurl\b|\bwget\b",
    re.IGNORECASE)


def _split_segments(command: str) -> list[str]:
    """按换行、;、&&、|| 拆分命令，忽略引号内的分隔符。"""
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        two = command[i:i + 2]
        if ch == "\n" or ch == ";" or two in ("&&", "||"):
            segments.append("".join(buf))
            buf = []
            i += len(two) if two in ("&&", "||") else 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def _split_pipeline(segment: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in segment:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "|":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _tokens(stage: str) -> list[str]:
    found = re.findall(r'"([^"]*)"|\'([^\']*)\'|(\S+)', stage)
    return [next(x for x in groups if x != "") for groups in found
            if any(x != "" for x in groups)]


def _cmd_name(token: str) -> str:
    name = os.path.basename(token.strip().strip('"\'')).lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[:-len(ext)]
            break
    return name


def _program_is_readonly(name: str, rest: list[str]) -> tuple[bool, str]:
    low = [r.lower() for r in rest]
    if name == "rea":
        if not low:
            return True, ""
        if any(t in ("--help", "-h", "help", "--version", "--schema",
                     "--llms", "--llms-full") for t in low):
            return True, ""
        if low[0] in ("doctor", "capabilities"):
            return True, ""
        return False, "REA 分析或抓取命令可能写入文件或访问目标"
    if name in ("node", "nodejs"):
        if low and low[0] in ("--version", "-v", "--help", "-h"):
            return True, ""
        return False, "运行 node 可能执行脚本或修改文件"
    if name in ("python", "python3", "py"):
        if low and low[0] in ("--version", "-v", "-V", "--help", "-h"):
            return True, ""
        return False, "运行 python 可能执行脚本或修改文件"
    if name == "npm":
        if low and low[0] in ("--version", "-v", "ls", "list"):
            return True, ""
        return False, "npm 命令可能安装或修改文件"
    if name == "git":
        if not low:
            return False, "git 命令可能修改仓库"
        sub = low[0]
        if sub in ("status", "log", "diff", "show", "rev-parse",
                   "describe", "ls-files", "blame", "--version"):
            if any(t in ("--output", "-o") for t in low[1:]):
                return False, "git 命令带输出文件参数"
            return True, ""
        if sub == "remote" and all(t in ("-v", "--verbose") for t in low[1:]):
            return True, ""
        if sub == "branch" and all(
                t in ("-a", "-r", "-v", "-vv", "--list", "--show-current")
                for t in low[1:]):
            return True, ""
        if sub == "tag" and all(t in ("-l", "--list") for t in low[1:]):
            return True, ""
        return False, "git 命令可能修改仓库"
    return False, f"运行本机程序可能修改文件（{name}）"


_DELETE_NAMES = {"remove-item", "ri", "rm", "del", "erase", "rmdir", "rd"}


def parse_delete_target(command: str) -> str | None:
    """把简单的 Remove-Item/rmdir 等删除命令解析成唯一目标路径；解析不了返回 None。"""
    cmd = str(command or "").strip()
    if not cmd or _RISKY_SYNTAX_RE.search(cmd):
        return None
    segments = _split_segments(cmd)
    if len(segments) != 1:
        return None
    stages = _split_pipeline(segments[0])
    if len(stages) != 1:
        return None
    tokens = _tokens(stages[0])
    if not tokens or _cmd_name(tokens[0]) not in _DELETE_NAMES:
        return None
    paths: list[str] = []
    expect_path = False
    for tok in tokens[1:]:
        low = tok.lower()
        if low in ("-path", "-literalpath"):
            expect_path = True
            continue
        if low in ("-recurse", "-force", "-confirm:$false", "/s", "/q", "/f", "/a"):
            continue
        if low.startswith(("-", "/")):
            return None
        paths.append(tok)
        expect_path = False
    if expect_path or len(paths) != 1:
        return None
    return paths[0].strip('"')


def _uses_delete_command(command: str) -> bool:
    for segment in _split_segments(str(command or "")):
        for stage in _split_pipeline(segment):
            tokens = _tokens(stage)
            if tokens and _cmd_name(tokens[0]) in _DELETE_NAMES:
                return True
    return False


def _backup_root() -> str:
    desktop = os.path.join(_home_dir(), "Desktop")
    base = desktop if os.path.isdir(desktop) else _home_dir()
    return os.path.join(base, "灵犀删除备份")


def check_delete_path(path: str) -> tuple[str, str]:
    """校验删除目标：("ok", 绝对路径) 或 ("blocked", 原因)。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return "blocked", "缺少要删除的路径"
    if any(ch in raw for ch in "*?"):
        return "blocked", "不支持通配符，请给具体的文件或文件夹路径"
    target = _resolve_path(raw)
    low = target.lower()
    if os.path.dirname(target) == target:
        return "blocked", "不能删除磁盘根目录"
    for root in _protected_roots():
        if low == root or low.startswith(root + os.sep.lower()):
            return "blocked", "不能删除系统或程序目录"
    home = _home_dir()
    desktop = _default_dir()
    backup = _backup_root()
    for name, root in (("用户主目录", home), ("桌面", desktop),
                       ("备份目录", backup)):
        r = os.path.abspath(root).lower()
        if low == r or r.startswith(low + os.sep.lower()):
            return "blocked", f"不能删除{name}本身：{target}"
    b_low = os.path.abspath(backup).lower()
    if low.startswith(b_low + os.sep.lower()):
        return "blocked", "不能删除备份目录里的内容，请用户手动处理备份文件"
    if not os.path.exists(target):
        return "blocked", f"路径不存在：{target}"
    return "ok", target


def t_delete_path(path: str) -> str:
    """先备份到桌面「灵犀删除备份」，备份成功后再删除原文件/文件夹。"""
    action, detail = check_delete_path(path)
    if action != "ok":
        return f"未删除：{detail}"
    target = detail
    root = _backup_root()
    try:
        os.makedirs(root, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        return f"未删除：无法创建备份目录（{exc}）"
    base = os.path.basename(target.rstrip("\\/")) or "item"
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" .")[:50] or "item"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(root, f"{stamp}_{safe}")
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(root, f"{stamp}_{safe}_{n}")
        n += 1
    try:
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.copytree(target, dest, symlinks=True)
        else:
            shutil.copy2(target, dest)
    except Exception as exc:  # noqa: BLE001
        return (f"未删除：备份失败（{type(exc).__name__}: {str(exc)[:120]}），"
                f"原文件保持不动：{target}")
    try:
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
    except Exception as exc:  # noqa: BLE001
        return (f"已备份到 {dest}，但删除原文件失败（{type(exc).__name__}: "
                f"{str(exc)[:120]}）：{target}")
    return (f"已删除 {target}。删除前已备份到 {dest}；"
            "需要恢复时可从备份复制回来，确认无用后可手动删除备份。")


def classify_command(command: str) -> tuple[str, str]:
    """分类命令：(动作, 原因或目标)。

    动作：direct=只读直接执行；confirm=写操作或有风险，需界面允许；
    delete=简单删除命令，第二项是目标路径（走确认+备份删除）；
    delete_tool=复杂删除命令，需改用 delete_path 工具；blocked=直接拒绝。
    """
    cmd = str(command or "").strip()
    if not cmd:
        return "direct", ""
    low = cmd.lower()
    for bad in _BANNED_COMMAND_PARTS:
        if bad in low:
            return "blocked", f"命令包含破坏性操作（{bad.strip()}）"
    target = parse_delete_target(cmd)
    if target:
        return "delete", target
    if _uses_delete_command(cmd):
        return "delete_tool", "删除命令需改用 delete_path 工具并传入具体文件或文件夹路径"
    if _RISKY_SYNTAX_RE.search(cmd):
        return "confirm", "命令包含重定向、子表达式或外部调用"
    segments = _split_segments(cmd)
    if not segments:
        return "confirm", "空命令"
    for segment in segments:
        for idx, stage in enumerate(_split_pipeline(segment)):
            tokens = _tokens(stage)
            if not tokens:
                continue
            name = _cmd_name(tokens[0])
            rest = tokens[1:]
            if idx > 0:
                if name not in _SAFE_PIPELINE:
                    return "confirm", f"管道中使用了 {name}"
                continue
            if name in _SAFE_COMMANDS:
                continue
            ok, why = _program_is_readonly(name, rest)
            if not ok:
                return "confirm", why
    return "direct", ""


GENERAL_TOOL_HANDLERS = {
    "write_file": t_write_file,
    "read_file": t_read_file,
    "list_dir": t_list_dir,
    "search_files": t_search_files,
    "run_command": t_run_command,
}
