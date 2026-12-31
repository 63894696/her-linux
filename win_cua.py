"""Windows 本地电脑操作原语（从 12/17 Windows 版 voice_orchestrator 提取）。

供 voice_orchestrator 在 win32 平台的 CUA 执行层调用：找窗口、列窗口、
UIA 控件枚举、点击/输入/按键、截图窗口标题匹配。全部纯函数，
不依赖 orchestrator 的任何全局状态。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import tempfile
import time
from ctypes import wintypes

# win_cua 自用的 UIA 临时文件目录（用完即删），与编排器的 CUA_DIR 无关
CUA_DIR = os.path.join(tempfile.gettempdir(), "her_cua")

def _focus_window(substr: str) -> str:
    """按标题子串查找并前置窗口，返回实际标题。"""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    user32 = ctypes.windll.user32
    user32.SetProcessDPIAware()
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD,
                                         wintypes.BOOL]
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if substr.lower() in title.lower():
            found.append((hwnd, title))
            return False
        return True

    user32.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM]
    user32.EnumWindows(callback, 0)
    if not found:
        return ""
    hwnd, title = found[0]
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    env = dict(os.environ, CUA_WINDOW=title)
    script = ("$ws=New-Object -ComObject WScript.Shell;"
              "$ws.AppActivate($env:CUA_WINDOW) | Out-Null;"
              "Start-Sleep -Milliseconds 400")
    subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                    "-Command", script], capture_output=True, timeout=15, env=env)
    time.sleep(0.2)

    def foreground_title() -> str:
        h = user32.GetForegroundWindow()
        n = user32.GetWindowTextLengthW(h)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(h, buf, n + 1)
        return buf.value

    def activated() -> bool:
        return title.lower() in foreground_title().lower()

    deadline = time.time() + 1.5
    while time.time() < deadline:  # 等激活完成，避免抢前台延迟误判
        if activated():
            return title
        time.sleep(0.15)
    # 前台锁定时用 AttachThreadInput 再试一次
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None)
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    user32.AttachThreadInput(fg_tid, target_tid, True)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    user32.AttachThreadInput(fg_tid, target_tid, False)
    deadline = time.time() + 1.5
    while time.time() < deadline:
        if activated():
            return title
        time.sleep(0.15)
    raise RuntimeError(f"无法切换到窗口：{title}")


def _screen_click(x: int, y: int) -> None:
    import ctypes  # noqa: PLC0415

    user32 = ctypes.windll.user32
    user32.SetProcessDPIAware()
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    x = max(0, min(int(x), sw - 1))
    y = max(0, min(int(y), sh - 1))
    user32.SetCursorPos(x, y)
    time.sleep(0.1)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP


def _win32():
    """统一设置 user32 的 argtypes，避免 64 位句柄溢出。"""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    u = ctypes.windll.user32
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.IsWindowVisible.restype = wintypes.BOOL
    u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u.GetWindowTextLengthW.restype = ctypes.c_int
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.GetWindowRect.restype = wintypes.BOOL
    u.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM]
    u.EnumChildWindows.argtypes = [
        wintypes.HWND,
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM]
    u.GetMenu.argtypes = [wintypes.HWND]
    u.GetMenu.restype = ctypes.c_void_p
    u.GetMenuItemCount.argtypes = [ctypes.c_void_p]
    u.GetMenuItemCount.restype = ctypes.c_int
    u.GetMenuStringW.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                 wintypes.LPWSTR, ctypes.c_int, wintypes.UINT]
    u.GetMenuStringW.restype = ctypes.c_int
    u.GetSubMenu.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.GetSubMenu.restype = ctypes.c_void_p
    u.GetMenuItemID.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.GetMenuItemID.restype = wintypes.UINT
    u.GetMenuState.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    u.GetMenuState.restype = wintypes.UINT
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                               wintypes.WPARAM, wintypes.LPARAM]
    u.PostMessageW.restype = wintypes.BOOL
    return u, wintypes


def _find_window(substr: str) -> tuple[int, str]:
    """按标题子串找可见顶层窗口，返回 (hwnd, 实际标题)，不改变焦点。"""
    import ctypes  # noqa: PLC0415

    u, wt = _win32()
    found: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _lparam):
        if not u.IsWindowVisible(hwnd):
            return True
        length = u.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        u.GetWindowTextW(hwnd, buf, length + 1)
        if substr.lower() in buf.value.lower():
            found.append((hwnd, buf.value))
            return False
        return True

    u.EnumWindows(callback, 0)
    return found[0] if found else (0, "")


def _find_window_title(substr: str) -> str:
    return _find_window(substr)[1]


_WINUI_TYPES = ["Button", "MenuItem", "ListItem", "TabItem", "Hyperlink",
                "CheckBox", "RadioButton", "TreeItem", "Edit", "SplitButton",
                "ComboBox"]


def _uia_elements_once(title: str, name: str = "",
                       limit: int = 40) -> list[dict]:
    """用 Windows UI Automation 枚举窗口控件（按名称模糊过滤）。"""
    os.makedirs(CUA_DIR, exist_ok=True)
    out_path = os.path.join(CUA_DIR, f"uia_{int(time.time() * 1000)}.json")
    script = f"""$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root=[System.Windows.Automation.AutomationElement]::RootElement
$win=$null
$title=$env:CUA_TITLE
$nameCond=New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty,$title)
$win=$root.FindFirst([System.Windows.Automation.TreeScope]::Children,$nameCond)
if($null -eq $win){{
  $kids=$root.FindAll([System.Windows.Automation.TreeScope]::Children,[System.Windows.Automation.Condition]::TrueCondition)
  foreach($k in $kids){{ try{{ if($k.Current.Name -like "*$title*"){{ $win=$k; break }} }}catch{{}} }}
}}
if($null -eq $win){{ Set-Content -Path $env:CUA_OUT -Value '[]' -Encoding UTF8; exit 0 }}
$all=$win.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.Condition]::TrueCondition)
$want=@('{"','".join(_WINUI_TYPES)}')
$q=$env:CUA_NAME
$limit=[int]$env:CUA_LIMIT
$out=@()
$seen=@{{}}
foreach($el in $all){{
  if($out.Count -ge $limit){{ break }}
  try{{
    $c=$el.Current
    $ct=$c.ControlType.ProgrammaticName.Replace('ControlType.','')
    if($want -notcontains $ct){{ continue }}
    $n=$c.Name
    if([string]::IsNullOrWhiteSpace($n)){{ continue }}
    if($q -and $n.IndexOf($q,[System.StringComparison]::OrdinalIgnoreCase) -lt 0){{ continue }}
    $key="$ct|$n"
    if($seen.ContainsKey($key)){{ continue }}
    $r=$c.BoundingRectangle
    if($r.IsEmpty){{ continue }}
    $seen[$key]=1
    $out+=[pscustomobject]@{{name=$n;type=$ct;left=[int]$r.Left;top=[int]$r.Top;width=[int]$r.Width;height=[int]$r.Height;offscreen=[bool]$c.IsOffscreen;enabled=[bool]$c.IsEnabled}}
  }}catch{{ continue }}
}}
$out | ConvertTo-Json -Compress | Out-File -FilePath $env:CUA_OUT -Encoding utf8
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    env = dict(os.environ, CUA_TITLE=title, CUA_NAME=name,
               CUA_LIMIT=str(int(limit)), CUA_OUT=out_path)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden",
             "-EncodedCommand", encoded],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=45, env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("枚举窗口控件超时") from exc
    raw = ""
    try:
        with open(out_path, encoding="utf-8-sig") as fh:
            raw = fh.read()
    except OSError:
        raw = ""
    try:
        os.remove(out_path)
    except OSError:
        pass
    if not raw.strip():
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "枚举窗口控件失败")[-200:])
        return []
    data = json.loads(raw)
    if isinstance(data, dict):
        data = [data]
    return data


def _uia_elements(title: str, name: str = "", limit: int = 40) -> list[dict]:
    """带重试：窗口刚激活时无障碍树可能还没建好。"""
    tries = 3 if name else 1
    items: list[dict] = []
    for attempt in range(tries):
        items = _uia_elements_once(title, name, limit)
        if items or attempt == tries - 1:
            break
        time.sleep(0.4)
    return items


_CONTROL_TYPES = {"Button": "Button", "Edit": "Edit", "ComboBox": "ComboBox",
                  "ComboBoxEx32": "ComboBox"}
_MENU_CMD = 0x0111


def _uia_action(hwnd: int, name: str, action: str = "invoke") -> str:
    """对控件执行 UIA 动作（focus/invoke），返回 focused/invoked/no-*。"""
    script = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$h=[intptr][long]$env:CUA_HWND
$root=[System.Windows.Automation.AutomationElement]::FromHandle($h)
if($null -eq $root){ 'no-window'; exit 0 }
$cond=New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty,$env:CUA_NAME)
$el=$root.FindFirst([System.Windows.Automation.TreeScope]::Descendants,$cond)
if($null -eq $el){ 'no-element'; exit 0 }
if($env:CUA_ACTION -eq 'focus'){
  try{ $el.SetFocus(); 'focused'; exit 0 }catch{ 'no-focus'; exit 0 }
}
try{ $p=$el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern); $p.Invoke(); 'invoked'; exit 0 }catch{}
try{ $p=$el.GetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern); $p.DoDefaultAction(); 'legacy'; exit 0 }catch{}
try{ $p=$el.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern); $p.Select(); 'selected'; exit 0 }catch{}
'no-pattern'
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    env = dict(os.environ, CUA_HWND=str(int(hwnd)), CUA_NAME=name,
               CUA_ACTION=action)
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden",
             "-EncodedCommand", encoded],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30, env=env)
    except subprocess.TimeoutExpired:
        return "timeout"
    lines = (out.stdout or "").strip().splitlines()
    return lines[-1] if lines else ""


def _win32_children(hwnd: int, name: str = "",
                    include_empty_edit: bool = False) -> list[dict]:
    """枚举经典 Win32 子控件（按钮/输入框/下拉框），按名称过滤。"""
    import ctypes  # noqa: PLC0415

    u, wt = _win32()
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def text(h) -> str:
        n = u.GetWindowTextLengthW(h)
        b = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(h, b, n + 1)
        return b.value

    def cname(h) -> str:
        b = ctypes.create_unicode_buffer(128)
        u.GetClassNameW(h, b, 128)
        return b.value

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(h, _lparam):
        try:
            if not u.IsWindowVisible(h):
                return True
            cls = cname(h)
            if cls not in _CONTROL_TYPES:
                return True
            t = text(h).strip()
            if _CONTROL_TYPES[cls] == "Edit":
                if not t and not include_empty_edit:
                    return True
                label = "编辑框"
            elif not t:
                return True
            else:
                label = t
            if name and name.lower() not in label.lower():
                return True
            r = wt.RECT()
            u.GetWindowRect(h, ctypes.byref(r))
            if r.left <= -30000 or r.right <= r.left:
                return True
            key = (_CONTROL_TYPES[cls], label)
            if key in seen:
                return True
            seen.add(key)
            out.append({"kind": "win32", "type": _CONTROL_TYPES[cls], "name": label,
                        "alias": "Edit" if label == "编辑框" else "",
                        "left": r.left, "top": r.top,
                        "width": r.right - r.left,
                        "height": r.bottom - r.top,
                        "offscreen": False, "enabled": True})
        except Exception:  # noqa: BLE001
            pass
        return True

    u.EnumChildWindows(hwnd, callback, 0)
    return out


def _clean_menu(text: str) -> str:
    text = text.split("\t")[0].replace("&", "")
    return re.sub(r"\([^)]*\)", "", text).strip()


def _menu_mnemonic(raw: str) -> str:
    m = re.search(r"\(&([A-Za-z0-9])\)", raw)
    return m.group(1).lower() if m else ""


def _win32_menus(hwnd: int, name: str = "") -> list[dict]:
    """枚举窗口菜单（含子菜单），叶子项带 WM_COMMAND 命令 id。"""
    import ctypes  # noqa: PLC0415

    u, _wt = _win32()
    out: list[dict] = []
    hmenu = u.GetMenu(hwnd)
    if not hmenu:
        return out

    def walk(menu, prefix: str) -> None:
        count = u.GetMenuItemCount(menu)
        if count <= 0:
            return
        for i in range(count):
            buf = ctypes.create_unicode_buffer(256)
            u.GetMenuStringW(menu, i, buf, 256, 0x400)  # MF_BYPOSITION
            raw = buf.value
            clean = _clean_menu(raw)
            if not clean:
                continue
            state = u.GetMenuState(menu, i, 0x400)
            enabled = not (state & 0x3) if state else True
            sub = u.GetSubMenu(menu, i)
            if sub:
                if not name or name.lower() in clean.lower():
                    out.append({"kind": "menu", "type": "MenuItem",
                                "name": clean, "path": prefix + clean,
                                "id": None, "mnemonic": _menu_mnemonic(raw),
                                "left": 0, "top": 0, "width": 0, "height": 0,
                                "offscreen": False, "enabled": enabled})
                walk(sub, prefix + clean + " / ")
                continue
            item_id = u.GetMenuItemID(menu, i)
            if item_id in (0, 0xFFFFFFFF):
                continue
            if name and name.lower() not in clean.lower():
                continue
            out.append({"kind": "menu", "type": "MenuItem", "name": clean,
                        "path": prefix + clean, "id": int(item_id),
                        "mnemonic": "", "left": 0, "top": 0, "width": 0,
                        "height": 0, "offscreen": False, "enabled": enabled})

    walk(hmenu, "")
    return out


def _elements(title: str, name: str = "", limit: int = 40) -> list[dict]:
    """UIA（现代应用）+ Win32（经典菜单/子控件）合并枚举。"""
    items: list[dict] = []
    try:
        items += [dict(i, kind="uia") for i in _uia_elements(title, name, limit)]
    except Exception:  # noqa: BLE001
        pass
    hwnd, _actual = _find_window(title)
    if hwnd:
        items += _win32_menus(hwnd, name)
        items += _win32_children(hwnd, name)
    out: list[dict] = []
    seen: set[tuple] = set()
    for it in items:
        key = (it.get("kind"), it.get("type"), it.get("name"), it.get("path"))
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _send_keys(keys: str, window: str = "") -> None:
    script = ""
    if window:
        script += ("$ws=New-Object -ComObject WScript.Shell;"
                   "$ws.AppActivate($env:CUA_WINDOW) | Out-Null;"
                   "Start-Sleep -Milliseconds 300;")
    script += ("Add-Type -AssemblyName System.Windows.Forms;"
               "[System.Windows.Forms.SendKeys]::SendWait($env:CUA_KEYS)")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                    "-EncodedCommand", encoded],
                   capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=20,
                   env=dict(os.environ, CUA_KEYS=keys, CUA_WINDOW=window))


def _send_alt(letter: str) -> None:
    _send_keys("%" + letter)


def _best_match(items: list[dict], query: str) -> dict:
    q = query.strip().lower()

    def score(it: dict) -> tuple:
        names = [str(it.get("name") or "").strip().lower(),
                 str(it.get("alias") or "").strip().lower()]
        names = [n for n in names if n]
        if q in names:
            rank = 0
        elif any(n.startswith(q) for n in names):
            rank = 1
        elif any(q in n for n in names):
            rank = 2
        else:
            rank = 3
        kind_rank = {"menu": 0, "uia": 1, "win32": 2}.get(it.get("kind"), 9)
        return (rank, kind_rank)

    return sorted(items, key=score)[0]


def _invoke_menu(pick: dict, actual: str, already_focused: bool,
                 hwnd: int) -> str:
    if actual and not already_focused:
        _focus_window(actual)
    item_id = pick.get("id")
    if item_id is None:
        mnemonic = str(pick.get("mnemonic") or "")
        if not mnemonic:
            raise RuntimeError(f"这个菜单需要先展开：{pick.get('name')}")
        _send_alt(mnemonic)
        return f"MenuItem {pick.get('name')}（已展开菜单）"
    u, _wt = _win32()
    if not u.PostMessageW(hwnd, _MENU_CMD, int(item_id), 0):
        raise RuntimeError(f"发送菜单命令失败：{pick.get('name')}")
    time.sleep(0.2)
    return f"MenuItem {pick.get('name')}"


def _click_control(window: str, element: str,
                   already_focused: bool = False) -> str:
    """按控件名点击：菜单项发命令，按钮/链接点中心，无需坐标。"""
    hwnd, actual = _find_window(window) if window else (0, "")
    if window and not hwnd:
        raise RuntimeError(f"没找到窗口：{window}")
    items: list[dict] = []
    try:
        items += [dict(i, kind="uia")
                  for i in _uia_elements(actual, element, 200)]
    except Exception:  # noqa: BLE001
        pass
    if hwnd:
        items += _win32_menus(hwnd, element)
        items += _win32_children(hwnd, element)
    if not items:
        raise RuntimeError(f"窗口里没找到控件：{element}"
                           "（可先用 computer_ui 查看可用控件）")
    pick = _best_match(items, element)
    if pick.get("enabled") is False:
        raise RuntimeError(f"控件不可用：{pick.get('name')}")
    if pick.get("kind") == "menu":
        return _invoke_menu(pick, actual, already_focused, hwnd)
    if actual and not already_focused:
        _focus_window(actual)
    left = int(pick.get("left") or 0)
    top = int(pick.get("top") or 0)
    width = int(pick.get("width") or 0)
    height = int(pick.get("height") or 0)
    if pick.get("kind") == "win32" and (width <= 0 or height <= 0):
        fresh = [i for i in _win32_children(hwnd, pick.get("name") or "")
                 if i.get("name") == pick.get("name")]
        if not fresh:
            raise RuntimeError(f"控件当前不可见：{pick.get('name')}")
        left, top = fresh[0]["left"], fresh[0]["top"]
        width, height = fresh[0]["width"], fresh[0]["height"]
    if width <= 0 or height <= 0 or left <= -30000:
        if pick.get("kind") == "uia":
            act = _uia_action(hwnd, pick.get("name") or element, "invoke")
            if act in ("invoked", "legacy", "selected"):
                return f"{pick.get('type', '控件')} {pick.get('name', element)}"
            raise RuntimeError(f"控件无法定位：{pick.get('name')}"
                               f"（{act or 'no-pattern'}）")
        raise RuntimeError(f"控件没有可点击区域：{pick.get('name')}")
    _screen_click(left + width // 2, top + height // 2)
    return f"{pick.get('type', '控件')} {pick.get('name', element)}"


def _type_into_control(window: str, element: str, text: str,
                       replace: bool = False,
                       already_focused: bool = False) -> str:
    """按控件名定位输入框，聚焦后粘贴文字。"""
    hwnd, actual = _find_window(window) if window else (0, "")
    if window and not hwnd:
        raise RuntimeError(f"没找到窗口：{window}")
    if actual and not already_focused:
        _focus_window(actual)
    items: list[dict] = []
    try:
        items += [dict(i, kind="uia")
                  for i in _uia_elements(actual, element, 200)
                  if str(i.get("type")) in ("Edit", "ComboBox")]
    except Exception:  # noqa: BLE001
        pass
    if hwnd:
        items += [i for i in _win32_children(hwnd, element,
                                             include_empty_edit=True)
                  if str(i.get("type")) in ("Edit", "ComboBox")]
    if not items:
        raise RuntimeError(f"窗口里没找到输入框：{element}"
                           "（可先用 computer_ui 查看可用控件）")
    pick = _best_match(items, element)
    if pick.get("enabled") is False:
        raise RuntimeError(f"输入框不可用：{pick.get('name')}")
    left = int(pick.get("left") or 0)
    top = int(pick.get("top") or 0)
    width = int(pick.get("width") or 0)
    height = int(pick.get("height") or 0)
    if pick.get("kind") == "win32" and (width <= 0 or height <= 0):
        fresh = [i for i in _win32_children(hwnd, pick.get("name") or "",
                                            include_empty_edit=True)
                 if i.get("name") == pick.get("name")]
        if not fresh:
            raise RuntimeError(f"输入框当前不可见：{pick.get('name')}")
        left, top = fresh[0]["left"], fresh[0]["top"]
        width, height = fresh[0]["width"], fresh[0]["height"]
    if pick.get("kind") == "uia":
        act = _uia_action(hwnd, pick.get("name") or element, "focus")
        if act != "focused":
            if left > -30000 and width > 0 and height > 0:
                _screen_click(left + width // 2, top + height // 2)
            else:
                raise RuntimeError(f"输入框无法聚焦：{pick.get('name')}"
                                   f"（{act or 'no-focus'}）")
    else:
        if width <= 0 or height <= 0 or left <= -30000:
            raise RuntimeError(f"输入框没有可点击区域：{pick.get('name')}")
        _screen_click(left + width // 2, top + height // 2)
    time.sleep(0.25)
    if replace:
        _send_keys("^a")
        time.sleep(0.1)
    _type_text(text)
    return f"{pick.get('type', '控件')} {pick.get('name', element)}"


def _type_text(text: str, window: str = "") -> None:
    """同一隐藏 PowerShell 内完成聚焦 + 剪贴板粘贴，支持中文。"""
    script = ""
    if window:
        script += ("$ws=New-Object -ComObject WScript.Shell;"
                   "$ws.AppActivate($env:CUA_WINDOW) | Out-Null;"
                   "Start-Sleep -Milliseconds 500;")
    script += (
        "$prev=Get-Clipboard -Raw -ErrorAction SilentlyContinue;"
        "Set-Clipboard -Value $env:CUA_TEXT;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Start-Sleep -Milliseconds 80;"
        "[System.Windows.Forms.SendKeys]::SendWait('^v');"
        "Start-Sleep -Milliseconds 150;"
        "if($null -ne $prev){Set-Clipboard -Value $prev}"
        "else{Set-Clipboard -Value ''}")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    env = dict(os.environ, CUA_TEXT=text, CUA_WINDOW=window)
    out = subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden",
         "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30, env=env)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "输入失败")[-200:])


def list_windows(limit: int = 60) -> list[dict]:
    """列出可见顶层窗口（含几何信息），按面积从大到小。"""
    u, wt = _win32()
    items: list[dict] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _lparam):
        if not u.IsWindowVisible(hwnd):
            return True
        length = u.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        u.GetWindowTextW(hwnd, buf, length + 1)
        r = wt.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(r)):
            return True
        w, h = r.right - r.left, r.bottom - r.top
        if w < 40 or h < 40 or r.left <= -30000:
            return True
        items.append({"id": str(hwnd), "title": buf.value,
                      "x": r.left, "y": r.top, "width": w, "height": h,
                      "area": w * h})
        return True

    u.EnumWindows(callback, 0)
    items.sort(key=lambda it: it["area"], reverse=True)
    return items[:limit]


def maximize_window(substr: str) -> bool:
    """按标题子串最大化窗口，返回是否找到并执行。"""
    u, _wt = _win32()
    hwnd, _title = _find_window(substr)
    if not hwnd:
        return False
    u.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
    return True


def window_rect(substr: str) -> tuple[int, int, int, int] | None:
    """按标题子串返回窗口 (x, y, w, h)，找不到返回 None。"""
    u, wt = _win32()
    hwnd, _title = _find_window(substr)
    if not hwnd:
        return None
    r = wt.RECT()
    if not u.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


_KEY_NAMES = {
    "return": "{ENTER}", "enter": "{ENTER}", "escape": "{ESC}",
    "esc": "{ESC}", "backspace": "{BS}", "bs": "{BS}",
    "tab": "{TAB}", "delete": "{DEL}", "del": "{DEL}",
    "home": "{HOME}", "end": "{END}", "pageup": "{PGUP}",
    "pagedown": "{PGDN}", "pgup": "{PGUP}", "pgdn": "{PGDN}",
    "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}",
    "space": " ", "insert": "{INS}", "ins": "{INS}",
}


def _translate_key(name: str) -> str:
    """xdotool 风格键名转 SendKeys 序列（ctrl+a → ^a、Return → {ENTER}）。"""
    parts = [p for p in str(name or "").lower().split("+") if p]
    if not parts:
        raise ValueError(f"按键格式不合法：{name}")
    mods = ""
    while len(parts) > 1:
        p = parts.pop(0)
        if p in ("ctrl", "control"):
            mods += "^"
        elif p == "alt":
            mods += "%"
        elif p == "shift":
            mods += "+"
        elif p in ("win", "super", "meta"):
            raise ValueError("Windows 不支持 win/super 组合键")
        else:
            raise ValueError(f"未知修饰键：{p}")
    key = parts[0]
    m = re.fullmatch(r"f(\d{1,2})", key)
    if m:
        body = f"{{F{int(m.group(1))}}}"
    elif key in _KEY_NAMES:
        body = _KEY_NAMES[key]
    elif re.fullmatch(r"[a-z0-9_\-]", key):
        body = key
    else:
        raise ValueError(f"未知按键：{key}")
    return mods + body


def send_key(key: str, window: str = "", repeat: int = 1) -> None:
    """按键（支持 ctrl+a 等 xdotool 风格组合键），可重复。"""
    seq = _translate_key(key)
    for _ in range(max(1, min(int(repeat or 1), 10))):
        _send_keys(seq, window)


