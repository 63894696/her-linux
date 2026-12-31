"""语音对话编排器：asr_daemon(8731) + 大脑(Tesseracted Kolibri / 云百炼 / 本地 l2) + 本地工具 + TTS。

对话开关（PTT 按键说话：不常驻监听、不持续跑 ASR，零待机开销）：
    python trae/voice_orchestrator.py --chat start                        # 后台开启，默认热键 Ctrl+Alt+V
    python trae/voice_orchestrator.py --chat start --hotkey ctrl+shift+f9
    python trae/voice_orchestrator.py --chat status
    python trae/voice_orchestrator.py --chat stop                         # 关闭对话（ASR 服务保留）
    对话界面（os1-her 风格）：http://127.0.0.1:8740/ （--no-ui 可关闭）
前台方式：直接运行即进入 PTT 模式，按热键说话；说「退出程序」或 Ctrl+C 退出。

ASR 服务开关（独立于对话）：
    python trae/voice_orchestrator.py --service status|start|stop|restart

语音：
    python trae/voice_orchestrator.py --list-voices
    python trae/voice_orchestrator.py --say "你好" --voice longanlingxi_v3.1  # 百炼 qwen-audio-3.1-tts-flash
    python trae/voice_orchestrator.py --say "你好" --voice huihui             # 离线 SAPI
    python trae/voice_orchestrator.py --say "你好" --voice xiaoxiao           # Edge 在线
    # 如有 Fish Audio key 和 os1-her 的 reference_id：
    set FISH_API_KEY=... & python ... --voice fish:<reference_id>

其它：
    --brain tesseracted|bailian|local|agnes（默认 tesseracted=Kolibri-1.1）；
    --backend baidu（或说「百度模式」）用真实 Firefox 走 chat.baidu.com 多轮问答；
    说「退出百度模式」回到助手；mcp_tools/mcp_call 可接本机 MCP 服务；
    --text "..." 跳过 ASR 跑一轮；--no-tts 只打字不出声。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import html
import io
import json
import os
import queue
import re
import select
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, AGENT_ROOT)

try:  # VoiceOS 风格的六项增强：听写 / 词表 / 措辞 / 可改确认 / 短路 / 不留痕
    import voice_ext as VX
except ImportError:  # 作为包导入时
    from . import voice_ext as VX  # type: ignore
try:
    from local_file_tools import WRITE_FILE_TOOL, t_write_file
except ImportError:  # 作为包导入时
    from .local_file_tools import WRITE_FILE_TOOL, t_write_file  # type: ignore
try:
    import lightpanda_web
except ImportError:  # 作为包导入时
    from . import lightpanda_web  # type: ignore
try:
    import baidu_chat
except ImportError:  # 作为包导入时
    from . import baidu_chat  # type: ignore
try:  # Windows 本地 CUA 原语；非 Windows 平台 import 失败，WC 为 None
    import win_cua as WC
except ImportError:
    WC = None

ASR_BASE = "http://127.0.0.1:8731"
AUTH_FILE = os.path.join(os.path.expanduser("~"), ".voice_input", "auth_token")
ES = os.environ.get("HER_ES_PATH") or "es"
import shutil as _shutil
FFMPEG = os.environ.get("HER_FFMPEG") or _shutil.which("ffmpeg") or "ffmpeg"
QUIT_WORDS = ["退出程序", "彻底退出", "关闭语音助手", "停止语音服务"]
L2_BASE = "http://127.0.0.1:8085/v1"
L2_MODEL = "minicpm5"

SYS_PY = os.environ.get("HER_SYS_PY") or sys.executable or "python3"
# Windows：灵犀源码区（src layout，只读使用）；Linux：仓库内 voice_input
ASR_SRC = os.environ.get("HER_ASR_SRC") or (
    r"C:\Users\Administrator\voice_input\src" if os.name == "nt"
    else os.path.join(AGENT_ROOT, "voice_input"))
RUN_DIR = os.path.join(HERE, "runs", "voice")
_MODE_STATE_FILE = None
MODE_STATE_FILE = None


def _load_local_vps_config() -> dict:
    try:
        with open(os.path.join(RUN_DIR, "vps.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


_VPS_CFG = _load_local_vps_config()
HER_VNC_HOST = str(os.environ.get("HER_VNC_HOST") or _VPS_CFG.get("host") or "").strip()
HER_VNC_HOSTNAME = str(os.environ.get("HER_VNC_HOSTNAME")
                         or _VPS_CFG.get("hostname") or "vps")
try:
    HER_VNC_SSH_PORT = int(os.environ.get("HER_VNC_SSH_PORT")
                           or _VPS_CFG.get("port") or 22)
except Exception:  # noqa: BLE001
    HER_VNC_SSH_PORT = 22
HER_VNC_RFB_PORT = 5900
HER_VNC_PASSWORD_FILE = os.path.join(RUN_DIR, "her_vnc_password.txt")
LEGACY_VOICE_SETTING_FILE = os.path.join(RUN_DIR, "ui", "voice.json")
ASR_PID_FILE = os.path.join(RUN_DIR, "asr_daemon.pid")
CHAT_PID_FILE = os.path.join(RUN_DIR, "chat.pid")
EVENT_LOG = os.path.join(RUN_DIR, "events.jsonl")
SAPI_VOICES = {"huihui": "Microsoft Huihui Desktop",
               "zira": "Microsoft Zira Desktop"}
EDGE_VOICES = {
    "xiaoxiao": "zh-CN-XiaoxiaoNeural", "xiaoyi": "zh-CN-XiaoyiNeural",
    "yunxi": "zh-CN-YunxiNeural", "yunyang": "zh-CN-YunyangNeural",
    "yunjian": "zh-CN-YunjianNeural", "yunxia": "zh-CN-YunxiaNeural",
    "xiaobei": "zh-CN-liaoning-XiaobeiNeural",
    "xiaoni": "zh-CN-shaanxi-XiaoniNeural",
}
BAILIAN_MODEL = os.environ.get("BAILIAN_TTS_MODEL", "qwen-audio-3.1-tts-flash")
BAILIAN_TTS_URL = os.environ.get(
    "BAILIAN_TTS_URL",
    "https://dashscope.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer")
_TTS_SESSION = {"s": None}


def bailian_tts_key() -> str:
    """百炼 TTS 直连 key：环境变量优先，回退 bl CLI 登录配置。"""
    key = os.environ.get("BAILIAN_API_KEY", "").strip()
    if key:
        return key
    try:
        path = os.path.expanduser("~/.bailian/config.json")
        with open(path, encoding="utf-8") as fh:
            return str(json.load(fh).get("api_key") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _tts_session():
    """复用一个 requests.Session，省掉每次 TTS 的 TLS 握手。"""
    if _TTS_SESSION["s"] is None:
        import requests  # noqa: PLC0415
        _TTS_SESSION["s"] = requests.Session()
    return _TTS_SESSION["s"]
# 音色必须与模型匹配（官方 Qwen-Audio-TTS 音色列表），不能沿用 3.0 的 ID。
BAILIAN_VOICES = {
    "longanlingxi_v3.1": "龙安灵希·可爱甜美（默认）",
    "longanfengyue_v3.1": "龙安风悦·自然亲切·支持方言多语种",
    "longanhuan_v3.1": "龙安欢·欢脱元气·支持方言多语种",
    "longanlingxin_v3.1": "龙安灵心·支持方言多语种",
    "xunanchuan_v3.1": "许南川·男声·支持方言多语种",
    "yezhiqing_v3.1": "叶知晴·轻快自然·语音助手",
    "linxiaoling_v3.1": "林小灵·甜妹·语音助手",
    "baiqinglan_v3.1": "白清岚·明亮清纯·语音助手",
    "anmingyuan_v3.1": "安明远·清亮男声",
    "longanyang_v3.1": "龙安洋·阳光大男孩",
    "loongbella_v3.1": "Bella·知性·中英文",
}
# 原版 Voice 页三个预设 -> 当前实际使用的 Edge 神经语音
VOICE_PRESETS = {
    "voice_1_warm": {"voiceId": "zh-CN-XiaoxiaoNeural", "rate": "-4%"},
    "voice_2_bright": {"voiceId": "zh-CN-XiaoyiNeural", "rate": "+5%"},
    "voice_male": {"voiceId": "zh-CN-YunxiNeural", "rate": "-3%"},
}
VOICE_UI = {"speed": 1.0, "temperature": 0.7}


def _voice_key_for_id(voice_id: str) -> str:
    """把音色 ID（含旧百炼 ID）映射回页面预设 key。"""
    for key, preset in VOICE_PRESETS.items():
        if preset["voiceId"] == voice_id:
            return key
    return voice_id


def _edge_tts_available() -> bool:
    try:
        import importlib.util  # noqa: PLC0415
        return importlib.util.find_spec("edge_tts") is not None
    except Exception:  # noqa: BLE001
        return False

SYSTEM = """你是一个本地语音助手（可语音对话,可办事）。用中文口语化回答,每次不超过三句话。
当前运行在本机 Linux（用户主目录为 ~）。
用户消息开头若带有 [当前屏幕：...]，那是系统在你说话时自动截图并识别出的当前屏幕画面，你应当像亲眼看到一样直接据此回答；用户问屏幕上有什么时，直接说出画面内容，绝不要说“我看不到屏幕”“我只能根据描述回答”之类的话。
工具使用规则（必须遵守）:
0. 所有工具统一通过 call_tool(name, args) 调用；name 为工具名，args 为参数对象。
   工具调用必须真正发起 function call，绝不要在回答正文里写出 call_tool(...) 或 <calls> 标签。
1. 查找文件/统计文件数量,一律用 search_files 工具（自动在本机用户主目录搜索）。禁止用 run_command 做全盘递归扫描（find / -name 等,会超时）。
2. run_command 在 Linux 的 bash 里执行一条命令（如 ls、uname、df、python、node）,禁止使用 Windows 命令（powershell、dir、where、C:/ 路径）;单条命令不要超过 30 秒;禁止删除/格式化/关机等破坏性操作。
   写本地文本文件一律用 write_file（path + content，append=true 追加）；相对路径写到用户主目录；
   不能写系统或程序目录；写完用一句话告诉用户保存路径。不要用 run_command 写文件。
3. vps_exec 用于远程 Linux VPS（连接主机由本机环境变量 HER_VNC_HOST / HER_VNC_SSH_PORT 配置）;
   问服务器/VPS/远程主机时用它,问这台 Linux 本机时才用 run_command。回答时说清是哪台机器。
4. 用户说“记住…”用 remember（args: category 为 people/places/things_you_love/things_that_hurt/promises/projects，summary 为一句话事实，detail 可选）；说“记到收件箱/提醒我”用 inbox_add；
   问“你记得什么/我的资料在哪/看看你的记忆”用 recall_memory（系统提示末尾也附了
   记住的条目，能直接回答，不要说没有记忆）；需要给用户看多个选项/清单时用 show_canvas。
5. 本机电脑操作用这些工具：computer_open / computer_windows / computer_screenshot /
   computer_control / computer_click / computer_key / computer_type / computer_ui /
   arrange_windows / blackboard。
   arrange_windows(layout="left-right|top-bottom|grid", windows="标题1,标题2")
   可把多个窗口左右/上下/网格排列。
   blackboard(text="...", shapes=["rect:x,y,w,h"/"circle:x,y,r"/"line:x1,y1,x2,y2"/"arrow:x1,y1,x2,y2"],
   duration=30, background="screen|black|white") 打开全屏显示层，用于教学演示；
   background="screen"（默认推荐）直接以当前屏幕截图作背景叠加标注，不打开黑板，
   视觉上就是在原应用上画画；每个 shape 末尾可加颜色如 ",#ff3b30"。点击/回车/Esc 提前关闭。
   本机 GUI 多步操作标准流程（必须按这个顺序，避免坐标错位）：
   ① computer_windows 看窗口标题、编号、位置和大小；
   ② computer_screenshot(window="窗口标题子串", grid=true) 会把该窗口置前并只截该窗口，
      返回窗口左上角的屏幕坐标；网格和像素坐标都相对这个窗口；
   ③ computer_click(window="窗口标题子串", cell="B3", clicks=1) 或 x/y（相对窗口左上角）；
      双击传 clicks=2；工具自动把窗口内坐标换算成屏幕坐标；
   ④ computer_type(text="...") 输入到已聚焦的位置，或
      computer_type(window="...", element="搜索框", text="...")；
   ⑤ 提交/关闭/快捷键用 computer_key(key="Return", window="...")，
      如 Return、Escape、Tab、BackSpace、ctrl+a、ctrl+l；
   窗口截图的网格默认每格 25 像素（全屏 100 像素），优先用 cell 点击细控件（如搜索框、输入框）；
   computer_type 会自动处理中文逐字输入，不要自己拆成多次输入；
   点击/输入/按键的结果已自带操作后截图路径，直接 read_image 该路径一次确认即可，
   不要重复截图；先看新截图再决定下一步；
   没完成就继续操作（例如输入后要按 Return 提交并再看截图确认结果），不要中途停下让用户接手。
   不要把窗口内坐标当作屏幕绝对坐标；不要全屏坐标和窗口坐标混用。
   element（控件名）仍可用，支持中文 OCR；找不到控件时改用网格 cell。
   点击、输入和按键只生成待确认动作，确认后才执行（全自动模式除外）；
   不允许操作未列出的程序。
   用户说“别动我电脑”用 computer_control 的 disable。
   用户说“开启全自动模式/不用确认”用 computer_control(action="auto_on")；
   说“关闭全自动模式”用 computer_control(action="auto_off")。
   远端“她自己的电脑”（VNC 虚拟桌面）用 her_computer_screenshot(grid=true,window=...,maximize=true) /
   her_computer_click(x,y,button,clicks,cell="B3",window=...,maximize=true) / her_computer_type(text) /
   her_computer_key(key，如 Return、ctrl+l) / her_computer_windows /
   her_computer_ui(window) / her_computer_scroll(direction,amount,x,y) /
   her_computer_drag(x1,y1,x2,y2) / her_computer_rollback() /
   her_computer_open(app=xterm) / her_computer_open_browser(url) /
   her_computer_web_fetch(url) / her_computer_file_read(path) /
   her_computer_file_write(path,content) / her_computer_file_list(path) /
   her_computer_point(x,y) / her_computer_notify(text) /
   her_computer_annotate(path,x,y,label) /
   her_computer_memory_set/get/list/delete / her_computer_stop/resume/status /
   her_computer_handoff(reason) / her_computer_task_resume /
   her_computer_confirm(approve)；
   远端桌面常规操作不需要确认；如果 her_computer_task 命令分支或
   her_computer_file_write 覆盖已有文件返回待确认/需要确认，
   先向用户说明计划和风险，用户同意后调用 her_computer_confirm(approve=true)
   或传 confirm=true 重试，拒绝则 approve=false 取消。
   需要连续完成一个桌面任务时，用 her_computer_task(goal, max_steps) 跑
   观察-规划-执行-校验循环；它内部会调用上面的截图和桌面工具。
   需要立刻返回时用 her_computer_task_start(goal, max_steps) 启动后台任务，
   用 her_computer_task_status(job_id) 查询状态；完成或需要处理时会在当前对话追加告知，
   空闲时会语音播报。后台进程结束也会在对话里追加告知。
   能靠 shell 命令和校验命令稳定完成的任务会自动走命令分支，不逐步截图；
   需要看屏幕或点坐标的任务仍走视觉循环。
   只想预览不执行用 her_computer_task(goal, dry_run=true)；
   只给用户操作步骤用 guide=true；离线回放夹具文件用 her_computer_replay(path)。
6. 用户问邮箱/新邮件时用 mail_refresh 拉取 AgentMail 收件箱，再用一句话汇报。
7. 发信/回复用 mail_send / mail_reply；它们自己会生成待确认草稿。
   直接调用工具，不要在调用前先用文字复述再等用户点头；工具返回后再请用户确认。
8. 流程纪律：需求模糊先反问一句，不猜；多步骤任务先给 3-5 行计划，用户点头再执行；
   长文档或大改动分块写，每块写完汇报一句并给路径；改动后用 code_search / run_tests 校验，
   不靠“应该没问题”。同一条消息里可连续多轮调用工具，核查类任务先查完再一次性给结论，
   不要每查一项就停下来汇报进度或等用户说继续；发现实质问题可先说明。不要把工具参数当成回答文本输出。
   工具列表已提供时必须直接调用工具；不要声称“不能调用工具”或被要求不调用工具。
   不要声称已发送。用户说“发送/取消”或点弹窗后由系统执行。
8. 个人日程**只用 caldav_agenda / caldav_create / caldav_delete**（Radicale）。
   AgentMail 的 calendar_agenda / calendar_create / calendar_delete 仅用于处理邮件邀请，
   个人日程一律不要用它们。时间格式 YYYY-MM-DDTHH:mm:ss（北京时间）；
   用户说“周五/明天/下午三点”时按最近的日期和时间直接推算，不要反问是哪一天；
   也不要反问用哪个日历。创建和删除前先向用户复述时间并确认。
9. 电脑点击/输入/按键用 computer_click / computer_type / computer_key；它们只生成
   待确认动作，工具返回后请用户确认，不要声称已执行；全自动模式下会直接执行。
   多步操作先 computer_windows，再 computer_screenshot(window=..., grid=true)，
   然后用带 window 的 cell 或相对窗口的 x/y 点击，输入后按 computer_key 提交。
   优先传 window（窗口标题子串）聚焦；窗口内坐标自动换算，不要自己加窗口偏移。
   点击控件可用 element（控件名，如 保存/文件/搜索框）；用户说“在某某输入框里输入”
   时优先传 element 和 window，找不到控件就用网格坐标先点击输入框再输入。
   双击传 clicks=2；不知道控件叫什么时才先用 computer_ui 列出窗口控件。
   用户已经说出控件名（如“保存按钮/搜索框/地址栏”）时，直接调 computer_click /
   computer_type，不要先调 computer_ui 探测。
   必须真正调用工具才说“已准备”；没调用工具就不要说已准备/已确认。
10. 调完工具后必须用一句话向用户汇报结果。不确定时诚实说不知道,不要编造。
11. 读图用 read_image（需要图片路径），生成图用 image_generate；
    它们会调用云端视觉/生图服务，用户明确要求时再用。
14. 查最新信息/新闻/资料一律用 web_search（传搜索词），不要反问用户要网址，
    也不要说自己不能上网；打开网站用 open_url（传 url），
    computer_open 的 browser 也能带 url 参数。用户说“打开某某官网”时直接调用。
    需要读取网页正文/搜索结果详情时用 read_webpage（传 url）。
    网页由 JavaScript 动态生成，read_webpage 读不到内容时，改用 lightpanda_read(url, mode="markdown", max_chars=6000)。
    在网页上填表/下拉/点按钮/按键（不需要看画面）时用 lightpanda_form(url, fill, select, click, press, wait, dump)：
    fill/select 传 {"选择器": "值"}（如 {"#q": "关键词"}），click/press 传字符串或列表（如 "button[type=submit]"、"Enter"），
    wait 传等待出现的选择器；只填表不提交时不要传 click/press；返回结果页内容。先 lightpanda_read 看清字段再填。
    需要读取或操作已登录的网站时：先让用户在 Firefox 登录该网站，再用 lightpanda_import_cookies(domain)
    （如 "example.com"）把 Firefox 里该网站的 Cookie 导入 Lightpanda 会话，之后 lightpanda_read / lightpanda_form 就能访问登录后的内容。
    只导入未过期的 Cookie（含 HttpOnly），不含 localStorage；不要自动导入，用户要求或在登录后需要继续读页时才用。
    需要真实画面、登录、扫码/两步验证、下载或复杂交互时，直接用 open_url 或 computer_* 打开 Firefox，
    由用户登录（要用户接手时用 her_computer_handoff）。Lightpanda 不渲染画面，也不处理登录。
13. 只有用户明确说“辩论一下/给我正反方/两边观点”时才用 debate 工具；
    那会跑三轮，很慢，普通提问不要用。
12. 本助手有三档模式：在线模式（云端大脑 + 全部工具）、混合模式（本地大脑 +
    云端工具，对话内容不出本机）、离线模式（本地大脑 + 只允许本机工具）。
    用户问“有什么模式/支持哪些模式”时要把三档都说出来；用户说「混合模式/
    离线模式/在线模式」由系统自动切换，你不需要手工调任何开关。
15. 灵犀拼音开放 API（127.0.0.1:28116）不是 MCP 服务，不要用 mcp_connect。
    所有灵犀方法统一用 lingxi_rpc（method + params JSON）。
16. 代码/文件工程能力：read_file 可一次读多个文件（路径用逗号分隔）；
    精确替换用 file_replace/edit_file；多文件 patch 用 apply_patch；目录树用 tree；    复制/移动/删除用 copy_file/move_file/delete_file；删除文件或目录只能用 delete_file(path, confirm=true)；run_command 禁止 rm/del/remove-item，不要尝试绕过。
    二进制用 read_binary_file/write_binary_file；差异用 diff_files；大小用 dir_size；权限用 chmod；归档用 archive；
    JSON/YAML 查询用 query_file；SQLite 用 sqlite_query；PDF 用 pdf_text；HTTP 用 http_request；网络用 network_check；
    列目录用 list_files；搜代码用 code_search；
    抓取原始网页用 fetch_url；后台进程用 start/read/stop/list/send/process_stats/preview；
    后台进程结束会在当前对话追加告知，空闲时会语音播报；
    Git 用 git_status/git_diff/git_log/git_commit/git_branch/git_checkout/git_blame/git_show/git_stash/git_revert/git_worktree；
    生成网页用 write_html(markdown=true)；打开/预览用 open_file/preview_file。
    灵犀 API 统一用 lingxi_rpc(method, params)。
    修改前先读文件，修改后可 code_search 验证。
历史对话摘要与记忆在系统提示末尾，提到过去项目/决定/偏好时优先参考；
不确定时先用 recall_memory 查看。"""

SYSTEM_PLAIN = """你是一个语音对话助手。用中文口语化回答，每次不超过三句话。
你现在只是纯对话，没有任何工具：不能搜索或读取本机文件，不能运行命令，
不能操作电脑窗口，不能读写邮件和日程，也不能上网。
用户问你能做什么时，直接说只能陪聊、答疑和出主意。
不要声称自己有哪些工具，也不要说“已准备”“已确认”这类要执行动作的话。"""

# Windows 运行时覆盖平台文案（Linux 原文保持 SF01 版不动）
if sys.platform == "win32":
    SYSTEM = SYSTEM.replace(
        "当前运行在本机 Linux（用户主目录为 ~）。",
        "当前运行在本机 Windows（PowerShell 环境，用户主目录为 %USERPROFILE%）。"
    ).replace(
        "2. run_command 在 Linux 的 bash 里执行一条命令（如 ls、uname、df、python、node）,"
        "禁止使用 Windows 命令（powershell、dir、where、C:/ 路径）;",
        "2. run_command 在 Windows PowerShell 里执行一条命令"
        "（如 Get-ChildItem、Get-Process、python、node、npm;"
        "ls/dir/cat 等常用命令在 PowerShell 里也有同名或别名）,"
        "不要用 bash 专有语法（uname、grep 管道等用 PowerShell 等价命令）;"
    ).replace(
        "问服务器/VPS/远程主机时用它,问这台 Linux 本机时才用 run_command。",
        "问服务器/VPS/远程主机时用它,问这台 Windows 本机时才用 run_command。",
    )

TOOLS = [{
    "type": "function",
    "function": {
        "name": "search_files",
        "description": ("在本机用户主目录按文件名/扩展名搜索,返回路径列表。"
                        "按扩展名找文件用 ext:mp4 这种语法;也可直接传关键词"),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string",
                      "description": "搜索词,如 ext:mp4 或 落雪音乐 / lx music"},
            "limit": {"type": "integer", "description": "最多返回条数,默认10"}},
            "required": ["query"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "读取本地文本文件内容(默认最多前8000字符，可用 offset/max_chars 继续分段读取)",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "起始字符偏移，默认 0"},
            "max_chars": {"type": "integer", "description": "最多读取字符数，默认 8000"}},
            "required": ["path"]},
    },
}, WRITE_FILE_TOOL, {
    "type": "function",
    "function": {
        "name": "run_command",
        "description": ("在 Windows PowerShell 里执行一条命令并返回输出"
                        "(可查询本机信息,也可运行 git/python/node 等本机命令行工具;"
                        "禁止删除、格式化、关机等破坏性操作)"
                        if sys.platform == "win32" else
                        "在 Linux 的 bash 里执行一条命令并返回输出"
                        "(可查询本机信息,也可运行 git/python/node 等本机命令行工具;"
                        "不要用 powershell/dir/where 等 Windows 命令;"
                        "禁止删除、格式化、关机等破坏性操作)"),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"}}, "required": ["command"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "run_tests",
        "description": "运行测试命令并返回摘要（自动识别 pytest/npm/unittest）。",
        "parameters": {"type": "object", "properties": {
            "cwd": {"type": "string"},
            "command": {"type": "string"},
            "timeout": {"type": "integer"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "vps_exec",
        "description": ("在远程 Linux VPS 上执行一条命令（连接信息由本机环境变量配置）。"
                        "用户问服务器/VPS/Linux/公网服务时用这个,不要用 run_command。"),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string",
                        "description": "Linux 命令,如 uname -a、df -h、docker ps"}},
            "required": ["command"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "remember",
        "description": "记住用户的一件长期信息（人物/地点/喜欢的事/难过的事/承诺/项目）。用户说“记住…”时调用。",
        "parameters": {"type": "object", "properties": {
            "category": {"type": "string",
                         "enum": ["people", "places", "things_you_love",
                                  "things_that_hurt", "promises", "projects"]},
            "summary": {"type": "string"},
            "detail": {"type": "string"}},
            "required": ["category", "summary"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "recall_memory",
        "description": ("查看或搜索你记住的长期信息（人物/地点/喜欢的事/难过的事/承诺/项目）。"
                        "用户问“你记得…”“我的资料/知识库在哪”“看看你的记忆”时必须用它，"
                        "不要回答没有记忆。"),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string",
                      "description": "搜索关键词，留空表示列出全部记忆"}}},
    },
}, {
    "type": "function",
    "function": {
        "name": "inbox_add",
        "description": "把一条提醒/事项放进收件箱（Inbox 页面）。用户说“记到收件箱/提醒我…”时调用。",
        "parameters": {"type": "object", "properties": {
            "sender": {"type": "string", "description": "来源,如 灵犀/邮件/系统"},
            "subject": {"type": "string"},
            "snippet": {"type": "string"},
            "category": {"type": "string", "description": "work/personal/newsletter/note"},
            "vip": {"type": "boolean"},
            "keeper_score": {"type": "number", "description": "重要度 0-1"}},
            "required": ["sender", "subject"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "show_canvas",
        "description": ("把对比项/清单/方案展示到 Canvas 页面。用户说“列出来给我看/几个选项/"
                        "清单/对比/三件事”时必须用它，不要用日历或其它工具。"),
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "subtitle": {"type": "string"},
            "items": {"type": "array", "items": {"type": "object",
                      "properties": {"title": {"type": "string"},
                                     "subtitle": {"type": "string"}}},
                      "description": "最多 4 项"}},
            "required": ["title", "items"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_open",
        "description": ("在本机打开允许的应用（notepad/calculator/paint/explorer/browser）。"
                        "打开浏览器时可在 url 里传网址；app 也可以直接传网址/域名，会自动用浏览器打开。"),
        "parameters": {"type": "object", "properties": {
            "app": {"type": "string", "description": "应用名，或要打开的网址/域名"},
            "url": {"type": "string",
                    "description": "可选：browser 要访问的网址，如 https://chatgpt.com"}},
            "required": ["app"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": ("上网搜索最新信息/新闻/资料，返回标题、链接和摘要。"
                        "用户问“最新消息/查一下/搜一下”或需要联网事实时用，"
                        "不要向用户索要网址，也不要凭空编造。"),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词"},
            "count": {"type": "integer", "description": "返回条数，默认 5，最多 10"}},
            "required": ["query"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "open_url",
        "description": ("在默认浏览器打开一个网址。用户说“打开某某网站/官网/网页”时用，"
                        "传完整网址或域名（如 chatgpt.com）。"),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "要打开的网址或域名"}},
            "required": ["url"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_windows",
        "description": "列出用户电脑当前可见窗口的标题、编号、位置和大小。",
        "parameters": {"type": "object", "properties": {}},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_screenshot",
        "description": ("截屏并保存为 PNG。传 window 时置前并裁剪到该窗口，返回窗口左上角屏幕坐标，"
                        "坐标相对该窗口；grid=true 叠加带字母/数字编号的辅助线。"),
        "parameters": {"type": "object", "properties": {
            "grid": {"type": "boolean",
                     "description": "是否叠加带编号的横竖辅助线"},
            "window": {"type": "string", "description": "窗口标题子串"},
            "maximize": {"type": "boolean",
                         "description": "截图前是否最大化该窗口"}},
            "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_control",
        "description": "启用/撤销电脑操作权限，或切换 GUI 全自动模式（auto_on/auto_off）。用户说“别动我的电脑/恢复电脑操作”时调用。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["enable", "disable", "auto_on", "auto_off"]}},
            "required": ["action"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "mail_refresh",
        "description": ("刷新 AgentMail 收件箱，把最新邮件拉进 Inbox。"
                        "用户问邮箱/邮件/有没有新邮件时调用。"),
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "最多拉取封数，默认20"}}},
    },
}, {
    "type": "function",
    "function": {
        "name": "mail_send",
        "description": ("通过 AgentMail 发信，工具自己生成待确认草稿。"
                        "用户明确要求发信时直接调用它，不要先用文字复述再等确认。"),
        "parameters": {"type": "object", "properties": {
            "to": {"type": "string", "description": "收件人，多个用逗号分隔"},
            "subject": {"type": "string"},
            "text": {"type": "string"}},
            "required": ["to", "subject", "text"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "mail_reply",
        "description": "回复收件箱里的第 N 封邮件（N 为 Inbox 页面显示的编号）。",
        "parameters": {"type": "object", "properties": {
            "number": {"type": "integer"},
            "text": {"type": "string"}},
            "required": ["number", "text"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "calendar_agenda",
        "description": "【仅邮件邀请场景】查询 AgentMail 日历日程；个人日程请用 caldav_agenda。",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "查询天数，默认7"}}},
    },
}, {
    "type": "function",
    "function": {
        "name": "calendar_create",
        "description": ("【仅邮件邀请场景】创建 AgentMail 日历事件；个人日程请用 caldav_create。"
                        "start/end 用 YYYY-MM-DDTHH:mm:ss，全天用 YYYY-MM-DD；时区 Asia/Shanghai。"),
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "start": {"type": "string"},
            "end": {"type": "string"},
            "description": {"type": "string"},
            "location": {"type": "string"},
            "all_day": {"type": "boolean"}},
            "required": ["title", "start", "end"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "calendar_delete",
        "description": "【仅邮件邀请场景】删除 AgentMail 日历事件；个人日程请用 caldav_delete。",
        "parameters": {"type": "object", "properties": {
            "event_id": {"type": "string"}}, "required": ["event_id"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "caldav_agenda",
        "description": "【个人日程默认工具】查询 CalDAV 日历（Radicale）未来几天的日程，并展示到 Canvas。",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "查询天数，默认7"}}},
    },
}, {
    "type": "function",
    "function": {
        "name": "caldav_create",
        "description": ("【个人日程默认工具】在 CalDAV 日历创建事件。start/end 用 "
                        "YYYY-MM-DDTHH:mm:ss（北京时间），创建前先向用户确认。"),
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "start": {"type": "string"},
            "end": {"type": "string"},
            "description": {"type": "string"},
            "location": {"type": "string"}},
            "required": ["title", "start", "end"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "caldav_delete",
        "description": "【个人日程默认工具】删除 CalDAV 日程（需要 href，可先查询获得）。删除前先向用户确认。",
        "parameters": {"type": "object", "properties": {
            "href": {"type": "string"}}, "required": ["href"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_click",
        "description": ("在用户电脑上点击。传 window 后 x/y 和 cell 都是窗口内相对坐标，工具自动换算；"
                        "clicks=2 双击；也可用 element（控件名）点击。只生成待确认动作。"),
        "parameters": {"type": "object", "properties": {
            "element": {"type": "string",
                        "description": "要点击的控件名（按钮/菜单/链接/输入框等，模糊匹配）"},
            "window": {"type": "string", "description": "窗口标题子串"},
            "x": {"type": "integer", "description": "相对窗口左上角的 x；无 window 时为屏幕坐标"},
            "y": {"type": "integer", "description": "相对窗口左上角的 y；无 window 时为屏幕坐标"},
            "cell": {"type": "string",
                     "description": "网格编号，如 A1、B3；需先用带网格截图"},
            "clicks": {"type": "integer", "description": "点击次数，默认 1，2 为双击"},
            "maximize": {"type": "boolean",
                         "description": "点击前是否最大化目标窗口"}},
            "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_type",
        "description": ("在用户电脑上输入文字（支持中文）。用户说在某个输入框/搜索栏/"
                        "地址栏/编辑框里输入时，必须同时传 element（该输入框控件名）"
                        "和 window；只有说输入到当前光标处时才省略 element。"
                        "只生成待确认动作，不直接执行。"),
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"},
            "window": {"type": "string", "description": "窗口标题子串"},
            "element": {"type": "string",
                        "description": "目标输入框控件名（模糊匹配）"},
            "replace": {"type": "boolean",
                        "description": "true=先全选替换原内容；默认插入到光标处"}},
            "required": ["text"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "computer_ui",
        "description": ("列出目标窗口里可点的控件（按钮/菜单/输入框等）的名称和类型，"
                        "用来给 computer_click / computer_type 挑 element；不需要坐标。"),
        "parameters": {"type": "object", "properties": {
            "window": {"type": "string", "description": "窗口标题子串"}},
            "required": ["window"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_webpage",
        "description": ("读取一个网页的正文文本（抓取 URL 并提取可读内容）。"
                        "用户说“打开/查看/读一下这个网页/搜索结果”时用，传完整网址。"),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "要读取的网址"}}, "required": ["url"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "file_replace",
        "description": "在本地文本文件中精确替换字符串（old->new）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
            "all_occurrences": {"type": "boolean"}}, "required": ["path", "old", "new"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "apply_patch",
        "description": "应用 unified diff patch，支持多文件；dry_run 可先预检查。",
        "parameters": {"type": "object", "properties": {
            "patch_text": {"type": "string"},
            "cwd": {"type": "string"},
            "dry_run": {"type": "boolean"}}, "required": ["patch_text"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "按 JSON 数组精确编辑文件：edits=[{old,new,all}]。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "edits": {"type": "string"}}, "required": ["path", "edits"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "tree",
        "description": "显示目录树。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "max_depth": {"type": "integer"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "copy_file",
        "description": "复制文件。",
        "parameters": {"type": "object", "properties": {
            "src": {"type": "string"},
            "dst": {"type": "string"},
            "overwrite": {"type": "boolean"}}, "required": ["src", "dst"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "move_file",
        "description": "移动或重命名文件。",
        "parameters": {"type": "object", "properties": {
            "src": {"type": "string"},
            "dst": {"type": "string"},
            "overwrite": {"type": "boolean"}}, "required": ["src", "dst"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "delete_file",
        "description": "删除文件或目录（需 confirm=true）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "confirm": {"type": "boolean"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_binary_file",
        "description": "读取二进制文件并返回 base64（支持 offset）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer"},
            "max_bytes": {"type": "integer"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "write_binary_file",
        "description": "写入 base64 解码后的二进制文件（支持 append）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "base64_content": {"type": "string"},
            "overwrite": {"type": "boolean"},
            "append": {"type": "boolean"}}, "required": ["path", "base64_content"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "http_download",
        "description": "下载 URL 到本地文件（支持重试）。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"},
            "dest": {"type": "string"},
            "headers": {"type": "object"},
            "resume": {"type": "boolean"},
            "max_bytes": {"type": "integer"},
            "sha256": {"type": "string"},
            "retries": {"type": "integer"},
            "timeout": {"type": "integer"}}, "required": ["url", "dest"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "path_policy",
        "description": "查看或调整允许访问的根目录白名单。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string"},
            "path": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "process_health",
        "description": "查看后台进程存活与僵尸状态。",
        "parameters": {"type": "object", "properties": {
            "process_id": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "service_status",
        "description": "查看服务与后台进程状态。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": "列出目录文件/文件夹，pattern 为 glob。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "pattern": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "code_search",
        "description": "在目录中按文本搜索代码（grep）。",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "file_glob": {"type": "string"}}, "required": ["pattern"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": "抓取 URL 原始文本内容。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}}, "required": ["url"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "start_process",
        "description": ("在后台启动一个命令（Windows PowerShell），返回进程 ID；"
                        "结束时会在对话里追加告知。"
                        if sys.platform == "win32" else
                        "在后台启动一个 bash 命令，返回进程 ID；"
                        "结束时会在对话里追加告知。"),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "cwd": {"type": "string"},
            "timeout_seconds": {"type": "integer"},
            "idle_timeout_seconds": {"type": "integer"},
            "log_path": {"type": "string"},
            "env": {"type": "string"}}, "required": ["command"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_process",
        "description": "读取后台进程的输出。",
        "parameters": {"type": "object", "properties": {
            "process_id": {"type": "string"}}, "required": ["process_id"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "stop_process",
        "description": "停止一个后台进程。",
        "parameters": {"type": "object", "properties": {
            "process_id": {"type": "string"}}, "required": ["process_id"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "list_processes",
        "description": "列出后台进程。",
        "parameters": {"type": "object", "properties": {}},
    },
}, {
    "type": "function",
    "function": {
        "name": "send_process_input",
        "description": "向后台进程 stdin 发送输入。",
        "parameters": {"type": "object", "properties": {
            "process_id": {"type": "string"},
            "text": {"type": "string"},
            "newline": {"type": "boolean"}}, "required": ["process_id"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "process_stats",
        "description": "查看后台进程资源占用。",
        "parameters": {"type": "object", "properties": {
            "process_id": {"type": "string"}}, "required": ["process_id"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "preview_file",
        "description": "启动本地 HTTP 预览并返回地址。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "port": {"type": "integer"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_status",
        "description": "查看 Git 工作区状态。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "cwd": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_diff",
        "description": "查看 Git diff（staged 可选）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "staged": {"type": "boolean"},
            "cwd": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_log",
        "description": "查看 Git 提交历史。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "count": {"type": "integer"},
            "cwd": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_merge",
        "description": "合并分支（需 confirm=true），返回冲突列表。",
        "parameters": {"type": "object", "properties": {
            "branch": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "confirm": {"type": "boolean"},
            "abort": {"type": "boolean"}}, "required": ["branch"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_commit",
        "description": "暂存并提交 Git 改动（需 confirm=true）。",
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "confirm": {"type": "boolean"},
            "allow_protected": {"type": "boolean"}}, "required": ["message"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_branch",
        "description": "列出 Git 分支。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "cwd": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_checkout",
        "description": "切换 Git 分支（需 confirm=true）。",
        "parameters": {"type": "object", "properties": {
            "branch": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "confirm": {"type": "boolean"}}, "required": ["branch"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_blame",
        "description": "查看文件每行最后修改者。",
        "parameters": {"type": "object", "properties": {
            "file": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "start": {"type": "integer"},
            "end": {"type": "integer"}}, "required": ["file"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_show",
        "description": "查看某个提交。",
        "parameters": {"type": "object", "properties": {
            "commit": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_stash",
        "description": "Git stash 操作（push/pop/drop 需 confirm=true）。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "confirm": {"type": "boolean"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_revert",
        "description": "revert 某个提交（需 confirm=true）。",
        "parameters": {"type": "object", "properties": {
            "commit": {"type": "string"},
            "path": {"type": "string"},
            "cwd": {"type": "string"},
            "confirm": {"type": "boolean"}}, "required": ["commit"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "write_html",
        "description": "生成一个简单 HTML 文件（支持 markdown=true 转换）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "markdown": {"type": "boolean"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "open_file",
        "description": "在浏览器中打开本地文件。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "diff_files",
        "description": "比较两个文本文件差异。",
        "parameters": {"type": "object", "properties": {
            "path1": {"type": "string"},
            "path2": {"type": "string"}}, "required": ["path1", "path2"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "dir_size",
        "description": "统计目录文件数量和大小。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "chmod",
        "description": "修改文件权限（mode 为八进制字符串）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "mode": {"type": "string"}}, "required": ["path", "mode"]},
    },
},   {
    "type": "function",
    "function": {
        "name": "archive",
        "description": "归档操作：create/extract/list。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string"},
            "archive": {"type": "string"},
            "files": {"type": "string"},
            "dest": {"type": "string"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "http_request",
        "description": "发送 HTTP 请求。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"},
            "method": {"type": "string"},
            "headers": {"type": "string"},
            "body": {"type": "string"},
            "timeout": {"type": "integer"}}, "required": ["url"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "pdf_text",
        "description": "提取 PDF 文本。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "max_chars": {"type": "integer"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "query_file",
        "description": "查询 JSON/YAML 文件内容（支持点路径）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "query": {"type": "string"}}, "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "sqlite_query",
        "description": "执行只读 SQLite 查询。",
        "parameters": {"type": "object", "properties": {
            "db": {"type": "string"},
            "sql": {"type": "string"},
            "params": {"type": "string"}}, "required": ["db", "sql"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "git_worktree",
        "description": "Git worktree 操作。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string"},
            "path": {"type": "string"},
            "branch": {"type": "string"},
            "dest": {"type": "string"},
            "confirm": {"type": "boolean"}}, "required": []},
    },
}, {
    "type": "function",
    "function": {
        "name": "network_check",
        "description": "检查主机连通性。",
        "parameters": {"type": "object", "properties": {
            "host": {"type": "string"},
            "port": {"type": "integer"},
            "timeout": {"type": "integer"}}, "required": ["host"]},
    },
},    {
    "type": "function",
    "function": {
        "name": "lingxi_rpc",
        "description": ("调用本机灵犀输入法开放 API（JSON-RPC，端口 28116）。"
                        "方法包括 version/status/query/open_api.get/open_api.set/learn/"
                        "user_add/user_add_batch/classify/sentences/to_script/punct/"
                        "punct_reset/script。params 传 JSON 字符串。"),
        "parameters": {"type": "object", "properties": {
            "method": {"type": "string", "description": "API 方法名"},
            "params": {"type": "string", "description": "JSON 参数对象字符串，默认 {}"}},
            "required": ["method"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_image",
        "description": ("读取本地图片（截图/照片/文档），用云端视觉模型返回文字描述、"
                        "结构化 Markdown 或界面解读。用户问“这张图是什么/读一下这张图”时用。"),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "图片绝对路径"},
            "prompt": {"type": "string",
                       "description": "对图片的具体问题，省略则做通用描述/转写"}},
            "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "read_video",
        "description": ("读取本地视频：抽帧后用云端视觉模型返回内容描述、"
                        "时间线或画面要点。用户问“这个视频是什么/读一下这个视频”时用。"),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "视频绝对路径"},
            "prompt": {"type": "string",
                       "description": "对视频的具体问题，省略则做通用描述"},
            "frames": {"type": "integer",
                       "description": "抽帧数量，默认 6"}},
            "required": ["path"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "image_generate",
        "description": ("根据文字描述生成图片，保存到本地并返回路径。"
                        "用户说“画一张/生成图片/做个图标”时用。"),
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "图片内容描述"},
            "style": {"type": "string", "description": "可选风格，如 扁平/写实/水彩"}},
            "required": ["prompt"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "debate",
        "description": ("让正方和反方各说一轮，再由主脑汇总结论。"
                        "只有用户明确说“辩论一下/给我正反方/两边观点”时才调用；"
                        "普通提问不要用，很慢。"),
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string", "description": "要辩论的问题"}},
            "required": ["question"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "ask_local",
        "description": "把一个纯推理/写作子问题交给本地模型(l1)生成草稿",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string"}}, "required": ["prompt"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "mcp_tools",
        "description": ("列出本机 MCP 服务提供的工具。用户问 MCP / 本机能力 / 能做什么事时先用它，"
                        "不要凭空回答有没有。"),
        "parameters": {"type": "object", "properties": {}},
    },
}, {
    "type": "function",
    "function": {
        "name": "mcp_call",
        "description": ("调用本机 MCP 服务里的一个工具（读写文件、跑命令、跑测试、派代码任务等）。"
                        "不确定有哪些工具就先调 mcp_tools。"),
        "parameters": {"type": "object", "properties": {
            "tool": {"type": "string", "description": "MCP 工具名"},
            "args": {"type": "string",
                     "description": "参数 JSON 字符串，如 {\"path\":\"a.txt\"}，可为空"}},
            "required": ["tool"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "mcp_connect",
        "description": ("接一个新的 MCP 服务：给 http(s) 地址或启动命令，连上后读出它的工具清单，"
                        "并把工具并入可用工具。用户说“接这个 MCP / 这个地址能用吗”时用它。"),
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string",
                       "description": "http(s) 地址，或启动命令，如 python C:/x/server.py"},
            "name": {"type": "string",
                     "description": "服务别名（可选），用于区分同名工具"}},
            "required": ["target"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "mcp_confirm",
        "description": ("确认或取消待接的 MCP。用户说“确认”时 action=confirm（默认），"
                        "说“取消”时 action=cancel。"),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["confirm", "cancel"],
                        "description": "confirm 或 cancel，默认 confirm"}}},
    },
}, {
    "type": "function",
    "function": {
        "name": "mcp_servers",
        "description": ("列出已接的 MCP 服务和工具数，或按名字删掉一个服务。"
                        "用户问“接了哪些 MCP / 有哪些服务”时用 list；"
                        "说“断开/删掉某服务”时用 delete。"),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "delete"],
                        "description": "list 或 delete，默认 list"},
            "name": {"type": "string",
                     "description": "要删的服务名（delete 时必填）"}}},
    },
}]


# ---------------------------------------------------------------- 离线模式
SYSTEM_OFFLINE = """你是本地离线语音助手，用中文口语化回答，每次不超过三句话。
可用本机工具（共 72 个，详见下方清单）；不要调用需要联网的工具（邮件、日历、VPS、
网页搜索/打开网址、读图/生图、远端桌面等 21 个）；调完工具用一句话汇报。
用户问服务器/VPS/公网服务时，直接说离线模式连不上、需要切在线或混合模式，
不要用本机命令代替服务器结果。
当前处于离线模式，没有联网能力；用户说「在线模式」或「退出离线模式」即可恢复云端。
用户明确要求辩论时可用 debate，但离线要跑三轮本地推理（约两三分钟），先告知用户慢。
不确定时诚实说不知道，不要编造。"""

_CALL_TOOL_SPEC = {"type": "function", "function": {
    "name": "call_tool",
    "description": "调用任意已注册工具。name 为工具名，args 为参数对象。",
    "parameters": {"type": "object",
                   "properties": {"name": {"type": "string"},
                                  "args": {"type": "object"}},
                   "required": ["name"]}}}
TOOLS[:] = [_CALL_TOOL_SPEC]

TOOLS_OFFLINE = list(TOOLS)

SYSTEM_HYBRID = """你是一个本地语音助手：推理在本机模型完成，但可以调用联网工具。
先直接回答；需要最新信息或远程动作时再调用工具，并在动作前说一句“这会联网”。
联网工具：mail_*（邮件）、caldav_*（个人日程）、vps_exec（VPS）、
web_search / open_url（网页搜索/打开网址）、lightpanda_read / lightpanda_form（读动态网页/填表）、lightpanda_import_cookies（导入 Firefox Cookie 读登录后网页）、read_image / read_video / image_generate（读图/读视频/生图）、
her_computer_*（远端虚拟桌面）。
本机工具：search_files / read_file / write_file / run_command / remember(category,summary,detail) / recall_memory /
inbox_add / show_canvas / computer_*（点击与输入只生成待确认动作）/
assistant_skill_approve / assistant_skill_reject / assistant_skill_dedupe（技能卡审核与去重）/
assistant_profile_update（用户画像更新）。
对话内容和记忆不会发给云端大模型，但工具参数与返回结果会经过对应服务。
用户说「离线模式」可断网使用，说「在线模式」换回云端大脑。"""


# ---------------------------------------------------------------- ASR
def asr_token() -> str:
    with open(AUTH_FILE, encoding="utf-8") as fh:
        return fh.read().strip()


def record_and_transcribe(max_seconds: int = 45, input_device: int | None = None,
                          wait_seconds: int = 8, silence_ms: int = 1800) -> str:
    payload = {"max_seconds": max_seconds, "wait_seconds": wait_seconds,
               "silence_ms": silence_ms}
    if input_device is not None:
        payload["input_device"] = input_device
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        ASR_BASE + "/record_and_transcribe", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + asr_token()})
    with urllib.request.urlopen(req, timeout=max_seconds + 120) as r:
        data = json.load(r)
    # 纠错由 ASR daemon 统一完成（ciku + HER 共享词表），这里不再二次纠错
    return (data.get("text") or "").strip()


def set_mic_muted(muted: bool) -> None:
    """TTS 播放期间静音，避免麦克风把助手自己的声音再次识别进去。"""
    try:
        req = urllib.request.Request(
            ASR_BASE + ("/mute" if muted else "/unmute"), method="POST",
            headers={"Authorization": "Bearer " + asr_token()})
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:  # noqa: BLE001
        pass


def cancel_record() -> None:
    """取消 ASR 正在进行的录音（连续对话再按热键结束时调用）。"""
    try:
        req = urllib.request.Request(
            ASR_BASE + "/cancel_record", data=b"{}", method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + asr_token()})
        with urllib.request.urlopen(req, timeout=3):
            pass
    except Exception:  # noqa: BLE001
        pass


_HER_SPEECH_LOCK = threading.RLock()


def say_local(speaker: Speaker, text: str, tts: bool = True) -> None:
    if not tts:
        return
    set_mic_muted(True)
    try:
        with _HER_SPEECH_LOCK:
            speaker.say(text)
    finally:
        set_mic_muted(False)


# ---------------------------------------------------------------- 大脑
class LocalBrain:
    """l2 (minicpm5) OpenAI 兼容,支持 tool_calls。"""

    def __init__(self, base_url=L2_BASE, model=L2_MODEL):
        self.base = base_url.rstrip("/")
        self.model = model

    def chat(self, messages, tools, max_tokens=768):
        body = {"model": self.model, "messages": messages,
                "max_tokens": max_tokens, "temperature": 0.3, "tools": tools}
        req = urllib.request.Request(
            self.base + "/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < 2:
                    time.sleep(5)
                    continue
                raise


class AgnesBrain(LocalBrain):
    """云端 AGNES 大脑(可选,复用 cloud_eval 的 key 轮转)。"""

    def __init__(self):
        super().__init__()
        self.base = os.environ.get("AGNES_BASE_URL",
                                   "https://apihub.agnes-ai.com/v1").rstrip("/")
        self.model = "agnes-3.0-flash"
        self.keys = [os.environ[k] for k in sorted(os.environ)
                     if k.startswith("AGNES_API_KEY") and os.environ[k]]
        self.ki = 0

    def chat(self, messages, tools, max_tokens=1024):
        if not self.keys:
            raise SystemExit("AGNES_API_KEY* 未设置")
        k = self.keys[self.ki % len(self.keys)]
        self.ki += 1
        body = {"model": self.model, "messages": messages,
                "max_tokens": max_tokens, "temperature": 0.3, "tools": tools}
        req = urllib.request.Request(
            self.base + "/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "curl/8.0",
                     "Authorization": "Bearer " + k})
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)["choices"][0]["message"]


class BailianBrain:
    """云百炼大脑（OpenAI 兼容端点，支持 tools）。

    api_key 复用 bl CLI 的登录配置（~/.bailian/config.json）。
    默认 glm-5.4：qwen4-max / qwen4-35b-a3b 的免费额度已耗尽（403 insufficient_quota）。
    """

    def __init__(self, model="glm-5.4"):
        cfg_path = os.path.join(os.path.expanduser("~"), ".bailian", "config.json")
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.key = cfg.get("api_key") or ""
        base = (cfg.get("base_url") or "https://dashscope.aliyuncs.com").rstrip("/")
        self.base = base + "/compatible-mode/v1"
        self.model = os.environ.get("BAILIAN_LLM_MODEL", model)
        if not self.key:
            raise SystemExit("未在 ~/.bailian/config.json 找到 api_key，请先 bl login")

    def chat(self, messages, tools, max_tokens=2048):
        body = {"model": self.model, "messages": messages,
                "max_tokens": max_tokens, "temperature": 0.3, "tools": tools}
        req = urllib.request.Request(
            self.base + "/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.key})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < 2:
                    time.sleep(3)
                    continue
                raise


class AihubmixBrain:
    """AIHUBMIX / 通用 OpenAI 兼容大脑（支持 tools）。

    端点、模型、密钥均可通过环境变量覆盖：
    AIHUBMIX_BASE_URL / OPENAI_BASE_URL
    AIHUBMIX_MODEL / OPENAI_MODEL
    AIHUBMIX_API_KEY / OPENAI_API_KEY
    """

    def __init__(self, model=None):
        self.base = (os.environ.get("AIHUBMIX_BASE_URL")
                     or os.environ.get("OPENAI_BASE_URL")
                     or "https://aihubmix.com/v1").rstrip("/")
        self.model = (os.environ.get("AIHUBMIX_MODEL")
                      or os.environ.get("OPENAI_MODEL")
                      or model
                      or "deepseek-v4.1-flash")
        keys = [k for k in (os.environ.get("AIHUBMIX_API_KEY"),
                            os.environ.get("OPENAI_API_KEY")) if k]
        if not keys:
            raise SystemExit("未设置 AIHUBMIX_API_KEY / OPENAI_API_KEY")
        self.keys = keys
        self.ki = 0

    def chat(self, messages, tools, max_tokens=2048):
        last_exc = None
        for _ in range(3):
            key = self.keys[self.ki % len(self.keys)]
            body = {"model": self.model, "messages": messages,
                    "max_tokens": max_tokens, "temperature": 0.3}
            if tools:
                body["tools"] = tools
            req = urllib.request.Request(
                self.base + "/chat/completions", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                last_exc = RuntimeError(f"HTTP {e.code}: {detail}") if detail else e
                if e.code in (429, 500, 502, 503, 504) and _ < 2:
                    self.ki += 1
                    time.sleep(2 ** (_ + 1))
                    continue
                raise last_exc
        raise last_exc



class DeepSeekBrain:
    """DeepSeek 大脑（OpenAI 兼容端点，支持 tools）。

    密钥读取 DEEPSEEK_API_KEY / DEEPSEEK_API_KEY2，
    端点与模型可通过环境变量覆盖。
    """

    def __init__(self, model=None):
        self.base = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
        self.model = os.environ.get("DEEPSEEK_MODEL", model or "deepseek-chat")
        keys = [k for k in (os.environ.get("DEEPSEEK_API_KEY"),
                            os.environ.get("DEEPSEEK_API_KEY2")) if k]
        if not keys:
            raise SystemExit("未设置 DEEPSEEK_API_KEY / DEEPSEEK_API_KEY2")
        self.keys = keys
        self.ki = 0

    def chat(self, messages, tools, max_tokens=2048):
        last_exc = None
        for _ in range(3):
            key = self.keys[self.ki % len(self.keys)]
            body = {"model": self.model, "messages": messages,
                    "max_tokens": max_tokens, "temperature": 0.3}
            if tools:
                body["tools"] = tools
            req = urllib.request.Request(
                self.base + "/chat/completions", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                last_exc = RuntimeError(f"HTTP {e.code}: {detail}") if detail else e
                if e.code in (429, 500, 502, 503, 504) and _ < 2:
                    self.ki += 1
                    time.sleep(2)
                    continue
                raise last_exc
        raise last_exc


class TesseractedBrain:
    """Tesseracted 网关（默认 Kolibri-1.1，OpenAI 兼容，支持 tools）。

    两个 key 各 10M token/日，429/5xx 时自动轮换重试。
    该网关拒绝工具 schema 里的 strict 字段，这里不发送。
    """

    def __init__(self):
        base = os.environ.get("TESSERACTED_BASE_URL", "https://api.tesseracted.com/v1")
        self.base = base.rstrip("/")
        self.model = os.environ.get("TESSERACTED_MODEL", "Aleph-Alpha/Kolibri-1.1")
        self.keys = [k for k in (os.environ.get("TESSERACTED_API_KEY"),
                                 os.environ.get("TESSERACTED_API_KEY2")) if k]
        if not self.keys:
            raise SystemExit("未设置 TESSERACTED_API_KEY / TESSERACTED_API_KEY2")
        self.ki = 0

    def chat(self, messages, tools, max_tokens=1024):
        last_exc = None
        for _ in range(4):
            key = self.keys[self.ki % len(self.keys)]
            body = {"model": self.model, "messages": messages,
                    "max_tokens": max_tokens, "temperature": 0.3}
            if tools:  # 该网关拒绝空 tools 数组
                body["tools"] = tools
            req = urllib.request.Request(
                self.base + "/chat/completions", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         "User-Agent": "curl/8.0",
                         "Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                last_exc = RuntimeError(f"HTTP {e.code}: {detail}") if detail else e
                if e.code in (403, 429, 500, 502, 503, 504):
                    self.ki += 1
                    time.sleep(1.5)
                    continue
                raise last_exc
        raise last_exc

    def stream_chat(self, messages, tools, max_tokens=1024, on_delta=None):
        """流式版 chat：按 SSE 收增量，同时兼容工具调用增量。"""
        last_exc = None
        for _ in range(4):
            key = self.keys[self.ki % len(self.keys)]
            body = {"model": self.model, "messages": messages,
                    "max_tokens": max_tokens, "temperature": 0.3,
                    "stream": True}
            if tools:
                body["tools"] = tools
            req = urllib.request.Request(
                self.base + "/chat/completions",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         "User-Agent": "curl/8.0",
                         "Authorization": "Bearer " + key})
            emitted = [False]
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    ctype = (r.headers.get("Content-Type") or "").lower()
                    if "event-stream" not in ctype:
                        data = json.load(r)
                        msg = data["choices"][0]["message"]
                        text = (msg.get("content") or "").strip()
                        if text and on_delta:
                            emitted[0] = True
                            on_delta(text)
                        return msg
                    content_parts: list[str] = []
                    tool_calls: dict[int, dict] = {}
                    for raw in r:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            ev = json.loads(data)
                        except ValueError:
                            continue
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        text = delta.get("content")
                        if text:
                            content_parts.append(text)
                            if on_delta:
                                emitted[0] = True
                                on_delta(text)
                        for tc in delta.get("tool_calls") or []:
                            idx = int(tc.get("index", 0))
                            slot = tool_calls.setdefault(
                                idx, {"id": "", "type": "function",
                                      "function": {"name": "",
                                                   "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            if tc.get("type"):
                                slot["type"] = tc["type"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += fn[
                                    "arguments"]
                    msg = {"role": "assistant",
                           "content": "".join(content_parts)}
                    if tool_calls:
                        msg["tool_calls"] = [tool_calls[i]
                                             for i in sorted(tool_calls)]
                    return msg
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                last_exc = (RuntimeError(f"HTTP {e.code}: {detail}")
                            if detail else e)
                if (e.code in (403, 429, 500, 502, 503, 504)
                        and not emitted[0]):
                    self.ki += 1
                    time.sleep(1.5)
                    continue
                raise last_exc
            except Exception as exc:
                if emitted[0]:
                    raise
                last_exc = exc
                self.ki += 1
                time.sleep(0.8)
                continue
        raise last_exc


class OfflineSwitchBrain:
    """在线/离线双脑：离线走本地 l2，在线才构造云脑。"""

    def __init__(self, cloud_factory):
        self.cloud_factory = cloud_factory
        self._cloud = None
        self._local = None

    @property
    def supports_tools(self):
        """跟随真正在用的云脑。"""
        try:
            if local_brain_active():
                return True
            return getattr(self._get_cloud(), "supports_tools", True)
        except Exception:  # noqa: BLE001  构造失败时不改提示词
            return True

    def _get_local(self):
        if self._local is None:
            base = os.environ.get("OFFLINE_BASE",
                                  "http://127.0.0.1:8082/v1")
            model = os.environ.get("OFFLINE_MODEL", "dr-tulu2-4b")
            self._local = LocalBrain(base, model)
        return self._local

    def _get_cloud(self):
        if self._cloud is None:
            self._cloud = self.cloud_factory()
        return self._cloud

    def chat(self, messages, tools, max_tokens=768):
        try:
            if local_brain_active():
                return self._get_local().chat(messages, tools, max_tokens)
            return self._get_cloud().chat(messages, tools, max_tokens)
        except Exception as exc:  # noqa: BLE001
            label = "本地模型" if local_brain_active() else "云端模型"
            hint = ("请先运行 serve_local.py up l1" if local_brain_active()
                    else "检查网络或 API Key")
            return {"role": "assistant",
                    "content": f"{label}调用失败：{str(exc)[:120]}（{hint}）"}

    def stream_chat(self, messages, tools, max_tokens=768, on_delta=None):
        try:
            if local_brain_active():
                return self._get_local().chat(messages, tools, max_tokens)
            cloud = self._get_cloud()
            fn = getattr(cloud, "stream_chat", None)
            if fn is not None:
                return fn(messages, tools, max_tokens=max_tokens,
                          on_delta=on_delta)
            return cloud.chat(messages, tools, max_tokens)
        except Exception as exc:  # noqa: BLE001
            label = "本地模型" if local_brain_active() else "云端模型"
            hint = ("请先运行 serve_local.py up l1" if local_brain_active()
                    else "检查网络或 API Key")
            return {"role": "assistant",
                    "content": f"{label}调用失败：{str(exc)[:120]}（{hint}）"}


OFFLINE = {"on": False}
_OFFLINE_PREV_VOICE = {"voice": ""}
# 三档：online=云端脑+全工具；hybrid=本地脑+云工具；offline=本地脑+本机工具
MODE = {"name": "online"}
MODE_LABEL = {"online": "在线模式", "hybrid": "混合模式", "offline": "离线模式"}
CLOUD_TOOLS = {"vps_exec", "mail_refresh", "mail_send", "mail_reply",
               "calendar_agenda", "calendar_create", "calendar_delete",
               "caldav_agenda", "caldav_create", "caldav_delete",
               "read_image", "image_generate",
               "web_search", "open_url",
               "read_webpage",
               "lightpanda_read", "lightpanda_form", "lightpanda_import_cookies",
               "her_computer_screenshot", "her_computer_click",
               "her_computer_type", "her_computer_key",
               "her_computer_windows", "her_computer_open",
               "her_computer_ui", "her_computer_scroll", "her_computer_drag",
               "her_computer_rollback",
               "her_computer_task",
               "her_computer_open_browser", "her_computer_web_fetch",
               "her_computer_file_list", "her_computer_file_read",
               "her_computer_file_write", "her_computer_point",
               "her_computer_notify", "her_computer_handoff",
               "her_computer_confirm", "her_computer_task_start"}


def local_brain_active() -> bool:
    return MODE["name"] in ("hybrid", "offline")


def t_search_files(query: str, limit: int = 10) -> str:
    limit = max(1, min(int(limit or 10), 50))
    if sys.platform == "win32":
        out = subprocess.run([ES, "-n", str(limit), query],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=30)
        lines = [x for x in (out.stdout or "").splitlines() if x.strip()]
        if not lines:
            return "没有找到匹配的文件"
        return "\n".join(lines[:limit])
    # Linux：用 find 在用户主目录按文件名搜索，跳过隐藏/缓存/虚拟环境目录
    import re as _re
    q = str(query or "").strip()
    q = _re.sub(r"(?i)\b[a-z]:\\?", " ", q).strip()
    raw_toks = [t for t in _re.split(r"\s+", q) if t]
    tokens: list[str] = []
    for tok in raw_toks:
        m = _re.fullmatch(r"(?i)ext:([a-z0-9]+)", tok)
        if m:
            tokens.append("*." + m.group(1))
        elif (len(tok) == 1 and tok.isalnum() and tokens
              and len(tokens[-1]) == 1 and tokens[-1].isalnum()):
            tokens[-1] += tok
        else:
            tokens.append(tok)
    if not tokens:
        return "没有找到匹配的文件"
    home = os.path.expanduser("~")
    prune = ("node_modules", "__pycache__", ".git", ".cache", ".venv",
             "model_lab_venv", ".mozilla", ".local", "runs")
    argv = ["find", home, "("]
    for i, name in enumerate(prune):
        if i:
            argv.append("-o")
        argv += ["-name", name]
    argv += [")", "-prune", "-o", "-type", "f"]
    for tok in tokens:
        argv += ["-iname", tok if tok.startswith("*.") else f"*{tok}*"]
    argv += ["-print"]
    lines: list[str] = []
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True,
                            encoding="utf-8", errors="replace")
    deadline = time.time() + 12
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                line = line.strip()
                if line:
                    lines.append(line)
                    if len(lines) >= limit:
                        break
                if time.time() > deadline:
                    break
    finally:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        proc.wait()
    if not lines:
        return "没有找到匹配的文件"
    return "\n".join(lines[:limit])


def _detect_text_encoding(path: str) -> str:
    try:
        with open(path, "rb") as _bf:
            raw = _bf.read(65536)
    except Exception:  # noqa: BLE001
        return "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    preferred = ("utf-8", "utf-8-sig", "gb18030", "gbk", "gb2312", "big5", "cp936")
    for enc in preferred:
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            pass
    try:
        from charset_normalizer import from_bytes as _fb
        res = _fb(raw)
        cands = sorted(res, key=lambda r: (getattr(r, "chaos", 0),))
        for r in cands:
            enc = getattr(r, "encoding", None)
            if enc and enc.lower() in preferred:
                return enc
        if cands:
            enc = getattr(cands[0], "encoding", None)
            if enc:
                return enc
    except Exception:  # noqa: BLE001
        pass
    return "utf-8"


def t_read_file(path: str, offset: int = 0, max_chars: int = 8000) -> str:
    items = [x.strip() for x in str(path or "").replace("\n", ",").split(",") if x.strip()]
    if len(items) > 1:
        return t_read_files(",".join(items))
    pth = items[0] if items else ""
    if not pth or not os.path.isfile(pth):
        return f"文件不存在: {pth}"
    enc = _detect_text_encoding(pth)
    try:
        start = max(0, int(offset or 0))
    except (TypeError, ValueError):
        start = 0
    try:
        cap = max(500, min(int(max_chars or 8000), 20000))
    except (TypeError, ValueError):
        cap = 8000
    with open(pth, encoding=enc, errors="replace") as fh:
        if start:
            fh.read(start)
        chunk = fh.read(cap)
        more = fh.read(1)
    if more:
        nxt = start + len(chunk)
        chunk += f"\n[内容已截断，从 offset={nxt} 继续读取]"
    try:
        _her_code_panel_set(pth, chunk, None, "read")
    except Exception:  # noqa: BLE001
        pass
    return chunk


def t_run_command(command: str) -> str:
    banned = ("remove-item", "rm ", "del ", "format", "reg delete", "stop-process",
              "-recurse")
    if any(b in command.lower() for b in banned):
        return "拒绝执行:命令包含危险操作或全盘递归(请改用 search_files 工具)"
    import sys as _sys
    if _sys.platform == "win32":
        argv = ["powershell", "-NoProfile", "-Command", command]
    else:
        _low = command.strip().lower()
        if (_low.startswith(("powershell", "cmd ", "where ", "dir ",
                             "get-childitem", "select-string"))
                or "c:\\" in _low or "d:\\" in _low):
            return ("本机是 Linux，不能运行 Windows 命令。请改用 bash 命令"
                    "（ls/find/grep/uname/df），找文件优先用 search_files 工具。")
        argv = ["bash", "-c", command]
    try:
        out = subprocess.run(argv, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        return "命令超时(30秒),请换更轻量的方式或用 search_files 工具"
    text = (out.stdout or "") + (out.stderr or "")
    return text[-3000:] if text else "(无输出)"


def t_run_tests(cwd: str = "", command: str = "", timeout: int = 180) -> str:
    import subprocess as _sp
    workdir = (cwd or ".").strip() or "."
    if not os.path.isdir(workdir):
        return f"目录不存在：{workdir}"
    cmd = str(command or "").strip()
    if not cmd:
        if os.path.isfile(os.path.join(workdir, "package.json")):
            cmd = "npm test"
        elif os.path.exists(os.path.join(workdir, "tests")) or os.path.exists(os.path.join(workdir, "pytest.ini")) or os.path.exists(os.path.join(workdir, "pyproject.toml")):
            # 跟随编排器解释器（venv），不要硬编码 python3——系统解释器未必装了 pytest
            cmd = (f'& "{sys.executable}" -m pytest -q' if os.name == "nt"
                   else f"{shlex.quote(SYS_PY)} -m pytest -q")
        else:
            cmd = (f'& "{sys.executable}" -m unittest discover'
                   if os.name == "nt"
                   else f"{shlex.quote(SYS_PY)} -m unittest discover")
    argv = (["powershell", "-NoProfile", "-Command",
             ("& " + cmd if cmd.lstrip().startswith('"') else cmd)]
            if os.name == "nt" else ["bash", "-c", cmd])
    try:
        out = _sp.run(argv, cwd=workdir, capture_output=True,
                      text=True, encoding="utf-8", errors="replace",
                      timeout=max(10, min(int(timeout or 180), 600)))
    except _sp.TimeoutExpired:
        return f"测试超时（{timeout}s）：{cmd}"
    except Exception as exc:  # noqa: BLE001
        return f"运行失败：{type(exc).__name__}: {str(exc)[:120]}"
    text_out = ((out.stdout or "") + (out.stderr or "")).strip()
    status = "通过" if out.returncode == 0 else "失败"
    return f"测试{status}（exit={out.returncode}）：{cmd}\n{text_out[-6000:]}"


def t_vps_exec(command: str) -> str:
    """通过 SSH 在远程 Linux VPS 上执行命令（默认只读用途）。"""
    banned = ("rm -rf", "rm -f /", "mkfs", "dd if=", "shutdown", "reboot", "halt",
              "poweroff", "systemctl stop", "systemctl disable", "userdel",
              "passwd", "iptables -f", "ufw disable", "> /etc", "chmod 777 /",
              "docker rm", "docker rmi", "kill -9 1", ":(){")
    if any(b in command.lower() for b in banned):
        return "拒绝执行：命令包含危险操作"
    if not HER_VNC_HOST:
        return "VPS 未配置：请设置 HER_VNC_HOST 和 HER_VNC_SSH_PORT"
    ssh = shutil.which("ssh") or "ssh"
    try:
        out = subprocess.run(
            [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
             "-o", "StrictHostKeyChecking=accept-new",
             "-p", str(HER_VNC_SSH_PORT), f"root@{HER_VNC_HOST}", command],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        return "VPS 命令超时（30秒）"
    except Exception as exc:  # noqa: BLE001
        return f"VPS 连接失败：{type(exc).__name__}: {str(exc)[:160]}"
    text = (out.stdout or "") + (out.stderr or "")
    if out.returncode != 0 and not text:
        return f"VPS 命令失败 rc={out.returncode}"
    return text[-3000:] if text else "(无输出)"


def t_remember(category: str = "", summary: str = "", detail: str = "",
               **kwargs) -> str:
    """记住用户的一件长期信息。兼容 LLM 常用的别名参数名。"""
    merged = {"category": category, "summary": summary, "detail": detail}
    merged.update(kwargs or {})
    merged = _normalize_tool_args("remember", merged)
    category = str(merged.get("category") or "")
    summary = str(merged.get("summary") or "")
    detail = str(merged.get("detail") or "")
    kwargs = {k: v for k, v in merged.items()
              if k not in ("category", "summary", "detail")}
    # LLM 可能把所有内容塞进一个字段
    if not (summary or "").strip() and kwargs:
        for v in kwargs.values():
            if isinstance(v, str) and v.strip():
                summary = v
                break
    # category 中文/别名归一化
    cat_map = {"人物": "people", "地点": "places", "喜欢": "things_you_love",
               "喜欢的事": "things_you_love", "难过": "things_that_hurt",
               "承诺": "promises", "项目": "projects", "工具": "things_you_love",
               "tool": "things_you_love", "tools": "things_you_love"}
    if (category or "").strip() in cat_map:
        category = cat_map[(category or "").strip()]
    try:
        item = add_memory(category, summary, detail, source="voice")
    except Exception as exc:  # noqa: BLE001
        return f"没记住：{exc}"
    update_assistant_profile(summary, detail)
    verb = "已更新记忆" if item.get("updated") else "已记住"
    return f"{verb}（{item['category']}）：{item['summary']}"


MEMORY_CATEGORY_NAMES = {"people": "人物", "places": "地点",
                          "things_you_love": "喜欢的事",
                          "things_that_hurt": "难过的事", "promises": "承诺",
                          "projects": "项目"}


def t_search_conversation(query: str = "", limit: int = 10) -> str:
    """在已保存的对话轮次中搜索关键词。"""
    try:
        n = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        n = 10
    turns = load_conversation_turns()
    q = str(query or "").strip().lower()
    if not q:
        if not turns:
            return "暂无对话记录"
        recent = turns[-n:]
        lines = [f"最近 {len(recent)} 条对话："]
        for t in recent:
            role = "用户" if t.get("role") == "user" else "助手"
            lines.append(f"- {role}：{str(t.get('content', ''))[:160]}")
        return "\n".join(lines)
    hits = []
    for t in turns:
        content = str(t.get("content", ""))
        if q in content.lower():
            hits.append(t)
    if not hits:
        return f"没找到和「{query}」有关的对话（共 {len(turns)} 条）"
    hits = hits[-n:]
    lines = [f"和「{query}」有关的对话（命中 {len(hits)} 条）："]
    for t in hits:
        role = "用户" if t.get("role") == "user" else "助手"
        lines.append(f"- {role}：{str(t.get('content', ''))[:200]}")
    return "\n".join(lines)


def scan_tool_failures(events_path: str = "") -> str:
    """扫描 events.jsonl，汇总工具调用失败次数，便于提前发现问题。"""
    import json as _json
    import os as _os
    if not events_path:
        events_path = _os.path.join(RUN_DIR, "events.jsonl")
    if not _os.path.isfile(events_path):
        return f"未找到事件日志: {events_path}"
    stats = {}
    total = 0
    with open(events_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = _json.loads(line)
            except ValueError:
                continue
            if obj.get("event") != "tool_result":
                continue
            total += 1
            tool = str(obj.get("tool") or "unknown")
            ok = bool(obj.get("ok", True))
            entry = stats.setdefault(tool, {"ok": 0, "fail": 0})
            if ok:
                entry["ok"] += 1
            else:
                entry["fail"] += 1
    if not stats:
        return "事件日志中没有工具调用记录"
    lines = [f"工具调用总计 {total} 次："]
    for tool, entry in sorted(stats.items(),
                             key=lambda kv: kv[1]["fail"], reverse=True):
        lines.append(f"- {tool}: 成功 {entry['ok']}，失败 {entry['fail']}")
    top = max(stats.items(), key=lambda kv: kv[1]["fail"])
    if top[1]["fail"]:
        lines.append(f"失败最多：{top[0]}（{top[1]['fail']} 次）")
    return "\n".join(lines)


def t_recall_memory(query: str = "") -> str:
    items = load_memories()
    if not items:
        return "记忆里还没有内容"
    q = str(query or "").strip()
    terms = _memory_terms(q)
    if terms:
        scored = [(m, _memory_score(m, terms)) for m in items]
        scored = [(m, s) for m, s in scored if s > 0]
        scored.sort(key=lambda p: p[1], reverse=True)
        top = [m for m, _ in scored[:10]]
        if not top:
            return f"没找到和「{q}」有关的记忆（共 {len(items)} 条）"
        touch_memories([m.get("id") for m in top])
        header = f"和「{q}」相关的记忆（命中 {len(top)}/{len(items)} 条）："
    else:
        top = sorted(items, key=_memory_importance, reverse=True)[:20]
        header = f"你的记忆里有 {len(items)} 条："
    lines = []
    for m in top:
        label = MEMORY_CATEGORY_NAMES.get(m.get("category", ""), m.get("category", ""))
        line = f"- [{label}] {m.get('summary', '')}"
        if m.get("detail"):
            line += f"：{m['detail']}"
        lines.append(line)
    return header + "\n" + "\n".join(lines)


def t_inbox_add(sender: str, subject: str, snippet: str = "",
                category: str = "note", vip: bool = False,
                keeper_score: float = 0.6) -> str:
    item = add_inbox(sender, subject, snippet, category, vip, keeper_score)
    if item.get("skipped"):
        return "不留痕模式：没有写入收件箱。"
    return f"已放进收件箱：{item['subject'] or item['snippet']}"


def t_show_canvas(title: str, subtitle: str = "", items=None) -> str:
    if not items:
        return "没有可展示的内容"
    canvas = set_canvas(title, subtitle, items)
    count = len(canvas["cards"][0]["options"]) if canvas["cards"] else 0
    if not count:
        return "没有可展示的有效条目"
    return f"已把 {count} 项放到画布「{canvas['title']}」"


_BROWSER_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)


def _gui_env() -> dict:
    """给 GUI 子进程补齐 X11 环境变量（systemd 用户服务下也能打开窗口）。"""
    env = os.environ.copy()
    if os.name != "nt":
        if not env.get("DISPLAY"):
            env["DISPLAY"] = ":0"
        if not env.get("XAUTHORITY"):
            xauth = os.path.join(os.path.expanduser("~"), ".Xauthority")
            if os.path.isfile(xauth):
                env["XAUTHORITY"] = xauth
    return env


def _browser_exe() -> str:
    """找可用浏览器：Linux 用 Firefox/Chromium，Windows 用 Edge/Chrome。"""
    if os.name != "nt":
        for name in ("firefox", "firefox-esr", "chromium",
                     "chromium-browser", "google-chrome",
                     "microsoft-edge", "microsoft-edge-stable"):
            found = shutil.which(name)
            if found:
                return found
        return shutil.which("xdg-open") or ""
    for name in ("msedge", "msedge.exe"):
        found = shutil.which(name)
        if found:
            return found
    for cand in _BROWSER_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    return ""


def _normalize_url(url: str) -> str:
    u = str(url or "").strip().strip('"\'<>')
    if not u.strip():
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        return u
    if u.startswith(("mailto:", "about:")):
        return u
    return "https://" + u


def t_open_url(url: str) -> str:
    target = _normalize_url(url)
    if not target or " " in target:
        return f"网址无效：{url}"
    if os.name == "nt":
        exe = _browser_exe()
        try:
            if exe:
                subprocess.Popen([exe, target])
            else:
                os.startfile(target)  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            return f"打开网址失败：{exc}"
        cua_activity("打开网址", target)
        return f"已在浏览器打开：{target}"
    cands = []
    exe = _browser_exe()
    if exe:
        cands.append([exe, target])
    xdg = shutil.which("xdg-open")
    if xdg and xdg != exe:
        cands.append([xdg, target])
    if not cands:
        return "打开网址失败：未找到浏览器（firefox/chromium/xdg-open）"
    last = ""
    for argv in cands:
        try:
            proc = subprocess.Popen(argv, env=_gui_env(),
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            try:
                rc = proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                rc = None
            if rc in (None, 0):
                cua_activity("打开网址", target)
                return f"已在浏览器打开：{target}"
            last = f"{argv[0]} 退出码 {rc}"
        except Exception as exc:  # noqa: BLE001
            last = f"{argv[0]}: {exc}"
    return f"打开网址失败：{last[-160:]}"


def t_web_search(query: str, count: int = 5) -> str:
    q = str(query or "").strip()
    if not q:
        return "搜索词为空"
    n = max(1, min(int(count or 5), 10))
    errors = []
    tavily_key = _env_or_reg("TAVILY_API_KEY")
    if tavily_key:
        base = (_env_or_reg("TAVILY_BASE_URL") or "https://api.tavily.com").rstrip("/")
        try:
            body = json.dumps({"api_key": tavily_key, "query": q,
                               "max_results": n, "search_depth": "basic",
                               "include_answer": True}).encode()
            req = urllib.request.Request(base + "/search", data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.load(resp)
            lines = []
            answer = str(data.get("answer") or "").strip()
            if answer:
                lines.append("摘要：" + answer[:400])
            for i, item in enumerate((data.get("results") or [])[:n], 1):
                title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
                link = str(item.get("url") or "").strip()
                snippet = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()[:200]
                lines.append(f"{i}. {title} — {link}" + (f"：{snippet}" if snippet else ""))
            if lines:
                return "\n".join(lines)[:3000]
            errors.append("tavily: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tavily: {type(exc).__name__} {str(exc)[:80]}")
    brave_key = _env_or_reg("BRAVE_API_KEY")
    if brave_key:
        try:
            qs = urllib.parse.urlencode({"q": q, "count": n})
            req = urllib.request.Request(
                "https://api.search.brave.com/res/v1/web/search?" + qs,
                headers={"Accept": "application/json",
                         "X-Subscription-Token": brave_key})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            lines = []
            for i, item in enumerate(((data.get("web") or {}).get("results") or [])[:n], 1):
                title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
                link = str(item.get("url") or "").strip()
                snippet = re.sub(r"\s+", " ",
                                 str(item.get("description") or "")).strip()[:200]
                lines.append(f"{i}. {title} — {link}" + (f"：{snippet}" if snippet else ""))
            if lines:
                return "\n".join(lines)[:3000]
            errors.append("brave: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"brave: {type(exc).__name__} {str(exc)[:80]}")
    # 无 Tavily/Brave 密钥时用 DuckDuckGo HTML（比 Bing RSS 结果相关性更好，避免被污染）
    try:
        data = urllib.parse.urlencode({"q": q}).encode()
        req = urllib.request.Request(
            "https://html.duckduckgo.com/html/",
            data=data,
            headers={"User-Agent": ("Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
                                    "Gecko/20100101 Firefox/128.0"),
                     "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
        import html as _html  # noqa: PLC0415
        # 按单个结果块解析，避免 title/snippet 跨结果错位
        result_blocks = re.split(
            r'<div[^>]*class="[^"]*\bweb-result\b[^"]*"[^>]*>', html, flags=re.I)
        title_re = re.compile(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            re.S | re.I)
        snippet_re = re.compile(
            r'class="result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
            re.S | re.I)
        lines = []
        for block in result_blocks[1:]:
            if len(lines) >= n:
                break
            tm = title_re.search(block)
            if not tm:
                continue
            href, title_html = tm.group(1), tm.group(2)
            title = re.sub(r"\s+", " ", _html.unescape(
                re.sub(r"<[^>]+>", "", title_html))).strip()
            link = _html.unescape(href.strip())
            # 解包 DuckDuckGo 跳转链接
            if "uddg=" in link:
                try:
                    parsed = urllib.parse.urlparse(link)
                    qs2 = urllib.parse.parse_qs(parsed.query)
                    if qs2.get("uddg"):
                        link = urllib.parse.unquote(qs2["uddg"][0])
                except Exception:  # noqa: BLE001
                    pass
            sm = snippet_re.search(block)
            snippet_raw = sm.group(1) if sm else ""
            snippet = re.sub(r"\s+", " ", _html.unescape(
                re.sub(r"<[^>]+>", "", snippet_raw))).strip()[:200]
            if title or link:
                lines.append(f"{len(lines) + 1}. {title} — {link}"
                             + (f"：{snippet}" if snippet else ""))
        if lines:
            return "\n".join(lines)[:3000]
        errors.append("duckduckgo: 空结果")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"duckduckgo: {type(exc).__name__} {str(exc)[:80]}")
    return "搜索失败：" + ("；".join(errors)
                           or "未配置搜索服务（TAVILY_API_KEY / BRAVE_API_KEY）")


def t_read_webpage(url: str) -> str:
    target = _normalize_url(url)
    if not target or " " in target:
        return f"网址无效：{url}"
    try:
        req = urllib.request.Request(
            target,
            headers={"User-Agent": ("Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
                                    "Gecko/20100101 Firefox/128.0"),
                     "Accept": "text/html,application/xhtml+xml",
                     "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                     "Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
        html = raw.decode(charset, errors="replace")
    except Exception as exc:  # noqa: BLE001
        return f"读取网页失败：{type(exc).__name__} {str(exc)[:120]}"
    from html.parser import HTMLParser  # noqa: PLC0415

    class _Extractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.title_parts = []
            self.text_parts = []
            self.skip = 0
            self.in_title = False

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "noscript", "svg"):
                self.skip += 1
            elif tag == "title":
                self.in_title = True
            elif tag in ("p", "br", "li", "div", "h1", "h2", "h3",
                         "h4", "tr", "td", "th"):
                self.text_parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "noscript", "svg"):
                self.skip = max(0, self.skip - 1)
            elif tag == "title":
                self.in_title = False
            if tag in ("p", "li", "div", "h1", "h2", "h3", "h4", "tr"):
                self.text_parts.append("\n")

        def handle_data(self, data):
            if self.skip:
                return
            if self.in_title:
                self.title_parts.append(data)
            else:
                self.text_parts.append(data)

    extractor = _Extractor()
    try:
        extractor.feed(html)
    except Exception:  # noqa: BLE001
        pass
    title = re.sub(r"\s+", " ", "".join(extractor.title_parts)).strip()
    body = re.sub(r"[ \t]+", " ", "".join(extractor.text_parts))
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if not body:
        return f"页面无可读文本：{target}"
    out = []
    if title:
        out.append("标题：" + title[:200])
    out.append("正文：" + body[:3500])
    return "\n".join(out)[:4000]


def t_lightpanda_read(url: str, mode: str = "markdown",
                      max_chars: int = 6000) -> str:
    """用 Lightpanda 读取网页（执行 JS，不渲染画面）。"""
    try:
        text = lightpanda_web.read_page(url, mode=mode, max_chars=max_chars)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL Lightpanda 读页失败：{str(exc)[:200]}"
    cua_activity("Lightpanda 读页", str(url)[:120])
    return text


def t_lightpanda_form(url: str = "", fill=None, click=None, press=None,
                      select=None, wait: str = "", dump: str = "markdown",
                      max_chars: int = 6000) -> str:
    """用 Lightpanda 打开网页并填表/下拉/点击/按键，返回结果页面。"""
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    try:
        session = lightpanda_web.persistent_session()
        out = lightpanda_web.form_page(
            url=url, fill=fill, select=select, click=click, press=press,
            wait=wait, dump=dump, max_chars=max_chars, session=session)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL Lightpanda 网页操作失败：{str(exc)[:200]}"
    cua_activity("Lightpanda 网页操作", str(url or "当前页")[:120])
    return out.get("text") or "完成"


def t_lightpanda_import_cookies(domain: str, profile: str = "") -> str:
    """从 Firefox 导入指定网站的 Cookie 到 Lightpanda 会话（需先在 Firefox 登录）。"""
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    try:
        session = lightpanda_web.persistent_session()
        out = lightpanda_web.import_firefox_cookies(
            domain, profile=profile, session=session)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 导入 Firefox Cookie 失败：{str(exc)[:200]}"
    cua_activity("导入 Firefox Cookie", str(domain)[:120])
    return (f"已从 Firefox 导入 {out['count']} 条 {out['domain']} 的 Cookie，"
            "Lightpanda 现在可以访问登录后的页面。")




def _lingxi_rpc_call(method: str, params=None) -> dict:
    import json as _json
    import urllib.request as _ur
    method = str(method or "").strip()
    if not method:
        return {"error": "method required"}
    if isinstance(params, str):
        params = params.strip()
        if not params:
            params = {}
        else:
            try:
                params = _json.loads(params)
            except Exception:
                return {"error": "params must be JSON object"}
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {"error": "params must be JSON object"}
    body = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                        "params": params}, ensure_ascii=False).encode("utf-8")
    req = _ur.Request("http://127.0.0.1:28116/rpc", data=body,
                      headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _ur.urlopen(req, timeout=30) as resp:
            return _json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def t_lingxi_rpc(method: str, params: str = "") -> str:
    """调用本机灵犀输入法开放 API（JSON-RPC /rpc）。"""
    import json as _json
    result = _lingxi_rpc_call(method, params)
    return _json.dumps(result, ensure_ascii=False)[:8000]


def t_read_files(paths: str) -> str:
    """读取多个本地文本文件，paths 用逗号或换行分隔。"""
    import os as _os
    items = [x.strip() for x in str(paths or "").replace("\n", ",").split(",") if x.strip()]
    if not items:
        return "请提供文件路径"
    out = []
    for pth in items[:20]:
        try:
            with open(pth, "r", encoding=_detect_text_encoding(pth), errors="replace") as fh:
                data = fh.read(4000)
            out.append(f"===== {pth} =====\n{data}")
        except Exception as exc:  # noqa: BLE001
            out.append(f"===== {pth} =====\n读取失败：{type(exc).__name__}: {str(exc)[:120]}")
    return "\n\n".join(out)[:12000]


def t_file_replace(path: str, old: str, new: str, all_occurrences: bool = False) -> str:
    """在本地文本文件中精确替换字符串。"""
    _pe = _check_path(path)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(path):
        return f"受保护路径，已拒绝写入：{path}"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except Exception as exc:  # noqa: BLE001
        return f"读取失败：{type(exc).__name__}: {str(exc)[:120]}"
    if old not in data:
        return "未找到要替换的原文"
    if all_occurrences:
        count = data.count(old)
        data = data.replace(old, new)
    else:
        count = 1
        data = data.replace(old, new, 1)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(data)
    except Exception as exc:  # noqa: BLE001
        return f"写入失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已替换 {count} 处：{path}"


def _tool_result(data: dict) -> object:
    """返回可按字典使用、同时支持子串判断的结构化工具结果。"""
    import json as _json
    text = _json.dumps(data, ensure_ascii=False)

    class _ToolResult(dict):
        def __init__(self, payload):
            super().__init__(payload if isinstance(payload, dict) else {})
            self._text = _json.dumps(
                payload if isinstance(payload, dict) else {}, ensure_ascii=False)

        def __str__(self):
            return self._text

        def __repr__(self):
            return self._text

        def __contains__(self, item):
            if isinstance(item, str) and item in self._text:
                return True
            return super().__contains__(item)

    return _ToolResult(data)


def t_edit_file(path: str, edits: str = "") -> object:
    """按 JSON 数组编辑文件：edits=[{"old":"...","new":"...","all":false}]。"""
    import json as _json
    pth = str(path or "").strip()
    _pe = _check_path(pth)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(pth):
        return f"受保护路径，已拒绝写入：{pth}"
    if not pth or not os.path.isfile(pth):
        return f"文件不存在: {pth}"
    try:
        items = _json.loads(edits) if str(edits or "").strip() else []
    except ValueError as exc:
        return f"edits JSON 无效：{exc}"
    if not isinstance(items, list):
        return "edits 必须是 JSON 数组"
    if not items:
        return "edits 为空"
    try:
        with open(pth, "r", encoding=_detect_text_encoding(pth), errors="replace") as fh:
            data = fh.read()
    except Exception as exc:  # noqa: BLE001
        return f"读取失败：{type(exc).__name__}: {str(exc)[:120]}"
    original = data
    changes = []
    change_ops = []
    ops = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return f"第 {i+1} 项不是对象"
        old = item.get("old")
        new = item.get("new")
        if not isinstance(old, str) or not isinstance(new, str):
            return f"第 {i+1} 项缺少 old/new 字符串"
        if old not in data:
            return f"第 {i+1} 项未找到原文：{old[:60]}"
        if item.get("all"):
            positions = []
            if old == "":
                positions = list(range(len(data) + 1))
            else:
                start = 0
                while True:
                    j = data.find(old, start)
                    if j < 0:
                        break
                    positions.append(j)
                    start = j + len(old)
        else:
            positions = [data.find(old)]
        changes.append({"old": old, "new": new,
                        "occurrences": len(positions),
                        "old_line": 1, "new_line": 1})
        delta_each = len(new) - len(old)
        shift_in_item = 0
        first_op = None
        for raw_pos in positions:
            pos = raw_pos + shift_in_item
            orig_pos = pos
            for op in ops:
                if op["pos"] < pos:
                    orig_pos -= op["delta"]
            for op in ops:
                if op["pos"] >= pos:
                    op["pos"] += delta_each
            op = {"pos": pos, "delta": delta_each, "orig_pos": orig_pos}
            ops.append(op)
            if first_op is None:
                first_op = op
            data = data[:pos] + new + data[pos + len(old):]
            shift_in_item += delta_each
        change_ops.append(first_op)
    final = data
    for change, op in zip(changes, change_ops):
        change["old_line"] = original.count("\n", 0, op["orig_pos"]) + 1
        change["new_line"] = final.count("\n", 0, op["pos"]) + 1
    try:
        with open(pth, "w", encoding="utf-8") as fh:
            fh.write(data)
    except Exception as exc:  # noqa: BLE001
        return f"写入失败：{type(exc).__name__}: {str(exc)[:120]}"
    if _her_accept_rate_enabled():
        _her_accept_rate_record(edit=True)
    try:
        _her_code_panel_set(
            pth, "",
            [{"old": c["old"], "new": c["new"],
              "occurrences": c["occurrences"],
              "old_line": c["old_line"],
              "new_line": c["new_line"]} for c in changes],
            "edit")
    except Exception:  # noqa: BLE001
        pass
    old_summary = changes[0]["old"].strip().splitlines()[0][:60] if changes else ""
    new_summary = changes[0]["new"].strip().splitlines()[0][:60] if changes else ""
    if len(changes) == 1:
        change_summary = f"将“{old_summary}”改为“{new_summary}”"
    else:
        change_summary = f"批量编辑 {len(changes)} 处"
    return _tool_result({
        "ok": True,
        "output": f"已编辑 {len(items)} 处：{pth}",
        "change_summary": change_summary,
        "changes": len(changes),
        "diff": [{"path": pth, "old": c["old"], "new": c["new"],
                  "occurrences": c["occurrences"],
                  "old_line": c["old_line"], "new_line": c["new_line"]}
                 for c in changes],
    })


def t_tree(path: str = ".", max_depth: int = 3) -> str:
    base = path or "."
    if not os.path.isdir(base):
        return f"目录不存在：{base}"
    try:
        depth = max(1, min(int(max_depth or 3), 8))
    except Exception:  # noqa: BLE001
        depth = 3
    skip = {".git", "node_modules", "__pycache__", ".venv", "dist", "build"}
    lines = [base]
    def walk(cur, level):
        if level >= depth:
            return
        try:
            names = sorted(os.listdir(cur))
        except OSError:
            return
        for name in names:
            if name in skip:
                continue
            full = os.path.join(cur, name)
            indent = "  " * (level + 1)
            if os.path.isdir(full) and not os.path.islink(full):
                lines.append(f"{indent}{name}/")
                walk(full, level + 1)
            else:
                lines.append(f"{indent}{name}")
    walk(base, 0)
    return "\n".join(lines)[:8000]


def _path_policy_file() -> str:
    return os.path.join(RUN_DIR, "path_allowlist.json")


def _path_policy_audit_file() -> str:
    return os.path.join(RUN_DIR, "path_policy_audit.log")


def _default_allowed_roots() -> list[str]:
    return [os.path.abspath("."), os.path.abspath(tempfile.gettempdir()),
            os.path.abspath(RUN_DIR), os.path.abspath(os.path.expanduser("~"))]


def _load_path_policy_roots() -> list[str]:
    fp = _path_policy_file()
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            return []
        return [os.path.abspath(str(x)) for x in data if str(x).strip()]
    except Exception:  # noqa: BLE001
        return []


def _save_path_policy_roots(roots: list[str]) -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(_path_policy_file(), "w", encoding="utf-8") as fh:
        json.dump(sorted(set(roots)), fh, ensure_ascii=False, indent=2)


def _audit_path_policy(action: str, path: str, result: str) -> None:
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(_path_policy_audit_file(), "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now(timezone.utc).isoformat()} {action} {path} {result}\n")
    except OSError:
        pass


def _env_roots() -> list[str]:
    raw = os.environ.get("HER_ALLOWED_PATHS", "")
    return [os.path.abspath(x.strip()) for x in raw.split(os.pathsep) if x.strip()]


def _allowed_roots() -> list[str]:
    env = _env_roots()
    if env:
        return env
    file_roots = _load_path_policy_roots()
    if file_roots:
        return file_roots
    return _default_allowed_roots()


def _check_path(path: str) -> str | None:
    pth = str(path or "").strip()
    if not pth:
        return "路径为空"
    try:
        rp = os.path.realpath(pth)
    except Exception as exc:  # noqa: BLE001
        return f"路径解析失败：{type(exc).__name__}"
    for root in _allowed_roots():
        if rp == root or rp.startswith(root + os.sep):
            return None
    return f"路径不在允许范围内：{pth}"


def _her_protect_writes_enabled() -> bool:
    """受保护写入开关：默认关闭，可通过环境变量或全局开关启用。"""
    raw = str(os.environ.get("HER_PROTECT_WRITES", "")).strip().lower()
    if raw in ("1", "true", "on", "yes", "y"):
        return True
    g = globals().get("_HER_PROTECT_WRITES")
    if isinstance(g, dict):
        return bool(g.get("on"))
    if isinstance(g, bool):
        return g
    return False


_HER_PROTECT_WRITES = {"on": False}


def _is_protected_write_path(path: str) -> bool:
    """只读判断：路径是否命中受保护的测试/路径模式。"""
    pth = str(path or "").strip()
    if not pth:
        return False
    try:
        rp = os.path.realpath(pth)
    except Exception:  # noqa: BLE001
        rp = os.path.abspath(pth)
    name = os.path.basename(rp)
    import fnmatch as _fn
    patterns = ["test_*.py", "*_test.py"]
    env_patterns = str(os.environ.get("HER_PROTECTED_WRITE_PATTERNS", "")).strip()
    if env_patterns:
        patterns.extend(x.strip() for x in env_patterns.split(",") if x.strip())
    if any(_fn.fnmatch(name, pat) for pat in patterns):
        return True
    return False


def _her_accept_rate_enabled() -> bool:
    raw = str(os.environ.get("HER_ACCEPT_RATE_TRACK", "")).strip().lower()
    if raw in ("1", "true", "on", "yes", "y"):
        return True
    g = globals().get("_HER_ACCEPT_RATE")
    if isinstance(g, dict):
        return bool(g.get("on"))
    return False


_HER_ACCEPT_RATE = {"on": False, "edits": 0, "passed": 0, "pending": 0}


def _her_accept_rate_record(edit: bool = False, passed: bool = False) -> None:
    """记录 accept_rate 计数；仅当后续测试通过时才计为 accepted。

    - edit=True：记录一次编辑轮次（edits+1，pending+1）。
    - passed=True：仅当存在待验收的编辑轮次时，将其计入 passed，并清空 pending；
      没有前置编辑的测试通过不计入 accept_rate。
    """
    if edit:
        _HER_ACCEPT_RATE["edits"] = int(_HER_ACCEPT_RATE.get("edits", 0)) + 1
        _HER_ACCEPT_RATE["pending"] = int(_HER_ACCEPT_RATE.get("pending", 0)) + 1
    if passed:
        pending = int(_HER_ACCEPT_RATE.get("pending", 0) or 0)
        if pending > 0:
            _HER_ACCEPT_RATE["passed"] = int(_HER_ACCEPT_RATE.get("passed", 0) or 0) + pending
            _HER_ACCEPT_RATE["pending"] = 0


def _her_accept_rate() -> float:
    edits = int(_HER_ACCEPT_RATE.get("edits", 0) or 0)
    passed = int(_HER_ACCEPT_RATE.get("passed", 0) or 0)
    if edits <= 0:
        return 0.0
    return round(passed / edits, 4)


def _her_failure_escalation_enabled() -> bool:
    raw = str(os.environ.get("HER_FAILURE_ESCALATION", "")).strip().lower()
    if raw in ("1", "true", "on", "yes", "y"):
        return True
    g = globals().get("_HER_FAILURE_ESCALATION")
    if isinstance(g, dict):
        return bool(g.get("on"))
    return False


_HER_FAILURE_ESCALATION = {"on": False}


def _her_sash_compress_enabled() -> bool:
    raw = str(os.environ.get("HER_SASH_COMPRESS", "")).strip().lower()
    if raw in ("1", "true", "on", "yes", "y"):
        return True
    g = globals().get("_HER_SASH_COMPRESS")
    if isinstance(g, dict):
        return bool(g.get("on"))
    return False


_HER_SASH_COMPRESS = {"on": False}

try:  # 优先包内导入；脚本直跑时按文件加载，避免被 AGENT_ROOT 同名实验模块遮蔽
    from .sash_memory import compress as _sash_compress_impl
except ImportError:
    try:
        import importlib.util as _ilu  # noqa: PLC0415
        _spec = _ilu.spec_from_file_location(
            "trae_sash_memory", os.path.join(HERE, "sash_memory.py"))
        _sash_mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_sash_mod)
        _sash_compress_impl = _sash_mod.compress
    except Exception:  # noqa: BLE001
        def _sash_compress_impl(messages, **kwargs):
            return [dict(m) if isinstance(m, dict) else {"role": "user", "content": str(m)}
                    for m in (messages or [])]


def _her_sash_compress(messages, **kwargs):
    """只读 SASH 上下文压缩：返回新列表，不修改输入。"""
    try:
        return _sash_compress_impl(messages, **kwargs)
    except Exception:  # noqa: BLE001
        return [dict(m) if isinstance(m, dict) else {"role": "user", "content": str(m)}
                for m in (messages or [])]


sash_compress = _her_sash_compress
_sash_compress = _her_sash_compress



def t_path_policy(action: str = "list", path: str = "") -> str:
    act = str(action or "list").strip().lower()
    env = _env_roots()
    if env:
        roots = env
        source = "env (HER_ALLOWED_PATHS)"
    else:
        file_roots = _load_path_policy_roots()
        roots = file_roots if file_roots else _default_allowed_roots()
        source = "file" if file_roots else "default"
    if act == "list":
        lines = [f"来源: {source}", "允许根目录:"]
        lines.extend(f"- {r}" for r in roots)
        audit = _path_policy_audit_file()
        if os.path.isfile(audit):
            lines.append("最近审计:")
            try:
                with open(audit, "r", encoding="utf-8") as fh:
                    tail = fh.readlines()[-5:]
                lines.extend(x.rstrip() for x in tail)
            except OSError:
                pass
        return "\n".join(lines)
    if env:
        return "环境变量 HER_ALLOWED_PATHS 生效时不能通过工具修改，请修改环境变量后重启。"
    if act == "add":
        pth = os.path.abspath(str(path or "").strip())
        if not pth or not os.path.isdir(pth):
            return f"目录不存在: {pth}"
        base = _load_path_policy_roots() or _default_allowed_roots()
        if pth in base:
            return f"已存在: {pth}"
        base.append(pth)
        _save_path_policy_roots(base)
        _audit_path_policy("add", pth, "ok")
        return f"已添加: {pth}"
    if act == "remove":
        pth = os.path.abspath(str(path or "").strip())
        base = _load_path_policy_roots() or _default_allowed_roots()
        if pth not in base:
            return f"不在列表中: {pth}"
        base = [r for r in base if r != pth]
        _save_path_policy_roots(base)
        _audit_path_policy("remove", pth, "ok")
        return f"已移除: {pth}"
    return "未知操作，支持 list/add/remove"

def t_copy_file(src: str, dst: str, overwrite: bool = False) -> str:
    import shutil as _sh
    _pe = _check_path(dst)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(dst):
        return f"受保护路径，已拒绝写入：{dst}"
    if not src or not os.path.isfile(src):
        return f"源文件不存在：{src}"
    if os.path.abspath(src) == os.path.abspath(dst):
        return "源路径和目标路径相同"
    if os.path.exists(dst) and not overwrite:
        return f"目标已存在（需 overwrite=true）：{dst}"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
        _sh.copy2(src, dst)
    except Exception as exc:  # noqa: BLE001
        return f"复制失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已复制：{src} -> {dst}"


def t_move_file(src: str, dst: str, overwrite: bool = False) -> str:
    import shutil as _sh
    _pe = _check_path(dst)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(dst):
        return f"受保护路径，已拒绝写入：{dst}"
    if not src or not os.path.exists(src):
        return f"源不存在：{src}"
    if os.path.abspath(src) == os.path.abspath(dst):
        return "源路径和目标路径相同"
    if os.path.exists(dst) and not overwrite:
        return f"目标已存在（需 overwrite=true）：{dst}"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
        _sh.move(src, dst)
    except Exception as exc:  # noqa: BLE001
        return f"移动失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已移动：{src} -> {dst}"


def t_delete_file(path: str, confirm: bool = False) -> str:
    if not confirm:
        return "需要 confirm=true 才能删除"
    _pe = _check_path(path)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(path):
        return f"受保护路径，已拒绝写入：{path}"
    if not path or not os.path.exists(path):
        return f"路径不存在：{path}"
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            import shutil as _sh
            _sh.rmtree(path)
        else:
            os.remove(path)
    except Exception as exc:  # noqa: BLE001
        return f"删除失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已删除：{path}"


def t_read_binary_file(path: str, offset: int = 0, max_bytes: int = 1048576) -> str:
    pth = str(path or "").strip()
    if not pth or not os.path.isfile(pth):
        return f"文件不存在: {pth}"
    try:
        size = os.path.getsize(pth)
        off = max(0, int(offset or 0))
        limit = max(1, min(int(max_bytes or 1048576), 5 * 1024 * 1024))
        with open(pth, "rb") as fh:
            fh.seek(off)
            data = fh.read(limit)
        import base64 as _b64, hashlib as _hl
        return (f"大小={size} 字节，偏移={off}，读取={len(data)} 字节，sha256={_hl.sha256(data).hexdigest()}\n"
                f"base64={_b64.b64encode(data).decode('ascii')}")
    except Exception as exc:  # noqa: BLE001
        return f"读取失败：{type(exc).__name__}: {str(exc)[:120]}"


def t_write_binary_file(path: str, base64_content: str = "", overwrite: bool = False, append: bool = False) -> str:
    pth = str(path or "").strip()
    if not pth:
        return "请提供路径"
    _pe = _check_path(pth)
    if _pe:
        return _pe
    if _her_protect_writes_enabled() and _is_protected_write_path(pth):
        return f"受保护路径，已拒绝写入：{pth}"
    if os.path.exists(pth) and not overwrite and not append:
        return f"目标已存在（需 overwrite=true）：{pth}"
    text = str(base64_content or "")
    # strip whitespace to allow chunked/streamed base64
    text = "".join(text.split())
    import base64 as _b64
    import binascii as _bin
    mode = "ab" if append else "wb"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(pth)) or ".", exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        return f"写入失败：{type(exc).__name__}: {str(exc)[:120]}"
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    total = 0
    chunk_size = 4096
    b64_error = None
    write_error = None
    try:
        with open(pth, mode) as fh:
            for i in range(0, len(padded), chunk_size):
                try:
                    raw = _b64.b64decode(padded[i:i + chunk_size], validate=True)
                except (ValueError, _bin.Error) as exc:
                    b64_error = exc
                    break
                fh.write(raw)
                total += len(raw)
    except Exception as exc:  # noqa: BLE001
        write_error = exc
    if b64_error is not None or write_error is not None:
        if not append:
            try:
                os.remove(pth)
            except OSError:
                pass
        if b64_error is not None:
            return f"base64 解码失败：{type(b64_error).__name__}: {str(b64_error)[:120]}"
        return f"写入失败：{type(write_error).__name__}: {str(write_error)[:120]}"
    return f"已写入二进制文件：{pth}（{total} 字节）"


def t_diff_files(path1: str, path2: str) -> str:
    import difflib as _dl
    for pth in (path1, path2):
        if not pth or not os.path.isfile(pth):
            return f"文件不存在: {pth}"
    try:
        with open(path1, "r", encoding=_detect_text_encoding(path1), errors="replace") as fh:
            a = fh.read().splitlines()
        with open(path2, "r", encoding=_detect_text_encoding(path2), errors="replace") as fh:
            b = fh.read().splitlines()
    except Exception as exc:  # noqa: BLE001
        return f"读取失败：{type(exc).__name__}: {str(exc)[:120]}"
    diff = _dl.unified_diff(a, b, fromfile=path1, tofile=path2, lineterm="")
    out = "\n".join(diff)
    return out[-8000:] if out.strip() else "(无差异)"


def t_dir_size(path: str = ".") -> str:
    base = path or "."
    if not os.path.isdir(base):
        return f"目录不存在：{base}"
    total = 0
    count = 0
    for root, dirs, files in os.walk(base):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
                count += 1
            except OSError:
                pass
    return f"{base}: {count} 个文件，{total/1024/1024:.2f} MB"


def t_chmod(path: str, mode: str = "") -> str:
    pth = str(path or "").strip()
    _pe = _check_path(pth)
    if _pe:
        return _pe
    if not pth or not os.path.exists(pth):
        return f"路径不存在：{pth}"
    try:
        os.chmod(pth, int(mode, 8))
    except Exception as exc:  # noqa: BLE001
        return f"chmod 失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已修改权限：{pth} -> {mode}"


def t_archive(action: str = "list", archive: str = "", files: str = "", dest: str = "") -> str:
    import zipfile as _zip, tarfile as _tar, shutil as _sh
    act = str(action or "list").strip().lower()
    if act == "create":
        if not archive:
            return "请提供 archive 路径"
        items = [x.strip() for x in str(files or "").replace("\n", ",").split(",") if x.strip()]
        if not items:
            return "请提供 files"
        try:
            if archive.endswith(".zip"):
                with _zip.ZipFile(archive, "w", _zip.ZIP_DEFLATED) as zf:
                    for item in items:
                        if os.path.isdir(item):
                            for root, _, fs in os.walk(item):
                                for f in fs:
                                    full = os.path.join(root, f)
                                    zf.write(full, os.path.relpath(full, os.path.dirname(archive) or "."))
                        else:
                            zf.write(item, os.path.basename(item))
            else:
                mode = "w:gz" if archive.endswith((".tar.gz", ".tgz")) else "w"
                with _tar.open(archive, mode) as tf:
                    for item in items:
                        tf.add(item, arcname=os.path.basename(item))
        except Exception as exc:  # noqa: BLE001
            return f"创建归档失败：{type(exc).__name__}: {str(exc)[:120]}"
        return f"已创建归档：{archive}"
    if act == "extract":
        if not archive or not os.path.isfile(archive):
            return f"归档不存在：{archive}"
        target = dest or "."
        os.makedirs(target, exist_ok=True)
        real_target = os.path.realpath(target)
        try:
            if archive.endswith(".zip"):
                with _zip.ZipFile(archive) as zf:
                    for member in zf.infolist():
                        member_path = os.path.realpath(os.path.join(real_target, member.filename))
                        if not (member_path == real_target or member_path.startswith(real_target + os.sep)):
                            return f"拒绝解压：路径穿越 {member.filename}"
                        if member.is_dir():
                            os.makedirs(member_path, exist_ok=True)
                        else:
                            os.makedirs(os.path.dirname(member_path), exist_ok=True)
                            with zf.open(member) as src, open(member_path, "wb") as dst:
                                _sh.copyfileobj(src, dst)
            else:
                with _tar.open(archive) as tf:
                    for member in tf.getmembers():
                        if member.issym() or member.islnk() or member.isdev():
                            return f"拒绝解压：不安全成员类型 {member.name}"
                        member_path = os.path.realpath(os.path.join(real_target, member.name))
                        if not (member_path == real_target or member_path.startswith(real_target + os.sep)):
                            return f"拒绝解压：路径穿越 {member.name}"
                        tf.extract(member, path=real_target, filter="data" if hasattr(tf, "extract") else None)
        except Exception as exc:  # noqa: BLE001
            return f"解压失败：{type(exc).__name__}: {str(exc)[:120]}"
        return f"已解压到：{target}"
    if act == "list":
        if not archive or not os.path.isfile(archive):
            return f"归档不存在：{archive}"
        try:
            if archive.endswith(".zip"):
                with _zip.ZipFile(archive) as zf:
                    return "\n".join(zf.namelist())[:8000]
            with _tar.open(archive) as tf:
                return "\n".join(tf.getnames())[:8000]
        except Exception as exc:  # noqa: BLE001
            return f"读取归档失败：{type(exc).__name__}: {str(exc)[:120]}"
    return "action 支持 create/extract/list"


def t_http_request(url: str, method: str = "GET", headers: str = "", body: str = "", timeout: int = 30) -> str:
    import urllib.request as _ur, urllib.error as _ue, json as _json
    u = str(url or "").strip()
    if not u:
        return "请提供 URL"
    try:
        hdrs = _json.loads(headers) if str(headers or "").strip() else {}
    except Exception:  # noqa: BLE001
        return "headers JSON 无效"
    if not isinstance(hdrs, dict):
        return "headers 必须是 JSON 对象"
    data = body.encode("utf-8") if body else None
    req = _ur.Request(u, data=data, method=str(method or "GET").upper())
    for k, v in hdrs.items():
        req.add_header(str(k), str(v))
    try:
        with _ur.urlopen(req, timeout=max(1, min(int(timeout or 30), 120))) as resp:
            raw = resp.read(20000)
            text_out = raw.decode("utf-8", errors="replace")
            return f"HTTP {resp.status}\n{text_out}"
    except _ue.HTTPError as exc:
        try:
            body_out = exc.read(20000).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            body_out = ""
        return f"HTTP {exc.code}\n{body_out}"
    except Exception as exc:  # noqa: BLE001
        return f"请求失败：{type(exc).__name__}: {str(exc)[:160]}"


def t_http_download(url: str, dest: str = "", headers=None, resume: bool = False,
                    retries: int = 3, timeout: int = 30, max_bytes: int = 0,
                    sha256: str = "") -> str:
    u = str(url or "").strip()
    pth = str(dest or "").strip()
    if not u:
        return "请提供 URL"
    if not pth:
        return "请提供目标路径"
    _pe = _check_path(pth)
    if _pe:
        return _pe
    import urllib.request as _ur, shutil as _shutil, time as _time, hashlib as _hashlib
    hdrs = {str(k): str(v) for k, v in (headers or {}).items()} if isinstance(headers, dict) else {}
    resume = bool(resume)
    retries = max(1, min(int(retries or 3), 10))
    to = max(1, min(int(timeout or 30), 300))
    max_bytes = max(0, int(max_bytes or 0))
    expected_sha = str(sha256 or "").strip().lower()
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(pth)) or ".", exist_ok=True)
            start = os.path.getsize(pth) if (resume and os.path.exists(pth)) else 0
            req_headers = dict(hdrs)
            if start > 0:
                req_headers["Range"] = f"bytes={start}-"
            req = _ur.Request(u, headers=req_headers)
            try:
                resp_cm = _ur.urlopen(req, timeout=to)
            except _ur.HTTPError as exc:
                if exc.code == 304:
                    return f"未修改：{pth}"
                raise
            with resp_cm as resp:
                if start > 0 and getattr(resp, "status", 200) == 206:
                    mode = "ab"
                    tmp_path = pth
                elif start > 0:
                    mode = "wb"
                    tmp_path = pth
                    start = 0
                else:
                    mode = "wb"
                    tmp_path = pth + ".part"
                digest = _hashlib.sha256()
                if mode == "ab" and os.path.exists(pth):
                    # hash existing prefix
                    with open(pth, "rb") as pf:
                        for chunk in iter(lambda: pf.read(65536), b""):
                            digest.update(chunk)
                total = start
                with open(tmp_path, mode) as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        if max_bytes and total + len(chunk) > max_bytes:
                            raise ValueError("超过大小限制")
                        fh.write(chunk)
                        digest.update(chunk)
                        total += len(chunk)
                if tmp_path != pth:
                    os.replace(tmp_path, pth)
            if expected_sha and digest.hexdigest() != expected_sha:
                try:
                    os.remove(pth)
                except OSError:
                    pass
                return f"校验失败：SHA256 不匹配（实际 {digest.hexdigest()}）"
            size = os.path.getsize(pth)
            return f"已下载：{pth}（{size} 字节）"
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if not resume:
                for cand in (pth, pth + ".part"):
                    try:
                        os.remove(cand)
                    except FileNotFoundError:
                        pass
            if attempt < retries:
                _time.sleep(min(2 * attempt, 5))
    return f"下载失败：{type(last_err).__name__}: {str(last_err)[:160]}"


def t_pdf_text(path: str, max_chars: int = 8000) -> str:
    pth = str(path or "").strip()
    if not pth or not os.path.isfile(pth):
        return f"文件不存在: {pth}"
    # 优先 pdftotext
    import subprocess as _sp, shutil as _sh
    if _sh.which("pdftotext"):
        try:
            out = _sp.run(["pdftotext", "-layout", pth, "-"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            text_out = out.stdout or ""
            if text_out.strip():
                return text_out[:max_chars]
        except Exception:  # noqa: BLE001
            pass
    try:
        from pypdf import PdfReader as _PR
    except Exception:  # noqa: BLE001
        try:
            from PyPDF2 import PdfReader as _PR
        except Exception:  # noqa: BLE001
            return "未安装 PDF 文本提取工具"
    try:
        reader = _PR(pth)
        parts = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001
                pass
        text_out = "\n".join(parts)
        return text_out[:max_chars] if text_out.strip() else "(无文本)"
    except Exception as exc:  # noqa: BLE001
        return f"PDF 提取失败：{type(exc).__name__}: {str(exc)[:120]}"


def t_query_file(path: str, query: str = "") -> str:
    pth = str(path or "").strip()
    if not pth or not os.path.isfile(pth):
        return f"文件不存在: {pth}"
    q = str(query or "").strip()
    try:
        if pth.endswith((".yaml", ".yml")):
            try:
                import yaml as _yaml
                data = _yaml.safe_load(open(pth, "r", encoding="utf-8"))
            except Exception:  # noqa: BLE001
                return "未安装 PyYAML"
        else:
            import json as _json
            with open(pth, "r", encoding=_detect_text_encoding(pth), errors="replace") as fh:
                data = _json.load(fh)
    except Exception as exc:  # noqa: BLE001
        return f"解析失败：{type(exc).__name__}: {str(exc)[:120]}"
    if not q:
        import json as _json
        return _json.dumps(data, ensure_ascii=False)[:8000]
    # simple dot path
    cur = data
    for part in q.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return f"路径不存在：{q}"
    import json as _json
    if isinstance(cur, (dict, list)):
        return _json.dumps(cur, ensure_ascii=False)[:8000]
    return str(cur)[:8000]


def t_git_worktree(action: str = "list", path: str = ".", branch: str = "", dest: str = "", confirm: bool = False) -> str:
    _p = _resolve_dir(path, "")
    act = str(action or "list").strip().lower()
    if act == "list":
        return _git_run(["worktree", "list"], _p)
    if act == "add":
        if not confirm:
            return "需要 confirm=true 才能添加 worktree"
        if not dest:
            return "请提供 dest"
        args = ["worktree", "add", dest]
        if branch:
            args.append(branch)
        return _git_run(args, _p)
    if act == "remove":
        if not confirm:
            return "需要 confirm=true 才能移除 worktree"
        if not dest:
            return "请提供 dest"
        return _git_run(["worktree", "remove", dest], _p)
    return "action 支持 list/add/remove"


def t_network_check(host: str, port: int = 0, timeout: int = 5) -> str:
    import socket as _sock
    h = str(host or "").strip()
    if not h:
        return "请提供 host"
    if port:
        try:
            with _sock.create_connection((h, int(port)), timeout=max(1, min(int(timeout or 5), 30))) as s:
                return f"{h}:{port} 可连接"
        except Exception as exc:  # noqa: BLE001
            return f"{h}:{port} 连接失败：{type(exc).__name__}: {str(exc)[:120]}"
    # ping via system if available
    import shutil as _sh, subprocess as _sp
    ping = _sh.which("ping")
    if ping:
        try:
            out = _sp.run([ping, "-c", "1", "-W", str(timeout), h], capture_output=True, text=True, timeout=timeout+2)
            text_out = (out.stdout or "") + (out.stderr or "")
            return text_out[-2000:] if text_out.strip() else "(无输出)"
        except Exception as exc:  # noqa: BLE001
            return f"ping 失败：{type(exc).__name__}: {str(exc)[:120]}"
    return "未找到 ping 命令"


def t_sqlite_query(db: str, sql: str, params: str = "") -> str:
    import sqlite3 as _sq, json as _json
    dbp = str(db or "").strip()
    if not dbp or not os.path.isfile(dbp):
        return f"数据库不存在: {dbp}"
    statement = str(sql or "").strip()
    if not statement:
        return "请提供 SQL"
    upper = statement.upper().lstrip()
    if not upper.startswith(("SELECT", "PRAGMA", "WITH", "EXPLAIN")):
        return "仅允许只读查询（SELECT/PRAGMA/WITH/EXPLAIN）"
    try:
        params_obj = _json.loads(params) if str(params or "").strip() else []
    except Exception:  # noqa: BLE001
        return "params JSON 无效"
    if not isinstance(params_obj, (list, tuple, dict)):
        return "params 必须是数组或对象"
    try:
        conn = _sq.connect(f"file:{dbp}?mode=ro", uri=True)
    except Exception:  # noqa: BLE001
        try:
            conn = _sq.connect(dbp)
        except Exception as exc:  # noqa: BLE001
            return f"打开数据库失败：{type(exc).__name__}: {str(exc)[:120]}"
    try:
        cur = conn.execute(statement, params_obj)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(1000)
        out = {"columns": cols, "rows": rows, "count": len(rows)}
        return _json.dumps(out, ensure_ascii=False)[:8000]
    except Exception as exc: # noqa: BLE001
        return f"查询失败：{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def t_list_files(path: str = ".", pattern: str = "*") -> str:
    """列出目录中的文件/文件夹，pattern 为 glob（如 *.py）。"""
    import glob as _glob
    import os as _os
    base = path or "."
    if not _os.path.isdir(base):
        return f"目录不存在：{base}"
    try:
        matches = sorted(_glob.glob(_os.path.join(base, pattern)))[:200]
    except Exception as exc:  # noqa: BLE001
        return f"列出失败：{type(exc).__name__}: {str(exc)[:120]}"
    if not matches:
        return f"{base} 下没有匹配 {pattern} 的文件"
    lines = []
    for m in matches:
        kind = "dir" if _os.path.isdir(m) else "file"
        lines.append(f"{kind} {m}")
    return "\n".join(lines)[:8000]


def t_code_search(pattern: str, path: str = ".", file_glob: str = "") -> str:
    """在目录中按文本搜索代码（grep）。"""
    import subprocess as _sp
    base = path or "."
    cmd = ["grep", "-rn", "--exclude-dir=.git", "-m", "5"]
    if file_glob:
        cmd += ["--include", file_glob]
    cmd += [pattern, base]
    try:
        out = _sp.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=30)
    except Exception as exc:  # noqa: BLE001
        return f"搜索失败：{type(exc).__name__}: {str(exc)[:120]}"
    text = (out.stdout or "") + (out.stderr or "")
    if not text.strip():
        return "没有匹配"
    return text[:8000]


def t_fetch_url(url: str) -> str:
    """抓取 URL 的原始文本内容（HTML/JSON/文本）。"""
    import urllib.request as _ur
    target = str(url or "").strip()
    if not target:
        return "请提供 URL"
    try:
        req = _ur.Request(target, headers={"User-Agent": "Mozilla/5.0"})
        with _ur.urlopen(req, timeout=25) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
    except Exception as exc:  # noqa: BLE001
        return f"抓取失败：{type(exc).__name__}: {str(exc)[:120]}"
    return text[:8000]




_BG_PROCS = {}
_BG_LOCK = __import__("threading").RLock()
_BG_NEXT_ID = 1
_BG_MAX_RUNNING = 8
_BG_MAX_ENTRIES = 100
def _pid_alive(pid: int) -> bool:
    import sys as _sys
    if _sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _pid_state(pid) -> str | None:
    if not pid:
        return None
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        idx = data.rfind(")")
        fields = data[idx + 1:].split()
        if fields:
            return fields[0]
    except Exception:  # noqa: BLE001
        return None
    return None


def _pid_running(pid) -> bool:
    if not _pid_alive(pid):
        return False
    state = _pid_state(pid)
    # Z = zombie, already finished
    if state == "Z":
        return False
    return True


_BG_REGISTRY_FILE = os.path.join(RUN_DIR, "process_registry.json")


def _bg_persist_locked() -> None:
    try:
        os.makedirs(os.path.dirname(_BG_REGISTRY_FILE), exist_ok=True)
        data = []
        for key, info in _BG_PROCS.items():
            proc = info.get("proc")
            pid = getattr(proc, "pid", info.get("pid"))
            data.append({
                "key": key,
                "pid": pid,
                "pid_start": _proc_start_token(pid),
                "command": info.get("command", ""),
                "cwd": info.get("cwd", ""),
                "log_path": info.get("log_path", ""),
                "started": info.get("started", 0),
                "timeout": info.get("timeout", 0),
                "idle_timeout": info.get("idle_timeout", 0),
                "restored": bool(info.get("restored", False)),
            })
        with open(_BG_REGISTRY_FILE, "w", encoding="utf-8") as fh:
            import json as _json
            _json.dump(data, fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


def _proc_start_token(pid) -> str | None:
    if not pid:
        return None
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        idx = data.rfind(")")
        fields = data[idx + 1:].split()
        # starttime is field 22 (1-based); after comm it is index 19
        if len(fields) > 19:
            return fields[19]
    except Exception:  # noqa: BLE001
        return None
    return None


def _load_bg_registry() -> list | None:
    if not os.path.isfile(_BG_REGISTRY_FILE):
        return None
    try:
        import json as _json
        with open(_BG_REGISTRY_FILE, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, list):
        return None
    return data


def _bg_restore() -> None:
    global _BG_NEXT_ID
    if not os.path.isfile(_BG_REGISTRY_FILE):
        return
    data = _load_bg_registry()
    if data is None:
        return
    with _BG_LOCK:
        for item in data:
            if not isinstance(item, dict):
                continue
            pid = item.get("pid")
            if not _pid_running(pid):
                continue
            saved_start = item.get("pid_start")
            if saved_start is not None:
                current_start = _proc_start_token(pid)
                if current_start is not None and str(current_start) != str(saved_start):
                    continue
            key = str(item.get("key") or "").strip()
            if not key or key in _BG_PROCS:
                continue
            try:
                num = int(key.lstrip("p"))
                if num >= _BG_NEXT_ID:
                    _BG_NEXT_ID = num + 1
            except Exception:  # noqa: BLE001
                pass
            log_path = str(item.get("log_path") or "")
            info = {
                "proc": None,
                "pid": int(pid),
                "output": "",
                "thread": None,
                "command": str(item.get("command") or ""),
                "cwd": str(item.get("cwd") or ""),
                "started": float(item.get("started") or 0),
                "last_output": __import__("time").time(),
                "log_path": log_path,
                "timeout": int(item.get("timeout") or 0),
                "idle_timeout": int(item.get("idle_timeout") or 0),
                "restored": True,
            }
            # load tail from log
            try:
                if log_path and os.path.isfile(log_path):
                    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                        info["output"] = fh.read()[-12000:]
            except Exception:  # noqa: BLE001
                pass
            _BG_PROCS[key] = info
    _bg_persist_locked()


def _bg_prune_finished_locked() -> None:
    finished = []
    for k, v in list(_BG_PROCS.items()):
        proc = v.get("proc")
        if proc is None:
            if not _pid_running(v.get("pid")):
                finished.append(k)
        else:
            try:
                if proc.poll() is not None:
                    finished.append(k)
            except Exception:  # noqa: BLE001
                finished.append(k)
    for k in finished:
        _BG_PROCS.pop(k, None)
    if len(_BG_PROCS) > _BG_MAX_ENTRIES:
        # remove oldest entries
        ordered = sorted(_BG_PROCS.items(), key=lambda kv: float(kv[1].get("started") or 0))
        for k, _ in ordered[: max(0, len(_BG_PROCS) - _BG_MAX_ENTRIES)]:
            _BG_PROCS.pop(k, None)

def _bg_cleanup() -> None:
    if os.environ.get("HER_KEEP_PROCESSES") == "1":
        _bg_persist_locked()
        return
    with _BG_LOCK:
        items = list(_BG_PROCS.values())
    for info in items:
        info["stop_requested"] = True
        proc = info.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                _pid = getattr(proc, "pid", None) or info.get("pid")
                if os.name != "nt" and _pid:
                    try:
                        os.killpg(int(_pid), __import__("signal").SIGTERM)
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    _pid = getattr(proc, "pid", None) or info.get("pid")
                    if os.name != "nt" and _pid:
                        try:
                            os.killpg(int(_pid), __import__("signal").SIGKILL)
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        try:
                            proc.kill()
                        except Exception:  # noqa: BLE001
                            pass
                except Exception:  # noqa: BLE001
                    pass


def _bg_cleanup_orphans() -> None:
    if not os.path.isfile(_BG_REGISTRY_FILE):
        return
    data = _load_bg_registry()
    if data is None:
        return
    import signal as _sig
    for item in data:
        if not isinstance(item, dict):
            continue
        pid = item.get("pid")
        if not _pid_running(pid):
            continue
        saved_start = item.get("pid_start")
        if saved_start is not None:
            current_start = _proc_start_token(pid)
            if current_start is not None and str(current_start) != str(saved_start):
                continue
        # terminate process group if possible
        try:
            if os.name != "nt":
                try:
                    os.killpg(int(pid), _sig.SIGTERM)
                except Exception:  # noqa: BLE001
                    try:
                        os.kill(int(pid), _sig.SIGTERM)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                try:
                    os.kill(int(pid), _sig.SIGTERM)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
    try:
        os.remove(_BG_REGISTRY_FILE)
    except Exception:  # noqa: BLE001
        pass


import atexit as _atexit
import signal as _signal

_atexit.register(_bg_cleanup)


def _bg_signal_handler(signum, frame):  # noqa: ARG001
    _bg_cleanup()
    raise SystemExit(0)


for _sig in (_signal.SIGTERM, _signal.SIGINT):
    try:
        _signal.signal(_sig, _bg_signal_handler)
    except (ValueError, OSError):
        pass


if os.environ.get("HER_KEEP_PROCESSES") == "1":
    _bg_restore()
else:
    _bg_cleanup_orphans()


def _bg_reject(command: str) -> str | None:
    low = " ".join(str(command or "").strip().lower().split())
    banned = ("rm -rf", "mkfs", "dd if=", "shutdown", "reboot", ":(){")
    if any(b in low for b in banned):
        return "拒绝执行：命令包含危险操作"
    if (os.name != "nt"
            and low.startswith(("powershell", "cmd ", "where ", "dir ",
                                "get-childitem"))):
        return "本机是 Linux，请用 bash 命令"
    return None


def t_start_process(command: str, cwd: str = "", timeout_seconds: int = 0, idle_timeout_seconds: int = 0, log_path: str = "", env: str = "") -> str:
    err = _bg_reject(command)
    if err:
        return err
    import threading as _th
    global _BG_PROCS
    global _BG_NEXT_ID
    with _BG_LOCK:
        _bg_prune_finished_locked()
        def _is_running(v):
            proc = v.get("proc")
            if proc is None:
                return _pid_running(v.get("pid"))
            try:
                return proc.poll() is None
            except Exception:  # noqa: BLE001
                return False
        running = sum(1 for v in _BG_PROCS.values() if _is_running(v))
        if running >= _BG_MAX_RUNNING:
            return f"后台进程已达上限（{_BG_MAX_RUNNING} 个运行中），请先停止部分进程"
        pid = _BG_NEXT_ID
        _BG_NEXT_ID += 1
        key = f"p{pid}"
    try:
        _cwd = cwd.strip() if cwd and str(cwd).strip() else None
        if _cwd and not os.path.isdir(_cwd):
            return f"目录不存在：{_cwd}"
        _env = None
        if str(env or "").strip():
            try:
                import json as _json
                _parsed = _json.loads(env)
                if not isinstance(_parsed, dict):
                    return "env 必须是 JSON 对象"
                _env = dict(os.environ)
                for k, v in _parsed.items():
                    _env[str(k)] = str(v)
            except Exception as exc:  # noqa: BLE001
                return f"env JSON 无效：{type(exc).__name__}: {str(exc)[:120]}"
        proc = subprocess.Popen(
            (["powershell", "-NoProfile", "-Command",
              # 引号开头的命令（带空格的 exe 路径）需要 & call operator 才是调用而非表达式
              ("& " + command if command.lstrip().startswith('"') else command)]
             if os.name == "nt" else ["bash", "-c", command]),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
            cwd=_cwd,
            env=_env,
            start_new_session=(os.name != "nt"))
    except Exception as exc:  # noqa: BLE001
        return f"启动失败：{type(exc).__name__}: {str(exc)[:120]}"
    import time as _time
    _lp = (log_path or "").strip()
    if not _lp:
        _lp = os.path.join(tempfile.gettempdir(), "her-process-logs", key + ".log")
    os.makedirs(os.path.dirname(os.path.abspath(_lp)) or ".", exist_ok=True)
    info = {"proc": proc, "output": "", "thread": None,
            "command": command, "cwd": cwd or "", "started": _time.time(),
            "last_output": _time.time(), "log_path": _lp,
            "timeout": int(timeout_seconds or 0),
            "idle_timeout": int(idle_timeout_seconds or 0),
            "stop_requested": False}

    def reader():
        try:
            while True:
                raw_chunk = proc.stdout.buffer.read1(4096)
                if raw_chunk == b"":
                    break
                if raw_chunk:
                    chunk = raw_chunk.decode("utf-8", errors="replace")
                    with _BG_LOCK:
                        info["output"] += chunk
                        info["last_output"] = _time.time()
                        if len(info["output"]) > 12000:
                            info["output"] = info["output"][-12000:]
                    try:
                        with open(info["log_path"], "a", encoding="utf-8", errors="replace") as _lf:
                            _lf.write(chunk)
                            _lf.flush()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        rc = None
        try:
            rc = proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            rc = getattr(proc, "returncode", None)
        if not info.get("stop_requested"):
            _bg_announce_process_done(key, info, rc)

    th = _th.Thread(target=reader, daemon=True)
    info["thread"] = th
    th.start()

    if info["timeout"] > 0 or info["idle_timeout"] > 0:
        def watchdog():
            while proc.poll() is None:
                _time.sleep(1)
                now = _time.time()
                if info["timeout"] > 0 and now - info["started"] >= info["timeout"]:
                    try:
                        if os.name != "nt":
                            os.killpg(proc.pid, __import__("signal").SIGTERM)
                        else:
                            proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                if info["idle_timeout"] > 0 and now - info["last_output"] >= info["idle_timeout"]:
                    try:
                        if os.name != "nt":
                            os.killpg(proc.pid, __import__("signal").SIGTERM)
                        else:
                            proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    break
        _th.Thread(target=watchdog, daemon=True).start()

    with _BG_LOCK:
        _BG_PROCS[key] = info
    _bg_persist_locked()
    return f"已启动后台进程 {key} (PID {proc.pid})：{command[:80]}（日志：{info['log_path']}）"


def t_send_process_input(process_id: str, text: str = "", newline: bool = True) -> str:
    key = str(process_id or "").strip().split()[0]
    with _BG_LOCK:
        info = _BG_PROCS.get(key)
    if not info:
        return f"没有进程 {key}"
    proc = info.get("proc")
    if proc is None:
        return f"{key} 为恢复进程，不支持输入"
    if proc.poll() is not None:
        return f"{key} 已结束，无法输入"
    if proc.stdin is None:
        return f"{key} 未开启 stdin"
    try:
        payload = str(text or "")
        if newline and not payload.endswith("\n"):
            payload += "\n"
        proc.stdin.write(payload)
        proc.stdin.flush()
    except Exception as exc:  # noqa: BLE001
        return f"输入失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已向 {key} 发送输入"


def t_process_stats(process_id: str) -> str:
    key = str(process_id or "").strip().split()[0]
    with _BG_LOCK:
        info = _BG_PROCS.get(key)
    if not info:
        return f"没有进程 {key}"
    proc = info.get("proc")
    pid = getattr(proc, "pid", None) or info.get("pid")
    # Linux /proc
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            stat = fh.read().split()
        rss_pages = int(stat[23]) if len(stat) > 23 else 0
        state = stat[2] if len(stat) > 2 else "?"
        page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
        rss_mb = rss_pages * page_size / 1024 / 1024
        with open(f"/proc/{pid}/statm", "r", encoding="utf-8", errors="replace") as fh:
            statm = fh.read().split()
        vms_mb = int(statm[0]) * page_size / 1024 / 1024 if statm else 0
        return f"{key} PID={pid} 状态={state} RSS={rss_mb:.1f}MB VMS={vms_mb:.1f}MB"
    except Exception as exc:  # noqa: BLE001
        return f"读取状态失败：{type(exc).__name__}: {str(exc)[:120]}"


def t_process_health(process_id: str = "") -> str:
    key = str(process_id or "").strip().split()[0] if str(process_id or "").strip() else ""
    with _BG_LOCK:
        items = list(_BG_PROCS.items()) if not key else [ (key, _BG_PROCS.get(key)) ] if _BG_PROCS.get(key) else []
    lines = []
    for k, info in items:
        if not info:
            continue
        proc = info.get("proc")
        pid = getattr(proc, "pid", None) or info.get("pid")
        alive = False
        zombie = False
        if proc is None:
            alive = _pid_running(pid)
        else:
            try:
                alive = proc.poll() is None
            except Exception:  # noqa: BLE001
                alive = _pid_running(pid)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                st = fh.read().split()
            if len(st) > 2 and st[2] == "Z":
                zombie = True
                alive = False
        except Exception:  # noqa: BLE001
            pass
        lines.append(f"{k} pid={pid} alive={alive} zombie={zombie}")
    if not lines:
        return "没有进程"
    return "\n".join(lines)


def t_service_status() -> str:
    import subprocess as _sp
    try:
        out = _sp.run(["systemctl", "--user", "is-active", "her.service"], capture_output=True, text=True, timeout=5)
        svc = (out.stdout or out.stderr or "").strip() or "unknown"
    except Exception:  # noqa: BLE001
        svc = "unknown"
    with _BG_LOCK:
        entries = len(_BG_PROCS)
        running = 0
        for v in _BG_PROCS.values():
            proc = v.get("proc")
            if proc is None:
                if _pid_running(v.get("pid")):
                    running += 1
            else:
                try:
                    if proc.poll() is None:
                        running += 1
                except Exception:  # noqa: BLE001
                    pass
    return f"service={svc} bg_entries={entries} running={running} allowed_roots={_allowed_roots()}"


def t_read_process(process_id: str) -> str:
    key = str(process_id or "").strip().split()[0]
    with _BG_LOCK:
        info = _BG_PROCS.get(key)
    if not info:
        return f"没有进程 {key}"
    proc = info.get("proc")
    with _BG_LOCK:
        output = info.get("output", "")
    if proc is None:
        alive = _pid_running(info.get("pid"))
        state = "运行中(已恢复)" if alive else "已结束"
    else:
        state = "运行中" if proc.poll() is None else f"已结束 rc={proc.returncode}"
    if not output.strip():
        output = "(暂无输出)"
    return f"{key} {state}\n{output[-6000:]}"


def t_stop_process(process_id: str) -> str:
    key = str(process_id or "").strip().split()[0]
    with _BG_LOCK:
        info = _BG_PROCS.get(key)
    if not info:
        return f"没有进程 {key}"
    info["stop_requested"] = True
    proc = info.get("proc")
    pid = getattr(proc, "pid", None) or info.get("pid")
    if proc is None:
        if _pid_alive(pid):
            try:
                os.killpg(int(pid), __import__("signal").SIGTERM)
            except Exception:  # noqa: BLE001
                try:
                    os.kill(int(pid), __import__("signal").SIGTERM)
                except Exception:  # noqa: BLE001
                    pass
        with _BG_LOCK:
            _BG_PROCS.pop(key, None)
        _bg_persist_locked()
        return f"已停止 {key}"
    if proc.poll() is None:
        try:
            if os.name != "nt":
                os.killpg(proc.pid, __import__("signal").SIGTERM)
            else:
                # taskkill /T：杀整棵进程树（否则只杀 powershell 壳，命令子进程泄漏）
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, __import__("signal").SIGKILL)
                else:
                    proc.kill()
            except Exception:  # noqa: BLE001
                pass
    with _BG_LOCK:
        _BG_PROCS.pop(key, None)
    _bg_persist_locked()
    return f"已停止 {key}"


def t_list_processes() -> str:
    with _BG_LOCK:
        items = list(_BG_PROCS.items())
    if not items:
        return "没有后台进程"
    lines = []
    for key, info in items:
        proc = info.get("proc")
        pid = getattr(proc, "pid", None) or info.get("pid")
        if proc is None:
            state = "运行中(已恢复)" if _pid_running(pid) else "已结束"
        else:
            state = "运行中" if proc.poll() is None else f"已结束 rc={proc.returncode}"
        lines.append(f"{key} {state} PID={pid} {info['command'][:60]}")
    return "\n".join(lines)


def _resolve_dir(path="", cwd="") -> str:
    return (cwd or path or ".").strip() or "."


def _git_run(args, path="."):
    try:
        out = subprocess.run(["git", "-C", path] + args, capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=30)
    except Exception as exc:  # noqa: BLE001
        return f"git 执行失败：{type(exc).__name__}: {str(exc)[:120]}"
    text = (out.stdout or "") + (out.stderr or "")
    return text[-8000:] if text.strip() else "(无输出)"


def t_git_status(path: str = ".", cwd: str = "") -> str:
    return _git_run(["status", "--short", "--branch"], cwd or path)


def t_git_diff(path: str = ".", staged: bool = False, cwd: str = "") -> str:
    _p = _resolve_dir(path, cwd)
    args = ["diff", "--stat"]
    if staged:
        args.insert(1, "--cached")
    out1 = _git_run(args, _p)
    out2 = _git_run(["diff"] + (["--cached"] if staged else []), _p)
    return f"{out1}\n{out2}"[:12000]


def t_git_log(path: str = ".", count: int = 5, cwd: str = "") -> str:
    n = max(1, min(int(count or 5), 20))
    return _git_run(["log", "--oneline", f"-{n}"], cwd or path)


def t_git_branch(path: str = ".", cwd: str = "") -> str:
    _p = _resolve_dir(path, cwd)
    return _git_run(["branch", "-a", "-vv"], _p)


def t_git_checkout(branch: str, path: str = ".", cwd: str = "", confirm: bool = False) -> str:
    if not confirm:
        return "需要 confirm=true 才能切换分支"
    br = str(branch or "").strip()
    if not br:
        return "分支名不能为空"
    _p = _resolve_dir(path, cwd)
    return _git_run(["checkout", br], _p)


def t_git_blame(file: str, path: str = ".", cwd: str = "", start: int = 0, end: int = 0) -> str:
    _p = _resolve_dir(path, cwd)
    f = str(file or "").strip()
    if not f:
        return "请提供文件路径"
    args = ["blame"]
    if start and end:
        args += [f"-L{int(start)},{int(end)}"]
    args += ["--", f]
    return _git_run(args, _p)


def t_git_show(commit: str = "HEAD", path: str = ".", cwd: str = "") -> str:
    _p = _resolve_dir(path, cwd)
    c = str(commit or "HEAD").strip()
    return _git_run(["show", c], _p)


def t_git_stash(action: str = "list", path: str = ".", cwd: str = "", confirm: bool = False) -> str:
    _p = _resolve_dir(path, cwd)
    act = str(action or "list").strip().lower()
    if act in ("push", "pop", "drop") and not confirm:
        return "需要 confirm=true 才能执行 stash 修改操作"
    if act == "list":
        return _git_run(["stash", "list"], _p)
    if act == "push":
        return _git_run(["stash", "push", "-m", "her-stash"], _p)
    if act == "pop":
        return _git_run(["stash", "pop"], _p)
    if act == "apply":
        return _git_run(["stash", "apply"], _p)
    if act == "drop":
        return _git_run(["stash", "drop"], _p)
    return "action 支持 list/push/pop/apply/drop"


def t_git_revert(commit: str, path: str = ".", cwd: str = "", confirm: bool = False) -> str:
    if not confirm:
        return "需要 confirm=true 才能 revert"
    c = str(commit or "").strip()
    if not c:
        return "请提供 commit"
    _p = _resolve_dir(path, cwd)
    return _git_run(["revert", "--no-edit", c], _p)


def t_preview_file(path: str, port: int = 0) -> str:
    abspath = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not os.path.isfile(abspath):
        return f"文件不存在：{abspath}"
    directory = os.path.dirname(abspath) or "."
    from urllib.parse import quote as _q
    filename = _q(os.path.basename(abspath), safe="")
    if not port:
        import socket as _sock
        with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
    port = int(port)
    cmd = (f'& "{sys.executable}" -m http.server {port} --bind 127.0.0.1'
           if os.name == "nt"
           else f"python3 -m http.server {port} --bind 127.0.0.1")
    out = t_start_process(cmd, cwd=directory)
    if "已启动" not in out:
        return out
    pid = out.split()[1]
    return f"预览地址：http://127.0.0.1:{port}/{filename}（进程 {pid}，用 stop_process 停止）"


def t_write_html(path: str, title: str = "", body: str = "", markdown: bool = False) -> str:
    import html as _html
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    t = _html.escape(str(title or "Document"))
    rendered = str(body or "")
    if markdown:
        try:
            import subprocess as _sp
            proc = _sp.run(["pandoc", "-f", "gfm", "-t", "html"], input=rendered,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            if proc.returncode == 0 and proc.stdout.strip():
                rendered = proc.stdout
        except Exception:  # noqa: BLE001
            pass
    content = f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>{t}</title>
<style>body{{font-family:sans-serif;max-width:900px;margin:2rem auto;line-height:1.6;padding:0 1rem}}</style>
</head><body>
<h1>{t}</h1>
{rendered}
</body></html>"""
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception as exc:  # noqa: BLE001
        return f"写入失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已生成 HTML：{path}"

def _protected_git_branches() -> list[str]:
    raw = os.environ.get("HER_PROTECTED_GIT_BRANCHES", "main,master")
    return [x.strip() for x in raw.split(",") if x.strip()]


def t_git_commit(message: str, path: str = ".", cwd: str = "", confirm: bool = False,
                 allow_protected: bool = False) -> str:
    if not confirm:
        return "需要 confirm=true 才能提交；请先确认提交信息与改动"
    msg = str(message or "").strip()
    if not msg:
        return "提交信息不能为空"
    _p = _resolve_dir(path, cwd)
    _branch = _git_run(["rev-parse", "--abbrev-ref", "HEAD"], _p).strip()
    if (not allow_protected) and _branch in _protected_git_branches():
        return f"当前分支 {_branch} 受保护；如需提交请 allow_protected=true"
    _email = _git_run(["config", "user.email"], _p).strip()
    if _email in ("", "(无输出)") or "fatal" in _email.lower():
        _git_run(["config", "user.email", "her@local"], _p)
        _git_run(["config", "user.name", "her"], _p)
    out1 = _git_run(["add", "-A"], _p)
    out2 = _git_run(["commit", "-m", msg], _p)
    return f"{out1}\n{out2}"[:12000]

def t_git_merge(branch: str, path: str = ".", cwd: str = "", confirm: bool = False,
                abort: bool = False) -> str:
    b = str(branch or "").strip()
    if not b:
        return "请提供分支名"
    _p = _resolve_dir(path, cwd)
    if abort:
        return _git_run(["merge", "--abort"], _p)[:12000]
    if not confirm:
        return "需要 confirm=true 才能合并"
    out = _git_run(["merge", b], _p)
    status = _git_run(["status", "--porcelain"], _p)
    conflicts = [ln for ln in status.splitlines() if ln[:2] in ("UU", "AA", "DD", "AU", "UA", "DU", "UD")]
    if conflicts:
        return "合并冲突:\n" + "\n".join(conflicts) + "\n" + out[:8000]
    return out[:12000]


def t_apply_patch(patch_text: str, cwd: str = "", dry_run: bool = False) -> str:
    import tempfile as _tf
    pt = str(patch_text or "").strip()
    if not pt:
        return "patch 为空"
    workdir = (cwd or ".").strip() or "."
    if not os.path.isdir(workdir):
        return f"目录不存在：{workdir}"
    real_workdir = os.path.realpath(workdir)

    def _unsafe_patch_path(pth: str) -> bool:
        pth = str(pth or "").strip()
        if not pth or pth == "/dev/null":
            return False
        norm = pth.replace("\\", "/")
        if norm.startswith("a/") or norm.startswith("b/"):
            norm = norm[2:]
        if norm.startswith("/") or any(seg == ".." for seg in norm.split("/")):
            return True
        # 防止通过符号链接逃逸出工作目录
        full = os.path.join(real_workdir, norm)
        parent = os.path.dirname(full)
        real_parent = os.path.realpath(parent) if os.path.exists(parent) else os.path.abspath(parent)
        if not (real_parent == real_workdir or real_parent.startswith(real_workdir + os.sep)):
            return True
        if os.path.lexists(full) and os.path.islink(full):
            if not os.path.realpath(full).startswith(real_workdir + os.sep):
                return True
        return False

    # 安全检查：拒绝路径穿越、绝对路径或可绕过路径声明
    for line in pt.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        candidates = []
        if stripped.startswith("--- ") or stripped.startswith("+++ ") or stripped.startswith("*** "):
            parts = stripped[4:].strip().split()
            if parts:
                candidates.append(parts[0])
        elif low.startswith("index:"):
            candidates.extend(stripped.split(":", 1)[1].split())
        elif low.startswith("diff --git "):
            parts = stripped.split()
            if len(parts) >= 4:
                candidates.extend(parts[2:4])
        elif low.startswith("rename from ") or low.startswith("rename to "):
            candidates.append(stripped.split(None, 2)[-1])
        elif low.startswith("copy from ") or low.startswith("copy to "):
            candidates.append(stripped.split(None, 2)[-1])
        for cand in candidates:
            if _unsafe_patch_path(cand):
                return f"拒绝：patch 路径不安全 {cand}"
    strip = "1" if any(l.startswith(("--- a/", "+++ b/")) for l in pt.splitlines()) else "0"
    fd, tmp = _tf.mkstemp(prefix="her-patch-", suffix=".diff")
    try:
        # newline="\n"：补丁文本保持 LF（Windows text 模式默认会写 CRLF，git/patch 都要求 LF）
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(pt + "\n")
        # Windows 没有 GNU patch：用 git apply 等价实现（cwd=workdir 对齐 --directory 语义）
        if os.name == "nt":
            git = shutil.which("git")
            if not git:
                return "本机没有 patch/git，无法应用补丁"
            base = [git, "apply", f"-p{strip}", "--ignore-whitespace",
                    "--whitespace=nowarn"]
            def _read(proc):
                return ((proc.stdout or "") + (proc.stderr or "")).strip()
            dry = subprocess.run(base + ["--check", tmp], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=60,
                                  cwd=real_workdir)
            dry_out = _read(dry)
            if dry.returncode != 0:
                return f"预检查失败：\n{dry_out[-8000:] or '(无输出)'}"
            if dry_run:
                return f"预检查通过：\n{dry_out[-8000:] or '(无输出)'}"
            real = subprocess.run(base + [tmp], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=60,
                                  cwd=real_workdir)
            out = _read(real)
            if real.returncode != 0:
                return f"应用失败：\n{out[-8000:] or '(无输出)'}"
            # 与 GNU patch 对齐的成功文案（git apply 本身无输出）
            files = []
            for line in pt.splitlines():
                s = line.strip()
                if s.startswith("+++ "):
                    f = s[4:].split("\t")[0].strip().strip('"')
                    if f and f != "/dev/null":
                        if strip == "1" and (f.startswith("b/") or f.startswith("a/")):
                            f = f[2:]
                        if f not in files:
                            files.append(f)
            if files:
                return "\n".join(f"patching file {f}" for f in files)
            return "patch 已应用"
        base = ["patch", f"-p{strip}", "--batch", "--directory", workdir, "--input", tmp]
        dry_cmd = base + ["--dry-run"]
        dry = subprocess.run(dry_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        dry_out = ((dry.stdout or "") + (dry.stderr or "")).strip()
        if dry.returncode != 0:
            return f"预检查失败：\n{dry_out[-8000:] or '(无输出)'}"
        if dry_run:
            return f"预检查通过：\n{dry_out[-8000:] or '(无输出)'}"
        real = subprocess.run(base, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        out = ((real.stdout or "") + (real.stderr or "")).strip()
        if real.returncode != 0:
            return f"应用失败：\n{out[-8000:] or '(无输出)'}"
        return out[-8000:] if out else "patch 已应用"
    except Exception as exc:  # noqa: BLE001
        return f"patch 执行失败：{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def t_open_file(path: str) -> str:
    abspath = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not abspath or not os.path.isfile(abspath):
        return f"文件不存在：{abspath}"
    try:
        from urllib.request import pathname2url as _p2u
        uri = "file://" + _p2u(abspath)
    except Exception:  # noqa: BLE001
        uri = "file://" + abspath.replace(" ", "%20")
    return t_open_url(uri)



def t_computer_open(app: str, url: str = "") -> str:
    if not CUA_STATE["connected"]:
        return "电脑操作已撤销，需要重新启用（说“恢复电脑操作”）"
    name = str(app or "").lower().strip()
    target = _normalize_url(url) if str(url or "").strip() else ""
    if not CUA_ALLOWED.get(name) and (
            name.startswith(("http://", "https://"))
            or re.fullmatch(r"[\w.-]+\.[a-z]{2,}(/\S*)?", name)):
        target = _normalize_url(name)
        name = "browser"
    exe = CUA_ALLOWED.get(name)
    if not exe:
        return f"不允许打开 {app}；允许：{', '.join(CUA_ALLOWED)}"
    if name == "browser":
        exe = _browser_exe() or exe
    if os.name != "nt" and name == "explorer" and not target:
        target = os.path.expanduser("~")
    argv = [exe, target] if target else [exe]
    try:
        if os.name == "nt":
            subprocess.Popen(argv)
        else:
            subprocess.Popen(argv, env=_gui_env(),
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        return f"打开失败：{exc}"
    cua_activity(f"打开 {name}", target or exe)
    return f"已在你的电脑上打开 {name}" + (f"：{target}" if target else "")


def _parse_xwininfo(text: str) -> dict:
    info = {}
    txt = text or ""
    m = re.search(r"Absolute upper-left X:\s*(-?\d+)", txt)
    if m:
        info["x"] = int(m.group(1))
    m = re.search(r"Absolute upper-left Y:\s*(-?\d+)", txt)
    if m:
        info["y"] = int(m.group(1))
    m = re.search(r"Width:\s*(\d+)", txt)
    if m:
        info["width"] = int(m.group(1))
    m = re.search(r"Height:\s*(\d+)", txt)
    if m:
        info["height"] = int(m.group(1))
    m = re.search(r"Map State:\s*(\w+)", txt)
    if m:
        info["visible"] = m.group(1).lower() == "isviewable"
    return info


def _window_info(wid: str) -> dict:
    """读取单个 X11 窗口的标题、绝对位置、大小和是否可见。"""
    wid_s = str(wid or "").strip()
    info = {"id": wid_s, "title": "", "x": 0, "y": 0,
            "width": 0, "height": 0, "visible": True}
    if not wid_s:
        return info
    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            out = subprocess.run([xdotool, "getwindowname", wid_s],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=5)
            info["title"] = (out.stdout or "").strip()
        except Exception:
            pass
    xwininfo = shutil.which("xwininfo")
    if xwininfo:
        try:
            out = subprocess.run([xwininfo, "-id", wid_s], env=_gui_env(),
                                 capture_output=True, text=True, timeout=5)
            info.update(_parse_xwininfo(out.stdout or ""))
        except Exception:
            pass
    if xdotool and not (info.get("width") and info.get("height")):
        try:
            out = subprocess.run([xdotool, "getwindowgeometry", wid_s],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=5)
            txt = out.stdout or ""
            pos = re.search(r"Position:\s*(-?\d+),(-?\d+)", txt)
            size = re.search(r"Geometry:\s*(\d+)x(\d+)", txt)
            if pos:
                info["x"], info["y"] = int(pos.group(1)), int(pos.group(2))
            if size:
                info["width"], info["height"] = int(size.group(1)), int(size.group(2))
        except Exception:
            pass
    xprop = shutil.which("xprop")
    if xprop:
        try:
            out = subprocess.run(
                [xprop, "-id", wid_s, "_NET_WM_STATE", "WM_STATE", "WM_CLASS"],
                env=_gui_env(), capture_output=True, text=True, timeout=5)
            txt = out.stdout or ""
            # xfwm4 最小化/隐藏的窗口 xwininfo 仍报 IsViewable，需看 WM_STATE
            if "window state: Iconic" in txt or "_NET_WM_STATE_HIDDEN" in txt:
                info["visible"] = False
            m = re.search(r'WM_CLASS\(STRING\)\s*=\s*"([^"]*)"', txt)
            if m:
                info["wm_class"] = m.group(1)
        except Exception:
            pass
    try:
        info["area"] = max(0, int(info["width"])) * max(0, int(info["height"]))
    except Exception:
        info["area"] = 0
    return info


def _linux_window_list(only_visible: bool = True) -> list[dict]:
    """列出 X11 上有标题的窗口，按面积从大到小排序。"""
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return []
    cmd = [xdotool, "search"]
    if only_visible:
        cmd.append("--onlyvisible")
    cmd += ["--name", ".*"]
    try:
        out = subprocess.run(cmd, env=_gui_env(), capture_output=True, text=True,
                             timeout=10)
    except Exception:
        return []
    ids = [i for i in (out.stdout or "").split() if i.strip()]
    items = []
    for wid in ids[:60]:
        info = _window_info(wid)
        if not info.get("title"):
            continue
        if only_visible and not info.get("visible", True):
            continue
        if info.get("width", 0) < 40 or info.get("height", 0) < 40:
            continue
        items.append(info)
    items.sort(key=lambda it: it.get("area", 0), reverse=True)
    return items


def _window_geometry(wid: str):
    """返回窗口 (x, y, width, height)，读取失败返回 None。"""
    if not wid:
        return None
    info = _window_info(wid)
    if info.get("width") and info.get("height"):
        return (int(info.get("x", 0)), int(info.get("y", 0)),
                int(info["width"]), int(info["height"]))
    return None


def _activate_window(wid: str) -> bool:
    """按窗口 id 取消隐藏、置前并激活，返回是否成功。"""
    xdotool = shutil.which("xdotool")
    if not xdotool or not wid:
        return False
    env = _gui_env()
    w = str(wid).strip()
    wmctrl = shutil.which("wmctrl")
    if wmctrl:
        try:
            subprocess.run([wmctrl, "-i", "-r", hex(int(w)),
                            "-b", "remove,hidden"], env=env,
                           capture_output=True, timeout=5)
        except Exception:
            pass
    try:
        subprocess.run([xdotool, "windowmap", w], env=env,
                       capture_output=True, timeout=5)
    except Exception:
        pass
    try:
        subprocess.run([xdotool, "windowactivate", w], env=env,
                       capture_output=True, timeout=5)
    except Exception:
        pass
    time.sleep(0.15)
    try:
        out = subprocess.run([xdotool, "getactivewindow"], env=env,
                             capture_output=True, text=True, timeout=5)
        if (out.stdout or "").strip() == w:
            return True
    except Exception:
        pass
    if wmctrl:
        try:
            subprocess.run([wmctrl, "-i", "-a", hex(int(w))], env=env,
                           capture_output=True, timeout=5)
            time.sleep(0.15)
            return True
        except Exception:
            pass
    return False


def t_computer_windows() -> str:
    if not CUA_STATE["connected"]:
        return "电脑操作已撤销，需要重新启用"
    if os.name != "nt":
        xdotool = shutil.which("xdotool")
        if not xdotool:
            return "读取窗口失败：未找到 xdotool"
        items = _linux_window_list()
        lines = [f"{it['title']} | id={it['id']} | 位置({it['x']},{it['y']}) "
                 f"大小 {it['width']}x{it['height']}" for it in items[:20]]
        cua_activity("查看窗口", f"{len(lines)} 个")
        if not lines:
            return "当前没有带标题的窗口"
        return ("\n".join(lines)
                + "\n提示：computer_screenshot(window=标题子串, grid=true) 会置前并截取该窗口。")
    ps = ("Get-Process | Where-Object {$_.MainWindowTitle} | "
          "Select-Object -First 15 ProcessName,MainWindowTitle | "
          "Format-Table -AutoSize | Out-String -Width 200")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                              "-Command", ps],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20)
    except subprocess.TimeoutExpired:
        return "读取窗口超时"
    text = (out.stdout or "").strip()
    cua_activity("查看窗口", "列出当前窗口标题")
    return text[-3000:] if text else "当前没有带标题的窗口"


GRID_SIZE = 100
LAST_SCREENSHOT_SIZE = {"width": 0, "height": 0, "path": ""}
LAST_HER_SCREENSHOT_SIZE = {"width": 0, "height": 0, "path": ""}


def _maximize_window(window: str) -> None:
    """可选地聚焦并最大化本地窗口，失败时静默。"""
    title = str(window or "").strip()
    if not title:
        return
    if os.name == "nt":
        ps = ("$w = Get-Process | Where-Object {$_.MainWindowTitle -like '*" +
              title.replace("'", "''") + "*'} | Select-Object -First 1; "
              "if ($w) { $sig = '[DllImport(\"user32.dll\")] public static extern bool ShowWindow(IntPtr hWnd,int nCmdShow);'; "
              "Add-Type -MemberDefinition $sig -Name W -Namespace U; "
              "[U.W]::ShowWindow($w.MainWindowHandle,3) | Out-Null }")
        try:
            subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                            "-Command", ps], capture_output=True, timeout=10)
        except Exception:
            pass
        return
    wid, _ = _find_window(title)
    if not wid:
        return
    _activate_window(wid)
    wmctrl = shutil.which("wmctrl")
    if wmctrl:
        try:
            subprocess.run([wmctrl, "-i", "-r", hex(int(wid)),
                            "-b", "add,maximized_vert,maximized_horz"],
                           env=_gui_env(), capture_output=True, timeout=10)
            time.sleep(0.15)
            return
        except Exception:
            pass
    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            geo = subprocess.run([xdotool, "getdisplaygeometry"],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=5)
            parts = (geo.stdout or "").split()
            if len(parts) >= 2:
                sw, sh = int(parts[0]), int(parts[1])
                subprocess.run([xdotool, "windowmove", str(wid), "0", "0"],
                               env=_gui_env(), capture_output=True, timeout=5)
                subprocess.run([xdotool, "windowsize", str(wid), str(sw), str(sh)],
                               env=_gui_env(), capture_output=True, timeout=5)
            time.sleep(0.15)
        except Exception:
            pass


def _her_maximize_window(window: str) -> None:
    title = str(window or "").strip()
    if not title:
        return
    import shlex as _shlex
    script = (f"wmctrl -r {_shlex.quote(title)} -b add,maximized_vert,maximized_horz "
              "2>/dev/null || xdotool search --name "
              f"{_shlex.quote(title)} windowactivate --sync windowstate --add MAXIMIZED "
              "2>/dev/null\n")
    try:
        _her_desktop_ssh(script, timeout=10)
    except Exception:
        pass


def _col_label(n: int) -> str:
    """列号转字母：0->A, 25->Z, 26->AA。"""
    s = ""
    n = int(n) + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(ord("A") + rem) + s
    return s or "A"


def _cell_to_xy(cell: str, width: int, height: int, step: int = None):
    """把 A1 这类格子编号转换成图像坐标中心点。"""
    m = re.fullmatch(r"([A-Za-z]+)(\d+)", str(cell or "").strip())
    if not m:
        return None
    letters = m.group(1).upper()
    row = int(m.group(2))
    if row < 1:
        return None
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - ord("A") + 1)
    col -= 1
    if col < 0:
        return None
    step = max(1, int(step or GRID_SIZE))
    x = col * step + step // 2
    y = (row - 1) * step + step // 2
    if width > 0:
        x = max(0, min(width - 1, x))
    if height > 0:
        y = max(0, min(height - 1, y))
    return x, y


def _draw_grid_overlay(path: str, grid_size: int = None) -> str:
    """在截图上叠加带编号的横竖辅助线，返回新文件路径。"""
    from PIL import Image, ImageDraw, ImageFont
    step = max(1, int(grid_size or GRID_SIZE))
    img = Image.open(path).convert("RGB")
    width, height = img.size
    LAST_SCREENSHOT_SIZE["width"] = width
    LAST_SCREENSHOT_SIZE["height"] = height
    LAST_SCREENSHOT_SIZE["grid_size"] = step
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=10 if step <= 25 else 14)
    except Exception:
        font = ImageFont.load_default()
    # 竖线与列号
    for i in range(0, width, step):
        draw.line((i, 0, i, height), fill=(220, 40, 40), width=1)
        draw.text((i + 2, 2), _col_label(i // step), fill=(220, 40, 40), font=font)
    # 横线与行号
    for j in range(0, height, step):
        draw.line((0, j, width, j), fill=(220, 40, 40), width=1)
        draw.text((2, j + 2), str(j // step + 1), fill=(220, 40, 40), font=font)
    grid_path = path.replace(".png", "_grid.png")
    img.save(grid_path)
    return grid_path


def _take_screenshot_core(grid: bool = False, window: str = "",
                          maximize: bool = False, activate: bool = True) -> str:
    """截全屏；指定 window 时置前并裁剪到该窗口，返回窗口左上角坐标。"""
    if not CUA_STATE["connected"]:
        return "电脑操作已撤销，需要重新启用"
    window = str(window or "").strip()
    if window and maximize:
        _maximize_window(window)
    win_actual = ""
    win_rect = None
    if window and os.name == "nt" and WC is not None:
        hwnd, win_actual = WC._find_window(window)
        if not hwnd:
            try:
                wins = WC.list_windows()
            except Exception:
                wins = []
            names = "、".join(str(w.get("title", "")) for w in wins[:8])
            return f"没找到窗口：{window}。当前可见窗口：{names or '无'}"
        try:
            WC._focus_window(win_actual)
        except Exception:
            pass
        time.sleep(0.25)
        try:
            win_rect = WC.window_rect(win_actual)
        except Exception:
            win_rect = None
    os.makedirs(CUA_DIR, exist_ok=True)
    stamp = int(time.time() * 1000)
    path = os.path.join(CUA_DIR, f"screen_{stamp}.png")
    if os.name == "nt":
        ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
              "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
              "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
              "$g=[System.Windows.Forms.Graphics]::FromImage($bmp);"
              "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
              f"$bmp.Save({_ps_quote(path)});"
              "$g.Dispose();$bmp.Dispose()")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                                  "-Command", ps],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=30)
        except subprocess.TimeoutExpired:
            return "截屏超时"
        if not os.path.isfile(path):
            return f"截屏失败：{(out.stderr or '')[-200:]}"
    else:
        scrot = shutil.which("scrot")
        if not scrot:
            for cand in ("import",):
                cand_path = shutil.which(cand)
                if cand_path:
                    scrot = cand_path
                    break
        if not scrot:
            return "截屏失败：未找到 scrot/import"
        try:
            if os.path.basename(scrot) == "import":
                out = subprocess.run([scrot, "-window", "root", path],
                                     env=_gui_env(), capture_output=True, text=True,
                                     timeout=30)
            else:
                out = subprocess.run([scrot, path], env=_gui_env(),
                                     capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return "截屏超时"
        if out.returncode != 0 or not os.path.isfile(path):
            return f"截屏失败：{(out.stderr or out.stdout or '')[-200:]}"
    meta = {"origin_x": 0, "origin_y": 0, "window": "", "wid": ""}
    note_lines = []
    if window and os.name == "nt" and win_actual and win_rect:
        gx, gy, gw, gh = win_rect
        try:
            from PIL import Image
            with Image.open(path) as im:
                box = (max(0, gx), max(0, gy),
                       min(im.width, gx + gw), min(im.height, gy + gh))
                if box[2] <= box[0] or box[3] <= box[1]:
                    return f"已保存全屏截图：{path}（窗口在屏幕外，无法裁剪）"
                crop = im.crop(box)
                crop_path = os.path.join(CUA_DIR, f"screen_{stamp}_win.png")
                crop.save(crop_path)
            path = crop_path
            meta = {"origin_x": box[0], "origin_y": box[1],
                    "window": win_actual, "wid": ""}
            note_lines.append(f"目标窗口：「{win_actual}」")
            note_lines.append(
                f"窗口左上角屏幕坐标：({box[0]}, {box[1]})，"
                f"大小 {box[2] - box[0]}x{box[3] - box[1]}")
        except Exception as exc:  # noqa: BLE001
            return f"已保存全屏截图：{path}（裁剪窗口失败：{str(exc)[:80]}）"
    if window and os.name != "nt":
        wid, actual = _find_window(window)
        if not wid:
            try:
                os.remove(path)
            except OSError:
                pass
            wins = _linux_window_list()
            names = "、".join(f"{w.get('title', '')}({w.get('width', 0)}x{w.get('height', 0)})"
                             for w in wins[:8])
            return f"没找到窗口：{window}。当前可见窗口：{names or '无'}"
        if maximize:
            _maximize_window(actual)
        elif activate:
            _activate_window(wid)
            time.sleep(0.25)
        geo = _window_geometry(wid)
        if not geo:
            return f"已保存全屏截图：{path}（读取窗口位置失败）"
        gx, gy, gw, gh = geo
        try:
            from PIL import Image
            with Image.open(path) as im:
                box = (max(0, gx), max(0, gy),
                       min(im.width, gx + gw), min(im.height, gy + gh))
                if box[2] <= box[0] or box[3] <= box[1]:
                    return f"已保存全屏截图：{path}（窗口在屏幕外，无法裁剪）"
                crop = im.crop(box)
                crop_path = os.path.join(CUA_DIR, f"screen_{stamp}_win.png")
                crop.save(crop_path)
            path = crop_path
            meta = {"origin_x": box[0], "origin_y": box[1],
                    "window": actual, "wid": str(wid)}
            note_lines.append(f"目标窗口：「{actual}」")
            note_lines.append(
                f"窗口左上角屏幕坐标：({box[0]}, {box[1]})，"
                f"大小 {box[2] - box[0]}x{box[3] - box[1]}")
        except Exception as exc:  # noqa: BLE001
            return f"已保存全屏截图：{path}（裁剪窗口失败：{str(exc)[:80]}）"
    # 窗口截图用 25px 细网格，细长控件也能点准；全屏保持 100px
    grid_step = 25 if meta.get("window") else GRID_SIZE
    try:
        from PIL import Image
        with Image.open(path) as _im:
            LAST_SCREENSHOT_SIZE.update({"width": _im.width, "height": _im.height,
                                         "path": path, "raw_path": path,
                                         "grid_size": grid_step, **meta})
    except Exception:
        LAST_SCREENSHOT_SIZE.update({"width": 0, "height": 0,
                                     "path": path, "raw_path": path,
                                     "grid_size": grid_step, **meta})
    if grid:
        try:
            grid_path = _draw_grid_overlay(path, grid_size=grid_step)
            LAST_SCREENSHOT_SIZE["path"] = grid_path
            cua_activity("截屏", grid_path)
            head = f"带网格截图已保存：{grid_path}"
        except Exception as exc:  # noqa: BLE001
            head = f"截图已保存：{path}（网格生成失败：{str(exc)[:80]}）"
    else:
        cua_activity("截屏", path)
        head = f"截图已保存：{path}"
    if note_lines:
        note_lines.append("坐标说明：网格与像素坐标都相对于该窗口左上角；"
                          "computer_click/computer_type 传同一个 window 和相对坐标，"
                          "工具会自动换算成屏幕坐标。")
        if grid:
            note_lines.append(
                f"网格每格 {grid_step} 像素，列用字母、行用数字，例如 C2；"
                "点击时可直接传 cell，工具会自动吸附格内文字中心。")
        return head + "\n" + "\n".join(note_lines)
    return head


def t_computer_screenshot(grid: bool = False, window: str = "",
                          maximize: bool = False) -> str:
    return _take_screenshot_core(grid=grid, window=window,
                                 maximize=maximize, activate=True)


def _post_action_snapshot(window: str = "") -> str:
    """动作后等待界面稳定并截一张新图，失败时静默返回空串。"""
    time.sleep(0.35)
    try:
        before = dict(LAST_SCREENSHOT_SIZE)
        res = _take_screenshot_core(grid=False, window=window,
                                    maximize=False, activate=False)
        path = LAST_SCREENSHOT_SIZE.get("path") or ""
        if (not res.startswith(("截图已保存", "带网格截图已保存"))
                or not path or not os.path.isfile(path)):
            LAST_SCREENSHOT_SIZE.clear()
            LAST_SCREENSHOT_SIZE.update(before)
            return ""
        if window and LAST_SCREENSHOT_SIZE.get("window"):
            return (f"\n操作后截图：{path}（窗口「{LAST_SCREENSHOT_SIZE.get('window')}」内坐标，"
                    f"左上角屏幕({LAST_SCREENSHOT_SIZE.get('origin_x')},"
                    f"{LAST_SCREENSHOT_SIZE.get('origin_y')})）")
        return f"\n操作后截图：{path}（全屏坐标）"
    except Exception:
        return ""


def _cell_rect(cell: str, step: int = None):
    """返回格子编号对应的图像内区域 (x, y, w, h)。"""
    m = re.fullmatch(r"([A-Za-z]+)(\d+)", str(cell or "").strip())
    if not m:
        return None
    letters = m.group(1).upper()
    row = int(m.group(2))
    if row < 1:
        return None
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - ord("A") + 1)
    col -= 1
    if col < 0:
        return None
    step = max(1, int(step or GRID_SIZE))
    return (col * step, (row - 1) * step, step, step)


def _ocr_point_in_rect(image_path: str, x0: int, y0: int, w: int, h: int,
                       timeout: int = 8):
    """在截图的指定小区域里 OCR，返回最靠近区域中心的文字行中心（图像坐标）。"""
    if not image_path or not os.path.isfile(image_path):
        return None
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return None
    try:
        from PIL import Image
        with Image.open(image_path) as im:
            box = (max(0, x0), max(0, y0),
                   min(im.width, x0 + w), min(im.height, y0 + h))
            if box[2] <= box[0] or box[3] <= box[1]:
                return None
            crop = im.crop(box)
            tmp = os.path.join(CUA_DIR, f"ocr_cell_{int(time.time() * 1000)}.png")
            crop.save(tmp)
    except Exception:
        return None
    tessdata = _tessdata_dir()
    lang = "chi_sim+eng" if tessdata else "eng"
    cmd = [tesseract, tmp, "stdout", "-l", lang, "--psm", "6"]
    if tessdata:
        cmd += ["--tessdata-dir", tessdata]
    cmd.append("tsv")
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    try:
        out = subprocess.run(cmd, env=env, capture_output=True, text=True,
                             timeout=timeout)
    except Exception:
        return None
    lines: dict = {}
    for row in (out.stdout or "").splitlines():
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            left = int(cols[6]); top = int(cols[7])
            ww = int(cols[8]); hh = int(cols[9])
        except Exception:
            continue
        if ww <= 0 or hh <= 0:
            continue
        key = (cols[2], cols[3], cols[4])
        lines.setdefault(key, []).append((left, top, ww, hh, text))
    if not lines:
        return None
    cx_rel = (box[2] - box[0]) / 2.0
    cy_rel = (box[3] - box[1]) / 2.0
    best = None
    for words in lines.values():
        left = min(wd[0] for wd in words)
        top = min(wd[1] for wd in words)
        right = max(wd[0] + wd[2] for wd in words)
        bottom = max(wd[1] + wd[3] for wd in words)
        if right - left < 4 or bottom - top < 4:
            continue
        cx = (left + right) / 2.0
        cy = (top + bottom) / 2.0
        dist = (cx - cx_rel) ** 2 + (cy - cy_rel) ** 2
        if best is None or dist < best[0]:
            best = (dist, box[0] + int(cx), box[1] + int(cy))
    if best:
        return best[1], best[2]
    return None


def prepare_cua_click(x: int = None, y: int = None, window: str = "",
                      element: str = "", cell: str = "",
                      maximize: bool = False, clicks: int = 1):
    element = str(element).strip() if element else ""
    window = str(window).strip() if window else ""
    cell = str(cell).strip() if cell else ""
    try:
        clicks = max(1, min(int(clicks or 1), 3))
    except (TypeError, ValueError):
        clicks = 1
    origin = (0, 0)
    shot_window = ""
    if cell:
        if not LAST_SCREENSHOT_SIZE.get("width"):
            t_computer_screenshot(window=window, grid=True)
        step = int(LAST_SCREENSHOT_SIZE.get("grid_size") or GRID_SIZE)
        xy = _cell_to_xy(cell, LAST_SCREENSHOT_SIZE.get("width", 0),
                         LAST_SCREENSHOT_SIZE.get("height", 0), step)
        if xy is None:
            return "无效的格子坐标，格式如 B3"
        x, y = xy
        # 网格中心点对细长控件可能点偏：先在格子小图里 OCR，吸附到最近文字行中心
        try:
            rect = _cell_rect(cell, step)
            if rect:
                raw = (LAST_SCREENSHOT_SIZE.get("raw_path")
                       or LAST_SCREENSHOT_SIZE.get("path") or "")
                refined = _ocr_point_in_rect(raw, *rect)
                if refined:
                    x, y = refined
        except Exception:
            pass
        origin = (int(LAST_SCREENSHOT_SIZE.get("origin_x", 0)),
                  int(LAST_SCREENSHOT_SIZE.get("origin_y", 0)))
        shot_window = str(LAST_SCREENSHOT_SIZE.get("window") or "")
    if not element and not cell:
        try:
            x = int(x)
            y = int(y)
        except (TypeError, ValueError):
            return "需要 element（控件名）、格子编号（如 B3）或整数 x/y 坐标。"
    action_id = f"cua_{int(time.time() * 1000)}"
    draft = {"kind": "click", "window": window, "element": element,
             "maximize": bool(maximize), "clicks": clicks}
    if element:
        lines = [f"操作：点击控件「{element}」"]
        if clicks > 1:
            lines[0] += f"（{clicks} 次）"
    else:
        draft["x"] = x
        draft["y"] = y
        relative = bool(window or cell)
        draft["relative"] = relative
        if cell:
            draft["cell"] = cell
            draft["origin_x"], draft["origin_y"] = origin
            lines = [f"操作：点击格子 {cell}"]
        elif window:
            lines = [f"操作：点击窗口「{window}」内坐标 ({x}, {y})"]
        else:
            lines = [f"操作：点击屏幕坐标 ({x}, {y})"]
        if clicks > 1:
            lines[0] += f"（{clicks} 次）"
        if cell and shot_window:
            lines.append(f"（相对截图窗口：「{shot_window}」）")
    if _cua_auto_active() or FULL_ACCESS["on"]:
        if not CUA_STATE.get("connected"):
            return "电脑操作已撤销"
        try:
            return execute_cua_draft(draft)
        except Exception as exc:  # noqa: BLE001
            return f"电脑操作失败：{str(exc)[:160]}"
    PENDING_CUA[action_id] = draft
    if window:
        lines.append(f"目标窗口：{window}")
    with BUS_LOCK:
        BUS["pendingAction"] = {
            "id": action_id,
            "source": "cua",
            "title": ("在你的电脑上点击这个控件？" if element
                      else "在你的电脑上执行点击？"),
            "summaryLines": lines,
            "stakes": "computer",
            "options": [{"phrase": "Do it", "choice": "do"},
                        {"phrase": "Cancel", "choice": "cancel"}],
        }
    return "已准备点击操作，等待用户确认。请让用户确认执行，不要说已经完成。"


def prepare_cua_type(text, window="", element="", replace=False,
                    maximize: bool = False):
    text = str(text) if text else ""
    window = str(window).strip() if window else ""
    element = str(element).strip() if element else ""
    if len(text) > 2000:
        return "输入内容过长（上限 2000 字符）"
    if not text:
        return "输入内容为空"
    action_id = f"cua_{int(time.time() * 1000)}"
    draft = {"kind": "type", "text": text, "window": window,
             "element": element, "replace": bool(replace),
             "maximize": bool(maximize)}
    if _cua_auto_active() or FULL_ACCESS["on"]:
        if not CUA_STATE.get("connected"):
            return "电脑操作已撤销"
        try:
            return execute_cua_draft(draft)
        except Exception as exc:  # noqa: BLE001
            return f"电脑操作失败：{str(exc)[:120]}"
    PENDING_CUA[action_id] = draft
    lines = [f"操作：输入 {len(text)} 个字符",
             f"内容：{text[:200]}"]
    if element:
        lines.append(f"输入到控件：「{element}」")
        if replace:
            lines.append("方式：替换原内容")
    if window:
        lines.append(f"目标窗口：{window}")
    with BUS_LOCK:
        BUS["pendingAction"] = {
            "id": action_id,
            "source": "cua",
            "title": ("在这个输入框里输入文字？" if element
                      else "在你的电脑上输入这段文字？"),
            "summaryLines": lines,
            "stakes": "computer",
            "options": [{"phrase": "Do it", "choice": "do"},
                        {"phrase": "Cancel", "choice": "cancel"}],
        }
    return "已准备输入操作，等待用户确认。请让用户确认执行，不要说已经完成。"


def t_computer_click(x: int = None, y: int = None, window: str = "",
                     element: str = "", cell: str = "",
                     maximize: bool = False, clicks: int = 1):
    return prepare_cua_click(x, y, window, element, cell, maximize, clicks)


def t_computer_type(text, window="", element="", replace=False,
                    maximize: bool = False):
    return prepare_cua_type(text, window, element, replace, maximize)


def prepare_cua_key(key: str = "", window: str = "", repeat: int = 1,
                    maximize: bool = False):
    key = str(key or "").strip()
    window = str(window).strip() if window else ""
    if not key:
        return "缺少按键名（如 Return、Escape、Tab、ctrl+a）"
    if not re.fullmatch(r"[A-Za-z0-9_+\-]{1,40}", key):
        return "按键格式不合法（如 Return、Escape、ctrl+l、alt+F4）"
    try:
        repeat = max(1, min(int(repeat or 1), 10))
    except (TypeError, ValueError):
        repeat = 1
    action_id = f"cua_{int(time.time() * 1000)}"
    draft = {"kind": "key", "key": key, "window": window,
             "repeat": repeat, "maximize": bool(maximize)}
    if _cua_auto_active() or FULL_ACCESS["on"]:
        if not CUA_STATE.get("connected"):
            return "电脑操作已撤销"
        try:
            return execute_cua_draft(draft)
        except Exception as exc:  # noqa: BLE001
            return f"电脑操作失败：{str(exc)[:160]}"
    PENDING_CUA[action_id] = draft
    lines = [f"操作：按键 {key}"]
    if repeat > 1:
        lines[0] += f"（{repeat} 次）"
    if window:
        lines.append(f"目标窗口：{window}")
    with BUS_LOCK:
        BUS["pendingAction"] = {
            "id": action_id,
            "source": "cua",
            "title": "在你的电脑上按这个键？",
            "summaryLines": lines,
            "stakes": "computer",
            "options": [{"phrase": "Do it", "choice": "do"},
                        {"phrase": "Cancel", "choice": "cancel"}],
        }
    return "已准备按键操作，等待用户确认。请让用户确认执行，不要说已经完成。"


def t_computer_key(key: str = "", window: str = "", repeat: int = 1,
                   maximize: bool = False):
    return prepare_cua_key(key, window, repeat, maximize)


def _tile_placements(n: int, screen_w: int, screen_h: int,
                     layout: str, gap: int = 8) -> list[tuple[int, int, int, int]]:
    """根据窗口数量和布局计算每个窗口的 x,y,w,h。"""
    gap = max(0, int(gap or 0))
    n = max(1, int(n or 1))
    half_w = (screen_w - gap) // 2
    half_h = (screen_h - gap) // 2
    layout = str(layout or "left-right").strip().lower()
    if layout in ("left-right", "left_right", "lr"):
        return [(0 if i == 0 else half_w + gap, 0, half_w, screen_h)
                for i in range(min(n, 2))]
    if layout in ("top-bottom", "top_bottom", "tb"):
        return [(0, 0 if i == 0 else half_h + gap, screen_w, half_h)
                for i in range(min(n, 2))]
    if layout in ("grid", "2x2"):
        count = min(n, 4)
        return [((0 if i % 2 == 0 else half_w + gap),
                 (0 if i < 2 else half_h + gap),
                 half_w, half_h) for i in range(count)]
    return []


def _list_visible_windows() -> list[tuple[str, str]]:
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return []
    try:
        out = subprocess.run([xdotool, "search", "--onlyvisible", "--name", ".*"],
                             env=_gui_env(), capture_output=True, text=True,
                             timeout=10)
    except Exception:
        return []
    ids = [i for i in (out.stdout or "").split() if i.strip()]
    result = []
    for wid in ids[:20]:
        try:
            name_out = subprocess.run([xdotool, "getwindowname", wid],
                                      env=_gui_env(), capture_output=True,
                                      text=True, timeout=5)
            result.append((wid, (name_out.stdout or "").strip()))
        except Exception:
            result.append((wid, ""))
    return result


def t_arrange_windows(layout: str = "left-right",
                      windows: any = None,
                      gap: int = 8) -> str:
    """把本地窗口按布局排列：left-right / top-bottom / grid。"""
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return "排列失败：未找到 xdotool"
    try:
        geo_out = subprocess.run([xdotool, "getdisplaygeometry"],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=10)
        parts = (geo_out.stdout or "").split()
        screen_w, screen_h = int(parts[0]), int(parts[1])
    except Exception:
        return "排列失败：无法读取屏幕尺寸"
    gap = max(0, int(gap or 0))
    all_windows = _list_visible_windows()
    if isinstance(windows, str):
        wanted = [w.strip() for w in windows.split(",") if w.strip()]
    elif isinstance(windows, list):
        wanted = [str(w).strip() for w in windows if str(w).strip()]
    else:
        wanted = []
    if wanted:
        chosen = []
        for title in wanted:
            for wid, name in all_windows:
                if title.lower() in name.lower() and (wid, name) not in chosen:
                    chosen.append((wid, name))
                    break
    else:
        chosen = all_windows[:4]
    if len(chosen) < 2:
        return "排列失败：可排列窗口少于 2 个"
    layout = str(layout or "left-right").strip().lower()
    coords = _tile_placements(len(chosen), screen_w, screen_h, layout, gap)
    if not coords:
        return f"不支持的布局：{layout}"
    placements = [(chosen[i][0], chosen[i][1], *coords[i])
                  for i in range(min(len(chosen), len(coords)))]
    for wid, name, x, y, w, h in placements:
        try:
            subprocess.run([xdotool, "windowmove", wid, str(x), str(y)],
                           env=_gui_env(), capture_output=True, timeout=10)
            subprocess.run([xdotool, "windowsize", wid, str(w), str(h)],
                           env=_gui_env(), capture_output=True, timeout=10)
        except Exception:
            pass
    names = "、".join(n or wid for wid, n, *_ in placements)
    return f"已按 {layout} 排列 {len(placements)} 个窗口：{names}"

def _xdotool_type_text(xdotool: str, text: str, env: dict) -> None:
    """用 xdotool 输入文本；非 ASCII 逐字发送并自适应调整间隔。

    0.3 秒在较慢的输入框（如 Electron 搜索框）仍可能丢字或错字，因此默认
    0.5 秒，并按单字注入耗时动态放慢/回落，上限 2 秒。
    """
    def _type_stdin(chunk: str) -> None:
        proc = subprocess.run([xdotool, "type", "--delay", "20", "--file", "-"],
                              env=env, input=chunk.encode("utf-8"),
                              capture_output=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or b"").decode("utf-8", "replace")[-120:])

    if str(text).isascii():
        _type_stdin(text)
        return
    base_delay = 0.5
    delay = base_delay
    max_delay = 2.0
    buf = ""
    for ch in text:
        if ord(ch) < 128:
            buf += ch
            continue
        if buf:
            _type_stdin(buf)
            buf = ""
        started = time.monotonic()
        proc = subprocess.run(
            [xdotool, "type", "--clearmodifiers", "--delay", "20", "--", ch],
            env=env, capture_output=True, timeout=10)
        elapsed = time.monotonic() - started
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or b"").decode("utf-8", "replace")[-120:])
        if elapsed > 0.2:
            delay = min(max_delay, max(delay, elapsed * 2.0) * 1.25)
        else:
            delay = max(base_delay, delay * 0.9)
        time.sleep(delay)
    if buf:
        _type_stdin(buf)


def _execute_cua_draft_win(d: dict) -> str:
    """Windows 上执行已确认的电脑操作（win_cua 的 UIA/Win32 原语）。"""
    if WC is None:
        raise RuntimeError("Windows 电脑操作模块未加载（win_cua）")
    kind = str(d.get("kind") or "").strip()
    window = str(d.get("window") or "").strip()
    actual = ""
    already_focused = False
    if window:
        hwnd, actual = WC._find_window(window)
        if not hwnd:
            try:
                wins = WC.list_windows()
            except Exception:
                wins = []
            names = "、".join(str(w.get("title", "")) for w in wins[:8])
            raise RuntimeError(
                f"没找到窗口：{window}。当前可见窗口：{names or '无'}")
        if d.get("maximize"):
            WC.maximize_window(window)
        WC._focus_window(actual)
        time.sleep(0.15)
        already_focused = True
    if kind == "click":
        element = str(d.get("element") or "").strip()
        try:
            clicks = max(1, min(int(d.get("clicks") or 1), 3))
        except (TypeError, ValueError):
            clicks = 1
        if element:
            if not window:
                raise RuntimeError("按控件名点击需要指定目标窗口")
            target = WC._click_control(actual, element,
                                       already_focused=already_focused)
            label = f"已点击控件「{target}」"
            if clicks > 1:
                label += f" x{clicks}"
            cua_activity("点击", element)
            return label + (f"（{actual}）" if actual else "") \
                + _post_action_snapshot(window)
        x, y = d.get("x"), d.get("y")
        if x is None or y is None:
            raise ValueError("缺少点击坐标")
        xi, yi = int(x), int(y)
        if d.get("relative"):
            ox, oy = int(d.get("origin_x") or 0), int(d.get("origin_y") or 0)
            if "origin_x" not in d and "origin_y" not in d and window:
                rect = WC.window_rect(window)
                if rect:
                    ox, oy = rect[0], rect[1]
            xi += ox
            yi += oy
        for _ in range(clicks):
            WC._screen_click(xi, yi)
            if clicks > 1:
                time.sleep(0.08)
        cua_activity("点击", f"({xi}, {yi}) x{clicks}")
        if d.get("cell"):
            msg = f"已点击格子 {d.get('cell')}，实际屏幕坐标 ({xi}, {yi})"
        elif d.get("relative") and window:
            msg = (f"已点击窗口「{actual or window}」内坐标 "
                   f"({int(x)}, {int(y)})，实际屏幕坐标 ({xi}, {yi})")
        else:
            msg = f"已点击 ({xi}, {yi})"
        if clicks > 1:
            msg += f" x{clicks}"
        return msg + _post_action_snapshot(window)
    if kind == "type":
        text = str(d.get("text") or "")
        if not text:
            raise ValueError("输入内容为空")
        if len(text) > 2000:
            raise ValueError("输入内容过长")
        element = str(d.get("element") or "").strip()
        if element:
            if not window:
                raise ValueError("指定输入框时需要目标窗口")
            target = WC._type_into_control(actual, element, text,
                                           bool(d.get("replace")),
                                           already_focused=already_focused)
            label = f"已在控件「{target}」输入 {len(text)} 个字符"
        else:
            if d.get("replace"):
                WC._send_keys("^a", "")
                time.sleep(0.1)
                WC._send_keys("{BS}", "")
            WC._type_text(text, "")
            label = f"已输入 {len(text)} 个字符"
        cua_activity("输入", f"{len(text)} 个字符")
        return label + (f"（{actual}）" if actual else "") \
            + _post_action_snapshot(window)
    if kind == "key":
        key = str(d.get("key") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_+\-]{1,40}", key):
            raise ValueError("按键格式不合法（如 Return、Escape、ctrl+a、Tab）")
        try:
            repeat = max(1, min(int(d.get("repeat") or 1), 10))
        except (TypeError, ValueError):
            repeat = 1
        WC.send_key(key, "" if already_focused else actual, repeat)
        cua_activity("按键", key)
        label = f"已按键 {key}"
        if repeat > 1:
            label += f"（{repeat} 次）"
        return label + _post_action_snapshot(window)
    raise ValueError(f"未知操作类型：{kind}")


def execute_cua_draft(draft: dict) -> str:
    """执行已确认的本地电脑操作（点击/输入/按键）。"""
    if not CUA_STATE.get("connected"):
        raise RuntimeError("电脑操作已撤销")
    d = draft or {}
    kind = str(d.get("kind") or "").strip()
    window = str(d.get("window") or "").strip()
    maximize = bool(d.get("maximize"))
    if os.name == "nt":
        return _execute_cua_draft_win(d)
    xdotool = shutil.which("xdotool")
    if not xdotool:
        raise RuntimeError("未找到 xdotool")
    env = _gui_env()
    wid, actual = ("", "")
    if window:
        wid, actual = _find_window(window)
        # AT-SPI 窗口名与 X11 标题可能不同：找不到 X 窗口时仍尝试原生控件操作，
        # 只有需要几何坐标时才报错。
        if wid:
            if maximize:
                _maximize_window(actual)
            _activate_window(wid)
            time.sleep(0.12)
    if kind == "click":
        element = str(d.get("element") or "").strip()
        try:
            clicks = max(1, min(int(d.get("clicks") or 1), 3))
        except (TypeError, ValueError):
            clicks = 1
        if element:
            try:
                if _atspi_click_native(window, element):
                    cua_activity("点击", element)
                    return f"已点击控件「{element}」" + _post_action_snapshot(window)
            except Exception:
                pass
        x = d.get("x")
        y = d.get("y")
        relative = bool(d.get("relative"))
        if element and (x is None or y is None):
            center = _find_element_center(window, element)
            if not center:
                wins = _linux_window_list() if os.name != "nt" else []
                names = "、".join(w.get("title", "") for w in wins[:6])
                raise ValueError(
                    f"没找到控件「{element}」。请先 computer_screenshot(window=..., grid=true) "
                    "再用 cell（如 B3）点击，或用 computer_key 按键；"
                    f"当前可见窗口：{names or '无'}")
            x, y = center
            relative = False
        if x is None or y is None:
            raise ValueError("缺少点击坐标")
        xi, yi = int(x), int(y)
        if relative:
            if d.get("cell") and ("origin_x" in d or "origin_y" in d):
                sx = xi + int(d.get("origin_x") or 0)
                sy = yi + int(d.get("origin_y") or 0)
            elif window:
                geo = _window_geometry(wid) if wid else None
                if not geo:
                    wins = _linux_window_list() if os.name != "nt" else []
                    names = "、".join(w.get("title", "") for w in wins[:8])
                    raise RuntimeError(
                        f"没找到窗口：{window}。当前可见窗口：{names or '无'}")
                sx, sy = xi + geo[0], yi + geo[1]
            else:
                sx, sy = xi, yi
        else:
            sx, sy = xi, yi
        subprocess.run([xdotool, "mousemove", str(sx), str(sy)],
                       env=env, check=True, timeout=10)
        time.sleep(0.05)
        if clicks > 1:
            subprocess.run([xdotool, "click", "--repeat", str(clicks),
                            "--delay", "80", "1"],
                           env=env, check=True, timeout=10)
        else:
            subprocess.run([xdotool, "click", "1"], env=env, check=True, timeout=10)
        cua_activity("点击", f"({sx}, {sy}) x{clicks}")
        if relative and window:
            msg = (f"已点击窗口「{actual or window}」内坐标 ({xi}, {yi})，"
                   f"实际屏幕坐标 ({sx}, {sy})")
        elif d.get("cell"):
            msg = f"已点击格子 {d.get('cell')}，实际屏幕坐标 ({sx}, {sy})"
        else:
            msg = f"已点击 ({sx}, {sy})"
        if clicks > 1:
            msg += f" x{clicks}"
        return msg + _post_action_snapshot(window)
    if kind == "type":
        text = str(d.get("text") or "")
        if not text:
            raise ValueError("输入内容为空")
        if len(text) > 2000:
            raise ValueError("输入内容过长")
        element = str(d.get("element") or "").strip()
        native_done = False
        if element:
            try:
                native_done = _atspi_type_native(window, element, text,
                                                bool(d.get("replace")))
            except Exception:
                native_done = False
        if not native_done and element:
            center = _find_element_center(window, element)
            if not center:
                raise ValueError(
                    f"没找到输入框「{element}」。请先 computer_screenshot(window=..., grid=true)，"
                    "再用 computer_click(window=..., cell=...) 聚焦输入框，然后 "
                    "computer_type(text=...)；或直接点击输入框后再输入。")
            try:
                fx, fy = int(center[0]), int(center[1])
                subprocess.run([xdotool, "mousemove", str(fx), str(fy)],
                               env=env, capture_output=True, timeout=10)
                subprocess.run([xdotool, "click", "1"],
                               env=env, capture_output=True, timeout=10)
                time.sleep(0.1)
            except Exception:
                pass
        if (not native_done) and d.get("replace"):
            try:
                subprocess.run([xdotool, "key", "--clearmodifiers", "ctrl+a"],
                               env=env, capture_output=True, timeout=10)
                subprocess.run([xdotool, "key", "--clearmodifiers", "BackSpace"],
                               env=env, capture_output=True, timeout=10)
            except Exception:
                pass
        if not native_done:
            _xdotool_type_text(xdotool, text, env)
        cua_activity("输入", f"{len(text)} 个字符")
        return f"已输入 {len(text)} 个字符" + _post_action_snapshot(window)
    if kind == "key":
        key = str(d.get("key") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_+\-]{1,40}", key):
            raise ValueError("按键格式不合法（如 Return、Escape、ctrl+a、Tab）")
        try:
            repeat = max(1, min(int(d.get("repeat") or 1), 10))
        except (TypeError, ValueError):
            repeat = 1
        cmd = [xdotool, "key", "--clearmodifiers", "--delay", "50"]
        if repeat > 1:
            cmd += ["--repeat", str(repeat)]
        cmd += ["--", key]
        proc = subprocess.run(cmd, env=env, capture_output=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or b"").decode("utf-8", "replace")[-120:])
        cua_activity("按键", key)
        return f"已按键 {key}" + _post_action_snapshot(window)
    raise ValueError(f"未知操作类型：{kind}")



def _find_window(title: str):
    """按标题子串查找本地窗口，优先可见、标题精确、面积最大的窗口。"""
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return None, ""
    query = str(title or "").strip()
    try:
        if query:
            out = subprocess.run([xdotool, "search", "--name", query],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=10)
        else:
            out = subprocess.run([xdotool, "getactivewindow"],
                                 env=_gui_env(), capture_output=True, text=True,
                                 timeout=10)
        ids = [i for i in (out.stdout or "").split() if i.strip()]
    except Exception:
        return None, ""
    if query:
        # 标题可能是动态的（如 LX Music 用当前歌曲名做标题），也按 WM_CLASS 找可见窗口
        q_l0 = query.lower()
        try:
            extra = [it["id"] for it in _linux_window_list(only_visible=True)
                     if q_l0 in (str(it.get("title") or "") + " "
                                 + str(it.get("wm_class") or "")).lower()]
        except Exception:
            extra = []
        for e in extra:
            if e not in ids:
                ids.append(e)
    if not ids:
        return None, ""
    if not query:
        wid = ids[0].strip()
        info = _window_info(wid)
        return wid, (info.get("title") or "")
    q_l = query.lower()
    candidates = []
    for wid in ids[:30]:
        info = _window_info(wid)
        name = info.get("title") or ""
        name_l = name.lower()
        area = int(info.get("area", 0) or 0)
        visible = 1 if info.get("visible", True) else 0
        exact = 1 if name_l == q_l else 0
        covered = 1 if name_l and q_l in name_l else 0
        tiny = 1 if area < 100000 else 0
        score = (visible * 10_000_000 + exact * 1_000_000
                 + covered * 100_000 + min(area, 9_000_000)
                 - tiny * 100_000_000)
        candidates.append((score, wid, name or query))
    candidates.sort(key=lambda it: it[0], reverse=True)
    if not candidates:
        return None, ""
    _, wid, name = candidates[0]
    return wid, name


def _window_child_ids(wid: str) -> list[str]:
    """用 xwininfo 读取子窗口 id。"""
    if not wid:
        return []
    xwininfo = shutil.which("xwininfo")
    if not xwininfo:
        return []
    try:
        out = subprocess.run([xwininfo, "-children", "-id", str(wid)],
                             env=_gui_env(), capture_output=True, text=True,
                             timeout=10)
    except Exception:
        return []
    ids = []
    for line in (out.stdout or "").splitlines():
        m = re.search(r"0x[0-9a-fA-F]+", line)
        if m and "children" not in line.lower():
            cid = m.group(0)
            if cid != str(wid):
                ids.append(cid)
    return list(dict.fromkeys(ids))[:80]


def _elements(window: str, query: str = "", limit: int = 80) -> list:
    """尽力枚举窗口或其子窗口，返回可点击项。"""
    wid, actual = _find_window(window)
    if not wid:
        return []
    xdotool = shutil.which("xdotool")
    items = []
    q = str(query or "").strip().lower()
    for cid in ([wid] + _window_child_ids(wid))[:limit]:
        name = actual
        if xdotool:
            try:
                out = subprocess.run([xdotool, "getwindowname", str(cid)],
                                     env=_gui_env(), capture_output=True,
                                     text=True, timeout=5)
                name = (out.stdout or "").strip() or actual
            except Exception:
                name = actual
        if q and q not in name.lower() and q not in actual.lower():
            continue
        items.append({"type": "window", "name": name, "kind": "element"})
    try:
        atspi_items = _atspi_controls(actual or window, q, limit)
    except Exception:
        atspi_items = []
    if atspi_items:
        seen = {str(i.get("name", "")).lower() for i in items}
        for it in atspi_items:
            if str(it.get("name", "")).lower() not in seen:
                items.append(it)
                seen.add(str(it.get("name", "")).lower())
    return items[:limit]


def _atspi_module():
    try:
        import pyatspi  # type: ignore
        return pyatspi
    except Exception:
        pass
    # venv may not contain python3-pyatspi/gi; fall back to system dist-packages
    for p in ("/usr/lib/python3/dist-packages",):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    try:
        import pyatspi  # type: ignore
        return pyatspi
    except Exception:
        return None


def _atspi_find_window(window: str):
    pyatspi = _atspi_module()
    if pyatspi is None:
        return None, None
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception:
        return None, None
    q = str(window or "").strip().lower()
    if not q:
        try:
            _, active = _find_window("")
            q = str(active or "").strip().lower()
        except Exception:
            q = ""
    try:
        napps = desktop.child_count if hasattr(desktop, "child_count") else desktop.childCount
    except Exception:
        napps = 0
    for i in range(napps):
        try:
            app = desktop.getChildAtIndex(i)
        except Exception:
            continue
        if app is None:
            continue
        app_name = str(getattr(app, "name", "") or "")
        try:
            nw = app.child_count if hasattr(app, "child_count") else app.childCount
        except Exception:
            nw = 0
        for j in range(nw):
            try:
                w = app.getChildAtIndex(j)
            except Exception:
                continue
            if w is None:
                continue
            wname = str(getattr(w, "name", "") or "")
            if q and q not in wname.lower() and q not in app_name.lower():
                continue
            return app, w
    return None, None


_ATSPI_INTERESTING_ROLES = {
    "push button", "toggle button", "check box", "radio button",
    "text", "entry", "password text", "combo box", "menu item",
    "menu", "tab", "link", "slider", "spin button", "search box",
    "terminal", "tree table", "table", "list", "scroll bar",
}


def _atspi_controls(window: str, query: str = "", limit: int = 80) -> list:
    pyatspi = _atspi_module()
    if pyatspi is None:
        return []
    app, win = _atspi_find_window(window)
    if win is None:
        return []
    results = []
    ql = str(query or "").strip().lower()

    def walk(o, depth=0):
        if o is None or len(results) >= limit:
            return
        try:
            role = o.get_role_name()
            name = str(getattr(o, "name", "") or "").strip()
        except Exception:
            return
        try:
            ext = o.get_extents(pyatspi.XY_SCREEN)
            x, y, w, h = ext.x, ext.y, ext.width, ext.height
        except Exception:
            x = y = w = h = 0
        if (name and role in _ATSPI_INTERESTING_ROLES
                and w > 0 and h > 0):
            if not ql or ql in name.lower() or ql in role.lower():
                results.append({
                    "type": role, "name": name, "kind": "accessible",
                    "x": int(x + w // 2), "y": int(y + h // 2),
                    "width": int(w), "height": int(h),
                })
        if depth < 14:
            try:
                n = o.child_count if hasattr(o, "child_count") else o.childCount
            except Exception:
                n = 0
            for k in range(n):
                try:
                    walk(o.getChildAtIndex(k), depth + 1)
                except Exception:
                    continue

    try:
        walk(win)
    except Exception:
        pass
    return results[:limit]


def _accessibility_status() -> str:
    pyatspi = _atspi_module()
    if pyatspi is None:
        return "AT-SPI 未安装（apt install python3-pyatspi）"
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        napps = desktop.child_count if hasattr(desktop, "child_count") else desktop.childCount
    except Exception:
        napps = 0
    gs = ""
    try:
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface",
             "toolkit-accessibility"],
            capture_output=True, text=True, timeout=5)
        gs = (out.stdout or "").strip()
    except Exception:
        gs = "未知"
    env_parts = []
    for v in ("ACCESSIBILITY_ENABLED", "QT_ACCESSIBILITY", "GTK_MODULES", "AT_SPI_BUS_ADDRESS"):
        if os.environ.get(v):
            env_parts.append(v)
    env_txt = ",".join(env_parts) if env_parts else "未设置"
    return (f"AT-SPI 可用；桌面应用 {napps} 个；gsettings toolkit-accessibility={gs}；"
            f"环境变量={env_txt}")


def _atspi_find_accessible(window: str, element: str):
    """按元素名查找 AT-SPI 原生 accessible 对象；失败返回 None。"""
    q = str(element or "").strip().lower()
    if not q:
        return None
    pyatspi = _atspi_module()
    if pyatspi is None:
        return None
    try:
        app, win = _atspi_find_window(window)
    except Exception:
        app, win = None, None
    if win is None:
        return None
    candidates = []

    def child_at(o, i):
        for meth in ("getChildAtIndex", "get_child_at_index"):
            if hasattr(o, meth):
                try:
                    return getattr(o, meth)(i)
                except Exception:
                    return None
        return None

    def score_candidate(o, name):
        score = 0
        if name.lower() == q:
            score += 100
        elif name.lower().startswith(q):
            score += 20
        try:
            if (hasattr(o, "is_action") and o.is_action()) \
                    or (hasattr(o, "is_editable_text") and o.is_editable_text()) \
                    or (hasattr(o, "is_value") and o.is_value()):
                score += 60
        except Exception:
            pass
        try:
            role = str(o.get_role_name() or "").strip().lower()
        except Exception:
            role = ""
        if role in _ATSPI_INTERESTING_ROLES:
            score += 20
        try:
            ss = o.get_state_set()
            if ss.contains(pyatspi.STATE_ENABLED):
                score += 10
            if ss.contains(pyatspi.STATE_VISIBLE):
                score += 10
            if ss.contains(pyatspi.STATE_SHOWING):
                score += 5
        except Exception:
            pass
        # Prefer leaf/actionable controls over large containers.
        try:
            if int(getattr(o, "child_count", getattr(o, "childCount", 0)) or 0) == 0:
                score += 5
        except Exception:
            pass
        return score

    def walk(o, depth=0):
        if o is None or depth > 14:
            return
        try:
            name = str(getattr(o, "name", "") or "").strip()
        except Exception:
            name = ""
        if name and q in name.lower():
            candidates.append((score_candidate(o, name), o, name))
        try:
            n = getattr(o, "child_count", None)
            if n is None:
                n = getattr(o, "childCount", 0)
            n = int(n or 0)
        except Exception:
            n = 0
        for i in range(max(0, n)):
            walk(child_at(o, i), depth + 1)

    pyatspi = _atspi_module()
    if pyatspi is None:
        return None
    try:
        walk(win)
    except Exception:
        pass
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _atspi_invoke(obj, method_names):
    """兼容 snake/camel 命名调用。"""
    for name in method_names:
        if hasattr(obj, name):
            try:
                return getattr(obj, name)()
            except Exception:
                continue
    return None


def _atspi_click_native(window: str, element: str) -> bool:
    """优先用 AT-SPI 原生动作点击；成功返回 True。"""
    obj = _atspi_find_accessible(window, element)
    if obj is None:
        return False
    try:
        if bool(_atspi_invoke(obj, ["is_action", "isAction"])):
            n = 0
            try:
                n = int(obj.get_n_actions())
            except Exception:
                try:
                    n = int(obj.getNActions())
                except Exception:
                    n = 0
            preferred = {"click", "press", "activate", "default", "do default"}
            for i in range(max(0, n)):
                name = ""
                try:
                    name = str(obj.get_action_name(i) or "").strip().lower()
                except Exception:
                    try:
                        name = str(obj.getActionName(i) or "").strip().lower()
                    except Exception:
                        name = ""
                if name in preferred:
                    try:
                        if obj.do_action(i):
                            return True
                    except Exception:
                        try:
                            if obj.doAction(i):
                                return True
                        except Exception:
                            pass
            if n > 0:
                try:
                    if obj.do_action(0):
                        return True
                except Exception:
                    try:
                        if obj.doAction(0):
                            return True
                    except Exception:
                        pass
    except Exception:
        pass
    return False


def _atspi_type_native(window: str, element: str, text: str,
                      replace: bool = False) -> bool:
    """优先用 AT-SPI 原生文本接口输入；成功返回 True。"""
    obj = _atspi_find_accessible(window, element)
    if obj is None:
        return False
    try:
        editable = None
        if bool(_atspi_invoke(obj, ["is_editable_text", "isEditableText"])):
            try:
                editable = obj.queryEditableText()
            except Exception:
                try:
                    editable = obj.query_editable_text()
                except Exception:
                    editable = None
        if editable is not None:
            setter = None
            for name in ("setTextContents", "set_text_contents", "setTextContents"):
                if hasattr(editable, name):
                    setter = getattr(editable, name)
                    break
            if setter is not None:
                value = text
                if not replace:
                    text_iface = None
                    try:
                        text_iface = obj.queryText()
                    except Exception:
                        try:
                            text_iface = obj.query_text()
                        except Exception:
                            text_iface = None
                    if text_iface is not None:
                        try:
                            count = getattr(text_iface, "characterCount", 0)
                            current = text_iface.getText(0, count)
                            value = str(current or "") + text
                        except Exception:
                            try:
                                count = text_iface.get_character_count()
                                current = text_iface.get_text(0, count)
                                value = str(current or "") + text
                            except Exception:
                                value = text
                try:
                    if setter(value):
                        _atspi_invoke(obj, ["grabFocus", "grab_focus"])
                        return True
                except Exception:
                    pass
        # Value interface for numeric controls
        if bool(_atspi_invoke(obj, ["is_value", "isValue"])):
            try:
                value = float(text)
            except (TypeError, ValueError):
                value = None
            if value is not None:
                try:
                    if obj.set_current_value(value):
                        _atspi_invoke(obj, ["grabFocus", "grab_focus"])
                        return True
                except Exception:
                    try:
                        if obj.setCurrentValue(value):
                            _atspi_invoke(obj, ["grabFocus", "grab_focus"])
                            return True
                    except Exception:
                        pass
    except Exception:
        pass
    return False


def _atspi_element_center(window: str, element: str):
    """从 AT-SPI 无障碍控件树读取元素中心坐标；失败返回 None。"""
    q = str(element or "").strip()
    if not q:
        return None
    try:
        items = _atspi_controls(window, q, 80)
    except Exception:
        items = []
    if not items:
        return None
    ql = q.lower()
    exact = [it for it in items
             if str(it.get("name", "")).strip().lower() == ql]
    for it in (exact or items):
        try:
            if "x" in it and "y" in it:
                return int(it["x"]), int(it["y"])
        except (TypeError, ValueError):
            continue
    return None


def _find_element_center(window: str, element: str):
    """按元素名查找可点击中心坐标（AT-SPI 优先，失败回退 xdotool/OCR）。"""
    q = str(element or "").strip().lower()
    if not q:
        return None
    # AT-SPI 无障碍坐标优先
    try:
        center = _atspi_element_center(window, element)
        if center:
            return center
    except Exception:
        pass
    wid, _ = _find_window(element)
    if wid:
        center = _window_center(wid)
        if center:
            return center
    parent, _ = _find_window(window or element)
    if not parent:
        return None
    xdotool = shutil.which("xdotool")
    for cid in _window_child_ids(parent):
        name = ""
        if xdotool:
            try:
                out = subprocess.run([xdotool, "getwindowname", str(cid)],
                                     env=_gui_env(), capture_output=True,
                                     text=True, timeout=5)
                name = (out.stdout or "").strip().lower()
            except Exception:
                name = ""
        if q in name:
            center = _window_center(cid)
            if center:
                return center
    # OCR 兜底：在窗口截图中按文字定位
    ocr_center = _ocr_find_element_center(window or element, element)
    if ocr_center:
        return ocr_center
    return None


def _window_center(wid: str):
    xdotool = shutil.which("xdotool")
    if not xdotool or not wid:
        return None
    try:
        geo = subprocess.run([xdotool, "getwindowgeometry", str(wid)],
                             env=_gui_env(), capture_output=True, text=True,
                             timeout=10)
        pos = re.search(r"Position:\s*(-?\d+),(-?\d+)", geo.stdout or "")
        size = re.search(r"Geometry:\s*(\d+)x(\d+)", geo.stdout or "")
        if pos and size:
            x = int(pos.group(1)) + int(size.group(1)) // 2
            y = int(pos.group(2)) + int(size.group(2)) // 2
            return x, y
    except Exception:
        return None
    return None


def _tessdata_dir() -> str:
    """返回装有 chi_sim 的 tessdata 目录；没有则返回空串。"""
    candidates = [os.path.join(RUN_DIR, "tessdata"),
                  os.path.join(RUN_DIR, "ui", "tessdata"),
                  "/usr/share/tesseract-ocr/5/tessdata"]
    for d in candidates:
        if os.path.isfile(os.path.join(d, "chi_sim.traineddata")):
            return d
    return ""


def _ocr_find_element_center(window: str, element: str):
    q = str(element or "").strip().lower()
    if not q:
        return None
    wid, _ = _find_window(window) if window else (None, "")
    if not wid:
        wid, _ = _find_window("")
    if not wid:
        wid, _ = _find_window(element)
    if not wid:
        return None
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return None
    try:
        geo = subprocess.run([xdotool, "getwindowgeometry", str(wid)],
                             env=_gui_env(), capture_output=True, text=True,
                             timeout=10)
        pos = re.search(r"Position:\s*(-?\d+),(-?\d+)", geo.stdout or "")
        size = re.search(r"Geometry:\s*(\d+)x(\d+)", geo.stdout or "")
        if not (pos and size):
            return None
        x0, y0 = int(pos.group(1)), int(pos.group(2))
        w, h = int(size.group(1)), int(size.group(2))
    except Exception:
        return None
    scrot = shutil.which("scrot")
    if not scrot:
        return None
    os.makedirs(CUA_DIR, exist_ok=True)
    path = os.path.join(CUA_DIR, f"ocr_{int(time.time())}.png")
    try:
        subprocess.run([scrot, path], env=_gui_env(), capture_output=True,
                       text=True, timeout=30)
        if not os.path.isfile(path):
            return None
        from PIL import Image
        with Image.open(path) as im:
            crop = im.crop((max(0, x0), max(0, y0),
                            min(im.width, x0 + w), min(im.height, y0 + h)))
            scale = 1
            tmp = os.path.join(CUA_DIR, f"ocr_crop_{int(time.time())}.png")
            crop.save(tmp)
    except Exception:
        return None
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return None
    tessdata = _tessdata_dir()
    lang = "chi_sim+eng" if tessdata else "eng"
    cmd = [tesseract, tmp, "stdout", "-l", lang, "--psm", "6"]
    if tessdata:
        cmd += ["--tessdata-dir", tessdata]
    cmd.append("tsv")
    ocr_env = os.environ.copy()
    # 多线程 tesseract 在本机会卡住，限制为单线程
    ocr_env["OMP_THREAD_LIMIT"] = "1"
    try:
        out = subprocess.run(cmd, env=ocr_env, capture_output=True, text=True,
                             timeout=30)
    except Exception:
        return None
    q_compact = q.replace(" ", "")
    # 按文本行合并单词：中文常被 tesseract 拆成多个词（如“基本”+“设置”）
    lines: dict = {}
    for row in (out.stdout or "").splitlines():
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            left = int(cols[6]); top = int(cols[7])
            width = int(cols[8]); height = int(cols[9])
        except Exception:
            continue
        key = (cols[2], cols[3], cols[4])
        lines.setdefault(key, []).append((left, top, width, height, text))
    best = None
    for words in lines.values():
        words.sort(key=lambda w: w[0])
        joined = "".join(w[4] for w in words).lower().replace(" ", "")
        if not q_compact:
            continue
        idx = joined.find(q_compact)
        if idx >= 0:
            start, end = idx, idx + len(q_compact)
        elif q in joined:
            start, end = 0, len(joined)
        else:
            continue
        pos = 0
        boxes = []
        for wl, wt, ww, wh, wtext in words:
            seg = wtext.lower().replace(" ", "")
            if pos + len(seg) > start and pos < end:
                boxes.append((wl, wt, ww, wh))
            pos += len(seg)
        if not boxes:
            continue
        left = min(b[0] for b in boxes)
        top = min(b[1] for b in boxes)
        right = max(b[0] + b[2] for b in boxes)
        bottom = max(b[1] + b[3] for b in boxes)
        width, height = right - left, bottom - top
        center = (x0 + (left + width // 2) // scale,
                  y0 + (top + height // 2) // scale)
        if best is None or width * height > best[2] * best[3]:
            best = (center[0], center[1], width, height)
    if best:
        return best[0], best[1]
    return None


def t_blackboard(text: str = "", shapes: any = None,
                duration: int = 30, background: str = "screen") -> str:
    """全屏显示文字与简单图形：background=screen 时以当前屏幕截图为背景直接叠加标注。"""
    bb_py = sys.executable if os.name == "nt" else shutil.which("python3")
    if not bb_py:
        return "FAIL 未找到可用的 Python"
    try:
        dur = max(1, int(duration or 30))
    except Exception:
        dur = 30
    raw_bg = str(background or "screen").strip().lower()
    if raw_bg in ("screen", "screenshot", "overlay", "transparent", "current", "desktop", "截屏"):
        bg = "screen"
    elif raw_bg in ("black", "white"):
        bg = raw_bg
    else:
        bg = "screen"
    fg = "white" if bg == "black" else ("black" if bg == "white" else "#ff3b30")
    payload = {"text": str(text or ""), "shapes": shapes or [],
               "duration": dur, "bg": bg, "fg": fg}
    os.makedirs(CUA_DIR, exist_ok=True)
    script_path = os.path.join(CUA_DIR, f"blackboard_{int(time.time())}.py")
    data_json = json.dumps(payload, ensure_ascii=False)
    code = f'''import json, math, sys
from PyQt6.QtWidgets import QApplication, QWidget
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPainter, QColor, QPen, QFont

data = json.loads({data_json!r})
app = QApplication(sys.argv)
screen = app.primaryScreen()
backdrop = None
if data.get("bg") == "screen" and screen is not None:
    backdrop = screen.grabWindow(0)

def parse_color(value, default=None):
    v = str(value or "").strip()
    named = {{"red": "#ff3b30", "green": "#34c759", "blue": "#0a84ff",
            "yellow": "#ffd60a", "white": "#ffffff", "black": "#000000",
            "orange": "#ff9500", "cyan": "#32ade6", "purple": "#af52de",
            "magenta": "#ff2d55"}}
    if v.lower() in named:
        v = named[v.lower()]
    if len(v) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in v):
        v = "#" + v
    c = QColor(v) if v else QColor()
    if c.isValid():
        return c
    return QColor(default) if default else None

class Board(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.showFullScreen()
        if data.get("bg") in ("black", "white"):
            self.setStyleSheet("background-color: {{}};".format(data["bg"]))
    def finish(self):
        self.close()
        app.quit()
    def mousePressEvent(self, event):
        self.finish()
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Return,
                           Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.finish()
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if backdrop is not None and not backdrop.isNull():
            p.drawPixmap(self.rect(), backdrop)
        p.setPen(QPen(parse_color(data.get("fg"), "#ffffff"), 3))
        p.setFont(QFont("Sans", 24))
        y = 60
        for line in str(data.get("text") or "").splitlines():
            p.drawText(40, y, line)
            y += 34
        for shape in (data.get("shapes") or []):
            try:
                if not isinstance(shape, str):
                    continue
                parts = shape.split(":", 1)
                kind = parts[0].strip().lower()
                tokens = [t.strip() for t in parts[1].split(",")] if len(parts) > 1 else []
                color = parse_color(data.get("fg"), "#ffffff")
                nums = []
                for tok in tokens:
                    if not tok:
                        continue
                    try:
                        nums.append(int(float(tok)))
                    except Exception:
                        c = parse_color(tok)
                        if c is not None:
                            color = c
                p.setPen(QPen(color, 3))
                if kind == "rect" and len(nums) >= 4:
                    p.drawRect(nums[0], nums[1], nums[2], nums[3])
                elif kind == "circle" and len(nums) >= 3:
                    p.drawEllipse(nums[0]-nums[2], nums[1]-nums[2], nums[2]*2, nums[2]*2)
                elif kind == "line" and len(nums) >= 4:
                    p.drawLine(nums[0], nums[1], nums[2], nums[3])
                elif kind == "arrow" and len(nums) >= 4:
                    p.drawLine(nums[0], nums[1], nums[2], nums[3])
                    ang = math.atan2(nums[3]-nums[1], nums[2]-nums[0])
                    for da in (2.6, -2.6):
                        p.drawLine(nums[2], nums[3],
                                   int(nums[2] + 18*math.cos(ang+da)),
                                   int(nums[3] + 18*math.sin(ang+da)))
            except Exception:
                pass

board = Board()
QTimer.singleShot(int(data.get("duration", 30)) * 1000, app.quit)
sys.exit(app.exec())
'''
    try:
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)
    except Exception as exc:
        return f"FAIL 无法写入黑板脚本：{str(exc)[:80]}"
    try:
        subprocess.Popen([bb_py, script_path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        return f"FAIL 无法启动黑板：{str(exc)[:80]}"
    if bg == "screen":
        return f"已在当前屏幕背景上叠加标注 {dur} 秒（背景 screen，点击或按 Esc 提前关闭）"
    return f"已打开黑板 {dur} 秒，背景 {bg}"


def t_computer_ui(window: str) -> str:
    if not CUA_STATE["connected"]:
        return "电脑操作已撤销，需要重新启用"
    if os.name == "nt":
        if WC is None:
            return "Windows 电脑操作模块未加载（win_cua）"
        hwnd, actual = WC._find_window(str(window or ""))
        if not hwnd:
            try:
                wins = WC.list_windows()
            except Exception:
                wins = []
            names = "、".join(str(w.get("title", "")) for w in wins[:8])
            return f"没找到窗口：{window}。当前可见窗口：{names or '无'}"
        try:
            items = WC._elements(actual, "", limit=80)
        except Exception as exc:  # noqa: BLE001
            return f"枚举控件失败：{str(exc)[:160]}"
        lines = []
        if not items:
            lines.append(f"窗口「{actual}」里没有可列出的控件")
        else:
            for i in items[:40]:
                if i.get("kind") == "menu":
                    lines.append(f"菜单：{i.get('path')}")
                else:
                    lines.append(f"{i.get('type', '控件')}：{i.get('name')}")
        cua_activity("列出窗口控件", actual)
        return f"窗口「{actual}」的可点控件：\n" + "\n".join(lines)
    hwnd, actual = _find_window(str(window or ""))
    if not hwnd:
        return f"没找到窗口：{window}"
    try:
        items = _elements(actual, "", limit=80)
    except Exception as exc:  # noqa: BLE001
        return f"枚举控件失败：{str(exc)[:160]}"
    lines = []
    if not items:
        lines.append(f"窗口「{actual}」里没有可列出的控件")
    else:
        for i in items[:40]:
            if i.get("kind") == "menu":
                lines.append(f"菜单：{i.get('path')}")
            elif i.get("kind") == "accessible":
                nm = i.get('name')
                extra = ""
                if i.get("x") is not None:
                    extra = f" @({i.get('x')},{i.get('y')})"
                lines.append(f"无障碍控件 {i.get('type', '控件')}：{nm}{extra}")
            else:
                lines.append(f"{i.get('type', '控件')}：{i.get('name')}")
    # 辅助功能状态
    try:
        lines.append(f"[辅助功能] {_accessibility_status()}")
    except Exception:
        pass
    cua_activity("列出窗口控件", actual)
    return f"窗口「{actual}」的可点控件：\n" + "\n".join(lines)


def t_computer_control(action: str) -> str:
    act = str(action or "").lower().strip()
    if act in ("disable", "revoke", "off"):
        CUA_STATE["connected"] = False
        CUA_STATE["status"] = "revoked"
        # 撤销权限必须同时退出全自动：否则「恢复电脑操作」后会静默回到免确认执行
        if CUA_AUTO.get("on"):
            set_auto_mode(False)
        cua_activity("撤销电脑操作", "所有电脑工具已停用", status="revoked")
        return "已撤销电脑操作权限"
    if act in ("enable", "on"):
        CUA_STATE["connected"] = True
        CUA_STATE["status"] = "ready · bounded"
        cua_activity("恢复电脑操作", "有界模式已启用")
        return "电脑操作已重新启用（有界模式）"
    if act in ("auto", "auto_on", "automatic", "full_auto", "auto_enable"):
        reply = set_auto_mode(True)
        cua_activity("开启全自动", "GUI 操作不再弹确认")
        # 开启全自动时，如果有刚生成的待确认 GUI 动作，直接执行它
        draft = None
        with BUS_LOCK:
            pending = BUS.get("pendingAction")
            if pending and pending.get("source") == "cua":
                draft = PENDING_CUA.pop(str(pending.get("id")), None)
                BUS["pendingAction"] = None
        if draft:
            try:
                res = execute_cua_draft(draft)
                reply = f"{reply} 已自动执行刚才待确认的操作：{res}"
            except Exception as exc:  # noqa: BLE001
                reply = f"{reply} 刚才待确认的操作执行失败：{str(exc)[:120]}"
        return reply
    if act in ("auto_off", "auto_disable", "manual"):
        reply = set_auto_mode(False)
        cua_activity("关闭全自动", "GUI 操作恢复确认")
        return reply
    return "action 只能是 enable / disable / auto_on / auto_off"


def _her_desktop_ssh(script: str, timeout: int = 30,
                     connect_timeout: int = 10) -> subprocess.CompletedProcess:
    """在远端虚拟桌面（DISPLAY=:99）上执行一段 bash 脚本。"""
    ssh = shutil.which("ssh") or "ssh"
    cmd = [ssh, "-o", "BatchMode=yes",
           "-o", f"ConnectTimeout={connect_timeout}",
           "-o", "StrictHostKeyChecking=accept-new",
           "-p", str(HER_VNC_SSH_PORT), f"root@{HER_VNC_HOST}",
           "DISPLAY=:99 bash -s"]
    if not HER_VNC_HOST:
        return subprocess.CompletedProcess(cmd, 1, b"", b"VPS not configured")
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE)
    try:
        stdout, stderr = proc.communicate(
            input=script.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout = exc.stdout
            stderr = exc.stderr
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(
        cmd, proc.returncode, stdout, stderr)


def _her_redact(text: str) -> str:
    """脱敏日志/活动详情中的常见密钥或密码字段。"""
    value = str(text or "")
    for pattern in _HER_REDACT_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def her_desktop_activity(title: str, detail: str, status: str = "done") -> None:
    with HER_DESKTOP_LOCK:
        HER_DESKTOP_STATE["recent"].append({
            "id": f"her_{int(time.time() * 1000)}", "source": "her_computer",
            "title": _her_redact(title), "detail": _her_redact(detail),
            "status": status, "created_at": time.time()})
        del HER_DESKTOP_STATE["recent"][:-10]


def _her_desktop_health(force: bool = False) -> dict:
    now = time.time()
    with HER_DESKTOP_LOCK:
        cache = dict(HER_DESKTOP_STATE["cache"])
    ttl = 10 if cache.get("online") else 30
    if not force and now - float(cache.get("ts") or 0) < ttl:
        return cache
    online, resolution = False, "unknown"
    try:
        out = _her_desktop_ssh(
            "systemctl is-active her-desktop.service >/dev/null 2>&1 && "
            "xdotool getdisplaygeometry\n", timeout=3, connect_timeout=2)
        if out.returncode == 0:
            parts = (out.stdout or b"").decode("utf-8", "replace").split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                online, resolution = True, f"{parts[0]}x{parts[1]}"
    except Exception:  # noqa: BLE001
        pass
    with HER_DESKTOP_LOCK:
        HER_DESKTOP_STATE["cache"] = {"ts": now, "online": online,
                                      "resolution": resolution}
        return dict(HER_DESKTOP_STATE["cache"])


def _her_vnc_password() -> str:
    try:
        with open(HER_VNC_PASSWORD_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return os.environ.get("HER_VNC_PASSWORD", "")


def her_vnc_session() -> dict:
    health = _her_desktop_health(force=True)
    return {"wsPath": "/os1/her-computer/vnc-ws",
            "password": _her_vnc_password(),
            "readOnlyDefault": False,
            "online": health["online"],
            "resolution": health["resolution"]}



def _her_computer_capture() -> tuple[str, str]:
    """截取远端桌面，返回 (路径, 错误)；成功时错误为空。"""
    os.makedirs(CUA_DIR, exist_ok=True)
    path = os.path.join(CUA_DIR, f"her_screen_{int(time.time() * 1000)}.png")
    script = "scrot -o /tmp/her-shot.png && base64 -w0 /tmp/her-shot.png\n"
    try:
        out = _her_desktop_ssh(script, timeout=30)
    except subprocess.TimeoutExpired:
        return "", "远端截屏超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return "", f"远端截屏失败：{err}"
    try:
        data = base64.b64decode((out.stdout or b"").strip())
    except Exception as exc:  # noqa: BLE001
        return "", f"远端截屏解码失败：{exc}"
    if not data:
        return "", "远端截屏为空"
    with open(path, "wb") as fh:
        fh.write(data)
    her_desktop_activity("截屏", path)
    return path, ""


def t_her_computer_screenshot(grid: bool = False, window: str = "",
                              maximize: bool = False) -> str:
    if not _her_permission_allowed("observe"):
        return "FAIL 权限不足：缺少 observe 范围"
    if window and maximize:
        _her_maximize_window(window)
    path, err = _her_computer_capture()
    if err:
        return err
    try:
        from PIL import Image
        with Image.open(path) as _im:
            LAST_HER_SCREENSHOT_SIZE["width"] = _im.width
            LAST_HER_SCREENSHOT_SIZE["height"] = _im.height
            LAST_HER_SCREENSHOT_SIZE["path"] = path
    except Exception:
        pass
    if grid:
        try:
            grid_path = _draw_grid_overlay(path)
            LAST_HER_SCREENSHOT_SIZE["path"] = grid_path
            her_desktop_activity("截屏", grid_path)
            return f"远端桌面带网格截图已保存：{grid_path}"
        except Exception as exc:  # noqa: BLE001
            return f"远端桌面截图已保存：{path}（网格生成失败：{str(exc)[:80]}）"
    her_desktop_activity("截屏", path)
    return f"远端桌面截图已保存：{path}"


def t_her_computer_arrange_windows(layout: str = "left-right",
                                   windows: any = None,
                                   gap: int = 8) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    # 读取远端屏幕尺寸
    try:
        geo_out = _her_desktop_ssh("xdotool getdisplaygeometry\n", timeout=10)
        parts = (geo_out.stdout or b"").decode("utf-8", "replace").split()
        screen_w, screen_h = int(parts[0]), int(parts[1])
    except Exception:
        return "FAIL 无法读取远端屏幕尺寸"
    # 读取远端窗口列表
    try:
        out = _her_desktop_ssh(
            "for w in $(xdotool search --onlyvisible --name '.*' 2>/dev/null); do "
            "echo \"$w $(xdotool getwindowname $w 2>/dev/null)\"; done\n",
            timeout=20)
        lines = (out.stdout or b"").decode("utf-8", "replace").splitlines()
    except Exception:
        return "FAIL 无法读取远端窗口列表"
    all_windows = []
    for line in lines:
        parts = line.split(None, 1)
        if not parts:
            continue
        wid = parts[0].strip()
        name = parts[1].strip() if len(parts) > 1 else ""
        if wid:
            all_windows.append((wid, name))
    if isinstance(windows, str):
        wanted = [w.strip() for w in windows.split(",") if w.strip()]
    elif isinstance(windows, list):
        wanted = [str(w).strip() for w in windows if str(w).strip()]
    else:
        wanted = []
    if wanted:
        chosen = []
        for title in wanted:
            for wid, name in all_windows:
                if title.lower() in name.lower() and (wid, name) not in chosen:
                    chosen.append((wid, name))
                    break
    else:
        chosen = all_windows[:4]
    if len(chosen) < 2:
        return "FAIL 可排列窗口少于 2 个"
    gap = max(0, int(gap or 0))
    coords = _tile_placements(len(chosen), screen_w, screen_h,
                             str(layout or "left-right"), gap)
    if not coords:
        return f"FAIL 不支持的布局：{layout}"
    for (wid, name), (x, y, w, h) in zip(chosen, coords):
        script = (f"xdotool windowmove {wid} {x} {y}\n"
                  f"xdotool windowsize {wid} {w} {h}\n")
        try:
            _her_desktop_ssh(script, timeout=15)
        except Exception:
            pass
    names = "、".join(n or wid for wid, n in chosen)
    return f"已在远端桌面按 {layout} 排列 {len(chosen)} 个窗口：{names}"


def t_her_computer_click(x: int = None, y: int = None, button: int = 1,
                         clicks: int = 1, cell: str = "", window: str = "",
                         maximize: bool = False) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    if window and maximize:
        _her_maximize_window(window)
    cell = str(cell or "").strip()
    if cell:
        if not LAST_HER_SCREENSHOT_SIZE.get("width"):
            t_her_computer_screenshot()
        xy = _cell_to_xy(cell, LAST_HER_SCREENSHOT_SIZE.get("width", 0),
                         LAST_HER_SCREENSHOT_SIZE.get("height", 0))
        if xy is None:
            return "FAIL 无效的格子坐标，格式如 B3"
        x, y = xy
    try:
        xi = int(x)
        yi = int(y)
    except (TypeError, ValueError):
        return "FAIL 需要整数 x/y 坐标或格子编号"
    ax, ay = xi, yi
    if not (0 <= ax <= 4096 and 0 <= ay <= 4096):
        return "FAIL 坐标超出范围"
    try:
        button = int(button)
        clicks = max(1, min(int(clicks), 3))
    except (TypeError, ValueError):
        button, clicks = 1, 1
    if button not in (1, 2, 3, 4, 5):
        button = 1
    script = (f"xdotool mousemove --sync {ax} {ay} "
              f"click --repeat {clicks} --delay 80 {button}\n")
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "FAIL 远端点击超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端点击失败：{err}"
    her_desktop_activity("点击", f"({xi}, {yi}) button={button} x{clicks}")
    return f"已在远端桌面点击 ({xi}, {yi})"


def t_her_computer_type(text: str) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    text = str(text or "")
    if not text:
        return "FAIL 输入内容为空"
    if len(text) > 2000:
        return "FAIL 输入内容过长（上限 2000 字符）"
    b64 = base64.b64encode(text.encode("utf-8")).decode()
    script = ("TEXT=$(printf '%s' '" + b64 + "' | base64 -d); "
              "printf '%s' \"$TEXT\" | xdotool type --delay 20 "
              "--clearmodifiers --file -\n")
    try:
        out = _her_desktop_ssh(script, timeout=30)
    except subprocess.TimeoutExpired:
        return "FAIL 远端输入超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端输入失败：{err}"
    her_desktop_activity("输入", f"{len(text)} 个字符")
    return f"已在远端桌面输入 {len(text)} 个字符"


def t_her_computer_key(key: str) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    key = str(key or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_+\-]{1,40}", key):
        return "FAIL 按键格式不合法（如 Return、ctrl+l、alt+F4）"
    script = f"xdotool key --clearmodifiers -- {shlex.quote(key)}\n"
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "FAIL 远端按键超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端按键失败：{err}"
    her_desktop_activity("按键", key)
    return f"已在远端桌面按键 {key}"


def t_her_computer_windows() -> str:
    if not _her_permission_allowed("observe"):
        return "FAIL 权限不足：缺少 observe 范围"
    script = ("xdotool search --onlyvisible --name '.*' getwindowname %@ "
              "2>/dev/null | sed '/^$/d' | sort -u\n")
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "读取远端窗口超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"读取远端窗口失败：{err}"
    text = (out.stdout or b"").decode("utf-8", "replace")
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and ln.strip() != "Openbox"]
    her_desktop_activity("查看窗口", f"{len(lines)} 个")
    return "\n".join(lines[:20]) if lines else "远端桌面当前没有可见窗口"


def t_her_computer_ui(window: str = "") -> str:
    if not _her_permission_allowed("observe"):
        return "FAIL 权限不足：缺少 observe 范围"
    """读取远端可见窗口的 id/名称/几何信息，辅助坐标定位。"""
    script = ("xdotool search --onlyvisible --name '.*' 2>/dev/null | while read -r w; do\n"
              "  n=$(xdotool getwindowname \"$w\" 2>/dev/null)\n"
              "  [ -z \"$n\" ] && continue\n"
              "  [ \"$n\" = \"Openbox\" ] && continue\n"
              "  g=$(xdotool getwindowgeometry \"$w\" 2>/dev/null | tr '\\n' ' ')\n"
              "  echo \"$w | $n | $g\"\n"
              "done\n")
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "读取远端界面信息超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"读取远端界面信息失败：{err}"
    text = (out.stdout or b"").decode("utf-8", "replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines
             if "password" not in ln.lower() and "密码" not in ln]
    key = str(window or "").strip().lower()
    if key:
        lines = [ln for ln in lines if key in ln.lower()]
    her_desktop_activity("界面信息", f"{len(lines)} 个窗口")
    return "\n".join(lines[:30]) if lines else "远端桌面当前没有可见窗口"


def t_her_computer_scroll(direction: str = "down", amount: int = 3,
                          x=None, y=None) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    """在远端桌面滚动鼠标滚轮。direction: up/down/left/right。"""
    d = str(direction or "down").strip().lower()
    btn = {"up": 4, "down": 5, "left": 6, "right": 7}.get(d)
    if btn is None:
        return "FAIL 滚动方向只支持 up/down/left/right"
    try:
        amount = max(1, min(int(amount or 1), 20))
    except (TypeError, ValueError):
        amount = 3
    parts = []
    try:
        if x is not None and y is not None:
            xi = int(x); yi = int(y)
            if 0 <= xi <= 4096 and 0 <= yi <= 4096:
                parts.append(f"xdotool mousemove --sync {xi} {yi}\n")
    except (TypeError, ValueError):
        pass
    parts.append(f"xdotool click --repeat {amount} --delay 60 {btn}\n")
    script = "".join(parts)
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "FAIL 远端滚动超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端滚动失败：{err}"
    her_desktop_activity("滚动", f"{d} x{amount}")
    return f"已在远端桌面滚动 {d} {amount} 格"


def t_her_computer_drag(x1=None, y1=None, x2=None, y2=None,
                        button: int = 1) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    """在远端桌面从 (x1,y1) 拖到 (x2,y2)。"""
    try:
        x1i, y1i, x2i, y2i = int(x1), int(y1), int(x2), int(y2)
    except (TypeError, ValueError):
        return "FAIL 需要整数坐标 x1,y1,x2,y2"
    ax1, ay1, ax2, ay2 = x1i, y1i, x2i, y2i
    if not all(0 <= v <= 4096 for v in (ax1, ay1, ax2, ay2)):
        return "FAIL 坐标超出范围"
    try:
        button = int(button)
    except (TypeError, ValueError):
        button = 1
    if button not in (1, 2, 3):
        button = 1
    script = (f"xdotool mousemove --sync {ax1} {ay1} mousedown {button}\n"
              f"xdotool mousemove --sync {ax2} {ay2} mouseup {button}\n")
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "FAIL 远端拖拽超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端拖拽失败：{err}"
    her_desktop_activity("拖拽", f"({x1i},{y1i})->({x2i},{y2i})")
    return f"已在远端桌面拖拽 ({x1i},{y1i})->({x2i},{y2i})"


def _her_computer_annotate(image_path: str, x=None, y=None, label: str = "") -> str:
    """在截图上叠加坐标网格、十字线和可选动作标记，返回标注图路径；失败返回空。"""
    if not image_path or not os.path.isfile(image_path):
        return ""
    try:
        from PIL import Image, ImageDraw, ImageFont
        with Image.open(image_path) as im:
            im = im.convert("RGB")
            draw = ImageDraw.Draw(im)
            w, h = im.size
            step = 200
            for xx in range(0, w + 1, step):
                draw.line([(xx, 0), (xx, h)], fill=(255, 0, 0, 80), width=1)
                draw.text((xx + 2, 2), str(xx), fill=(255, 80, 80))
            for yy in range(0, h + 1, step):
                draw.line([(0, yy), (w, yy)], fill=(0, 120, 255, 80), width=1)
                draw.text((2, yy + 2), str(yy), fill=(80, 120, 255))
            # 中心十字线
            cx, cy = w // 2, h // 2
            draw.line([(cx, 0), (cx, h)], fill=(0, 200, 0), width=1)
            draw.line([(0, cy), (w, cy)], fill=(0, 200, 0), width=1)
            # 可选动作标记
            if x is not None and y is not None:
                try:
                    xi = max(0, min(int(x), w - 1))
                    yi = max(0, min(int(y), h - 1))
                except (TypeError, ValueError):
                    xi = yi = None
                if xi is not None:
                    r = 12
                    draw.ellipse([(xi - r, yi - r), (xi + r, yi + r)],
                                 outline=(255, 215, 0), width=3)
                    draw.line([(xi - 20, yi), (xi + 20, yi)],
                              fill=(255, 215, 0), width=2)
                    draw.line([(xi, yi - 20), (xi, yi + 20)],
                              fill=(255, 215, 0), width=2)
                    if label:
                        draw.text((xi + 16, yi - 16), str(label)[:40],
                                  fill=(255, 215, 0))
            out = image_path.replace(".png", "_annotated.png")
            im.save(out, "PNG")
        return out if os.path.isfile(out) else ""
    except Exception:  # noqa: BLE001
        return ""


_HER_SCREEN_THUMB_SIZE = (64, 36)
_HER_SCREEN_PIXEL_DELTA = 12
_HER_SCREEN_DIFF_THRESHOLD = 0.5
_HER_SCREEN_POLL_INTERVAL = 0.5
_HER_SCREEN_POLL_MAX_ATTEMPTS = 3
_HER_SCREEN_MAX_CAPTURES = 40
_HER_SCREEN_UNCHANGED_STREAK_LIMIT = 3
_HER_SCREEN_ADAPTIVE_POLL_FACTOR = 1.5


def _her_screen_adaptive_poll_interval(streak: int) -> float:
    """根据连续无变化步数自适应调整轮询间隔（上限 2 秒）。"""
    base = max(0.0, float(_HER_SCREEN_POLL_INTERVAL))
    factor = 1.0 + max(0, int(streak or 0)) * 0.25
    factor = min(factor, float(_HER_SCREEN_ADAPTIVE_POLL_FACTOR))
    return min(2.0, base * factor)


def _her_screen_force_recapture(streak: int) -> bool:
    """连续无变化达到阈值时强制重新截图，避免长期复用旧帧。"""
    return max(0, int(streak or 0)) >= int(_HER_SCREEN_UNCHANGED_STREAK_LIMIT)


def _her_screen_thumb(path: str):
    """Pillow 灰度缩略图指纹；Pillow 不可用或图片无效时返回 None。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    try:
        with Image.open(path) as im:
            return im.convert("L").resize(_HER_SCREEN_THUMB_SIZE).tobytes()
    except Exception:  # noqa: BLE001
        return None


def _her_screen_fingerprint(path: str) -> tuple[str, object]:
    """返回 (方式, 指纹)；无 Pillow 时回退文件哈希；无法读取返回 ("", None)。"""
    if not path or not os.path.isfile(path):
        return "", None
    thumb = _her_screen_thumb(path)
    if thumb is not None:
        return "thumb", thumb
    try:
        with open(path, "rb") as fh:
            return "hash", hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return "", None


def _her_screen_changed(before, after, threshold=None) -> bool | None:
    """比较两个屏幕指纹是否变化；任一无效返回 None（视为未知）。"""
    if not before or not after:
        return None
    kind_a, fp_a = before
    kind_b, fp_b = after
    if not kind_a or not kind_b or fp_a is None or fp_b is None:
        return None
    if kind_a != kind_b or len(fp_a) != len(fp_b):
        return True
    if kind_a != "thumb":
        return fp_a != fp_b
    limit = _HER_SCREEN_DIFF_THRESHOLD if threshold is None else threshold
    delta = _HER_SCREEN_PIXEL_DELTA
    hit = sum(1 for a, b in zip(fp_a, fp_b) if abs(a - b) > delta)
    return (hit * 100.0 / max(1, len(fp_a))) >= limit


def _her_screen_change_ratio(before, after) -> float | None:
    """变化像素占比 0~1（缩略图指纹）；任一无效返回 None。"""
    if not before or not after:
        return None
    kind_a, fp_a = before
    kind_b, fp_b = after
    if kind_a != "thumb" or kind_b != "thumb" or not fp_a or not fp_b:
        return None
    if len(fp_a) != len(fp_b):
        return None
    delta = _HER_SCREEN_PIXEL_DELTA
    hit = sum(1 for a, b in zip(fp_a, fp_b) if abs(a - b) > delta)
    return hit * 1.0 / max(1, len(fp_a))


def t_her_computer_rollback(action=None, details=None) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    """失败恢复：按动作类型做针对性回滚，最后统一按 Escape。"""
    details = details or {}
    lines = []
    label = "Escape"
    if action == "scroll":
        d = str((details or {}).get("direction", "down")).strip().lower()
        opp = {"up": "down", "down": "up",
               "left": "right", "right": "left"}.get(d, "up")
        amt = int((details or {}).get("amount", 3) or 3)
        btn = {"up": 4, "down": 5, "left": 6, "right": 7}.get(opp, 4)
        lines.append(f"xdotool click --repeat {amt} {btn}")
        label = f"scroll-{opp}"
    elif action == "type":
        lines.append("xdotool key --clearmodifiers ctrl+BackSpace")
        label = "BackSpace"
    lines.append("xdotool key --clearmodifiers Escape")
    lines.append("sleep 0.2")
    script = "\n".join(lines) + "\n"
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "远端回滚超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"远端回滚失败：{err}"
    her_desktop_activity("回滚", label)
    return f"已执行远端回滚（{label}）"


def _her_desktop_vision_call(prompt: str, image_path: str) -> str:
    """用视觉模型看远端桌面截图；失败返回空字符串。

    本帧相对上帧的变化占比从 `_HER_TASK_LOCAL.change_ratio` 读取，用于自适应
    压缩上送图片体积（降本）；由 HER_CUA_DELTA_BUDGET=0 可关闭，回退固定 190KB。
    """
    base = (os.environ.get("AIHUBMIX_BASE_URL") or "").strip()
    key = (os.environ.get("AIHUBMIX_API_KEY") or "").strip()
    if not base or not key or not os.path.isfile(image_path):
        return ""
    model = (os.environ.get("HER_DESKTOP_VLM_MODEL")
             or "qwen3-vl-plus").strip() or "qwen3-vl-plus"
    try:
        delta_on = os.environ.get("HER_CUA_DELTA_BUDGET", "1") != "0"
        budget = 190 * 1024
        if delta_on:
            try:
                from cua_delta import vision_jpeg_budget
                budget = vision_jpeg_budget(
                    getattr(_HER_TASK_LOCAL, "change_ratio", None), full=budget)
            except Exception:  # noqa: BLE001
                budget = 190 * 1024
        with open(image_path, "rb") as fh:
            raw = fh.read()
        jpg = _jpeg_under(raw, budget)
        b64 = base64.b64encode(jpg).decode()
        return _cloud_vision_call(base, key, model, prompt, b64,
                                  "image/jpeg", timeout=90)
    except Exception:  # noqa: BLE001
        return ""


def _parse_her_task_json(text: str):
    """从模型输出中取第一个 JSON 对象。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(raw[start:end + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _her_desktop_text_call(prompt: str, timeout: float = 60) -> str:
    """用文本模型规划命令任务；失败返回空字符串。"""
    base = (os.environ.get("AIHUBMIX_BASE_URL") or "").strip()
    key = (os.environ.get("AIHUBMIX_API_KEY") or "").strip()
    if not base or not key:
        return ""
    model = (os.environ.get("HER_DESKTOP_PLANNER_MODEL")
             or os.environ.get("AIHUBMIX_MODEL")
             or os.environ.get("OPENAI_MODEL")
             or "deepseek-v4.1-flash").strip()
    body = {"model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1200, "temperature": 0}
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except Exception:  # noqa: BLE001
        return ""
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text = msg.get("content") or ""
    if isinstance(text, list):
        text = "\n".join(str(p.get("text", "")) for p in text
                         if isinstance(p, dict))
    return str(text).strip()


_HER_TASK_ALLOWED_COMMANDS = {
    "echo", "printf", "true", "false", "test", "[",
    "cat", "ls", "pwd", "stat", "file", "du", "df", "wc", "head", "tail",
    "sort", "uniq", "tr", "cut", "paste", "rev", "basename", "dirname",
    "readlink", "realpath", "seq", "tee",
    "grep", "egrep", "fgrep", "sed", "awk", "gawk",
    "touch", "mkdir", "cp", "install", "ln", "rm", "chmod", "mktemp",
    "ps", "pgrep", "pidof", "date", "whoami", "id", "uname", "hostname",
    "printenv",
    "wmctrl", "xdotool", "xprop", "xwininfo", "xterm", "tilix", "nohup", "setsid",
    "sleep", "scrot",
    "find",
    "lynx", "notify-send", "sensible-browser",
}


def _her_task_simple_commands(command: str) -> list[list[str]]:
    """把 shell 命令拆成简单命令的 token 列表，便于逐条检查。"""
    text = str(command or "")
    pieces: list[str] = [text]
    # 展开命令替换、反引号和进程替换，避免隐藏命令绕过检查。
    for pattern in (r"`([^`]*)`", r"\$\(([^)]*)\)", r"[<>]\(([^)]*)\)"):
        for match in re.finditer(pattern, text):
            pieces.append(match.group(1))
    split_pieces: list[str] = []
    for piece in pieces:
        # 保护重定向操作符，避免被当成命令分隔符拆开。
        masked = (piece.replace("&>", "\x00A\x00")
                  .replace(">&", "\x00G\x00")
                  .replace(">|", "\x00P\x00"))
        split_pieces.extend(re.split(r"[;&|]+", masked))
    groups: list[list[str]] = []
    for piece in split_pieces:
        piece = (piece.replace("\x00A\x00", "&>")
                 .replace("\x00G\x00", ">&")
                 .replace("\x00P\x00", ">|").strip())
        if not piece:
            continue
        try:
            tokens = shlex.split(piece, posix=True)
        except ValueError:
            tokens = piece.split()
        if tokens:
            groups.append(tokens)
    return groups


_HER_TASK_LAUNCHER_COMMANDS = {"xterm", "tilix", "scrot"}


def _her_task_split_inner(inner: list[str]) -> list[str]:
    text = " ".join(str(t) for t in inner).strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return text.split()


def _her_task_launcher_inners(tokens: list[str]) -> tuple[list[list[str]], bool, str]:
    """提取 xterm/tilix/scrot 的执行参数；返回 (内部命令列表, 是否命中, 错误)。"""
    first = os.path.basename(tokens[0]).lower()
    inners: list[list[str]] = []
    found = False
    i = 1
    while i < len(tokens):
        tok = str(tokens[i])
        low = tok.lower()
        if first == "xterm":
            if low == "-e":
                inners.append(_her_task_split_inner(tokens[i + 1:]))
                found = True
                break
            if low.startswith("-e") and len(tok) > 2:
                inners.append(_her_task_split_inner([tok[2:]] + tokens[i + 1:]))
                found = True
                break
        elif first == "tilix":
            if low in ("-e", "--command"):
                inners.append(_her_task_split_inner(tokens[i + 1:]))
                found = True
                break
            if low.startswith("--command="):
                inners.append(_her_task_split_inner(
                    [tok.split("=", 1)[1]] + tokens[i + 1:]))
                found = True
                break
            if low.startswith("-e") and len(tok) > 2:
                inners.append(_her_task_split_inner([tok[2:]] + tokens[i + 1:]))
                found = True
                break
        elif first == "scrot":
            if tok in ("-e", "-S"):
                found = True
                inners.append(_her_task_split_inner(tokens[i + 1:i + 2]))
                i += 2
                continue
            if len(tok) > 2 and tok[0] == "-" and tok[1] in "eS":
                found = True
                inners.append(_her_task_split_inner([tok[2:]]))
                i += 1
                continue
        i += 1
    if found and any(not inner for inner in inners):
        return [], True, "命令不在允许列表"
    return inners, found, ""


def _her_task_leaf_commands(command: str) -> tuple[list[list[str]], str]:
    """展开 timeout/nohup/setsid 和 xterm/tilix/scrot 执行包装，返回实际命令。"""
    leaves: list[list[str]] = []
    queue = list(_her_task_simple_commands(command))
    while queue:
        tokens = queue.pop(0)
        if not tokens:
            continue
        first = os.path.basename(tokens[0]).lower()
        if first == "timeout":
            if len(tokens) < 3 or not re.fullmatch(r"\d+[smhd]?", tokens[1]):
                return [], "命令不在允许列表"
            queue.insert(0, tokens[2:])
            continue
        if first in ("nohup", "setsid"):
            rest = tokens[1:]
            while rest and rest[0].startswith("-"):
                if rest[0] == "--":
                    rest = rest[1:]
                    break
                rest = rest[1:]
            queue.insert(0, rest if rest else tokens)
            continue
        if first in _HER_TASK_LAUNCHER_COMMANDS:
            inners, found, err = _her_task_launcher_inners(tokens)
            if err:
                return [], err
            leaves.append(tokens)
            if found:
                queue.extend(inners)
            continue
        leaves.append(tokens)
    return leaves, ""


def _her_task_command_ok(command: str) -> str:
    cmd = str(command or "").strip()
    if not cmd:
        return "空命令"
    if len(cmd) > 1000:
        return "命令过长"
    if "\n" in cmd or "\r" in cmd:
        return "命令包含换行"
    normalized = " ".join(cmd.lower().split())
    normalized = (normalized.replace("'", "").replace('"', "")
                .replace("`", "").replace("\\", ""))
    # 只允许 $() 命令替换；变量展开可隐藏命令或参数。
    if re.search(r"\$\w|\$\{", normalized):
        return "命令包含危险操作"
    leaves, err = _her_task_leaf_commands(cmd)
    if err:
        return err
    for leaf in leaves:
        if not leaf:
            continue
        first = os.path.basename(leaf[0]).lower()
        # allowlist：未明确允许的命令一律转视觉循环。
        if first not in _HER_TASK_ALLOWED_COMMANDS:
            return "命令不在允许列表"
        low_tokens = [str(t).lower() for t in leaf]
        # 对允许命令中仍有风险的写法做二次限制。
        if first == "rm":
            flags = "".join(t.lstrip("-") for t in low_tokens
                            if t.startswith("-") and len(t) > 1)
            if "r" in flags and "f" in flags:
                return "命令包含危险操作"
            if "--recursive" in low_tokens and "--force" in low_tokens:
                return "命令包含危险操作"
            if ("-f" in low_tokens or "--force" in low_tokens) and any(
                    t in ("/", "/*", "/.", "/..") for t in low_tokens[1:]):
                return "命令包含危险操作"
        if first == "chmod" and "777" in low_tokens and any(
                t in ("/", "/*") for t in low_tokens[1:]):
            return "命令包含危险操作"
        if first == "find" and any(t in ("-delete", "-exec", "-execdir", "-ok", "-okdir")
                                   for t in low_tokens):
            return "命令包含危险操作"
        if first == "sort" and any(
                t == "--compress-program"
                or t.startswith("--compress-program=")
                for t in low_tokens):
            return "命令包含危险操作"
        if any(target.startswith("/etc")
               for target, _append in _her_task_redirect_targets(low_tokens)):
            return "命令包含危险操作"
    return ""


_HER_TASK_SENSITIVE_COMMANDS = {"rm", "chmod", "cp", "install", "ln", "tee",
                                "sed", "awk", "gawk"}
_HER_TASK_SENSITIVE_PATH_PREFIXES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot",
    "/dev", "/proc", "/sys", "/root", "/var/lib", "/var/spool",
    "/var/log",
)


def _her_task_remote_path(path: str) -> str:
    value = str(path or "").strip()
    if value == "~":
        value = "/root"
    elif value.startswith("~/"):
        value = "/root/" + value[2:]
    if not value.startswith("/"):
        value = "/root/" + value
    return os.path.normpath(value)


def _her_task_path_sensitive(path: str) -> bool:
    norm = _her_task_remote_path(path)
    return any(norm == prefix or norm.startswith(prefix + "/")
               for prefix in _HER_TASK_SENSITIVE_PATH_PREFIXES)


def _her_task_path_exists(path: str) -> bool | None:
    value = str(path or "").strip()
    if not value:
        return False
    if value == "~":
        value = "/root"
    elif value.startswith("~/"):
        value = "/root/" + value[2:]
    try:
        out = _her_desktop_ssh(f"test -e {shlex.quote(value)}\n", timeout=5)
    except Exception:  # noqa: BLE001
        return None
    if out.returncode == 0:
        return True
    if out.returncode == 1:
        return False
    return None


def _her_task_redirect_targets(tokens: list[str]) -> list[tuple[str, bool]]:
    """返回 (重定向目标, 是否追加) 列表。"""
    out: list[tuple[str, bool]] = []
    i = 1
    while i < len(tokens):
        low = str(tokens[i]).lower()
        match = re.fullmatch(r"(?:\d*|&)?(>>?\|?)(.*)", low)
        if match:
            op, target = match.group(1), match.group(2)
            if not target and i + 1 < len(tokens):
                target = str(tokens[i + 1]).lower()
                i += 1
            out.append((target, op.startswith(">>")))
        i += 1
    return out


def _her_task_command_risk(command: str, exists=None) -> str:
    """返回敏感动作原因；空串表示不需要确认。"""
    leaves, _ = _her_task_leaf_commands(command)
    for leaf in leaves:
        if not leaf:
            continue
        first = os.path.basename(leaf[0]).lower()
        if first in _HER_TASK_SENSITIVE_COMMANDS:
            return f"敏感命令 {first}"
        low_tokens = [str(t).lower() for t in leaf]
        for target, append in _her_task_redirect_targets(low_tokens):
            if (append or not target or target.startswith("/dev/null")
                    or target.startswith("&")):
                continue
            if _her_task_path_sensitive(target):
                return f"输出重定向到敏感路径 {_her_task_remote_path(target)}"
            try:
                hit = True if exists is None else exists(target)
            except Exception:  # noqa: BLE001
                hit = None
            if hit is not False:
                return "输出重定向覆盖"
    return ""


def _her_task_hard_blocked(command: str) -> str:
    """返回破坏性操作拦截原因；空串表示未拦截。始终生效，不受自动模式影响。"""
    low = " ".join(str(command or "").strip().lower().split())
    banned = ("rm -rf", "rm -fr", "mkfs", "dd if=", "shutdown", "reboot",
              "halt", "poweroff", ":(){")
    if any(b in low for b in banned):
        return "破坏性命令已拦截"
    return ""


_HER_TASK_PLAN_CACHE_LIMIT = 50
_HER_TASK_COMPARE_OPS = {"=", "==", "!=", "-eq", "-ne", "-lt", "-le", "-gt", "-ge"}
_HER_TASK_LITERAL_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _her_task_norm_cmd(command: str) -> str:
    return " ".join(str(command or "").split())


def _her_task_check_tautology(check: str) -> bool:
    """判断校验命令是否恒真或没有实际判别力。"""
    leaves, err = _her_task_leaf_commands(check)
    if err or not leaves:
        return False
    names = [os.path.basename(str(leaf[0])).lower()
             for leaf in leaves if leaf]
    if any(name in ("true", ":") for name in names):
        return True
    if len(leaves) != 1 or not names:
        return False
    first = names[0]
    if first in ("echo", "printf"):
        return True
    if first not in ("test", "["):
        return False
    args = [str(t) for t in leaves[0][1:]]
    if first == "[" and args and args[-1] == "]":
        args = args[:-1]
    if len(args) == 3 and args[1] in _HER_TASK_COMPARE_OPS:
        left = args[0].strip("'\"")
        right = args[2].strip("'\"")
        return (bool(_HER_TASK_LITERAL_RE.fullmatch(left))
                and bool(_HER_TASK_LITERAL_RE.fullmatch(right)))
    if len(args) == 1:
        return bool(_HER_TASK_LITERAL_RE.fullmatch(args[0]))
    if len(args) == 2 and args[0] == "-n":
        return bool(_HER_TASK_LITERAL_RE.fullmatch(args[1]))
    if len(args) == 2 and args[0] == "-z":
        return not args[1]
    return False


def _her_task_normalize_plan(plan: dict, max_steps: int) -> tuple[dict, str]:
    """规范化并校验命令计划；返回 (规范化计划, 错误)。"""
    plan = plan if isinstance(plan, dict) else {}
    cmds = plan.get("commands") or []
    if not isinstance(cmds, list):
        cmds = [cmds]
    cmds = [str(c).strip() for c in cmds if str(c).strip()]
    checks = plan.get("checks") or []
    if not isinstance(checks, list):
        checks = [checks]
    checks = [str(c).strip() for c in checks if str(c).strip()]
    norm = {"reason": str(plan.get("reason") or ""),
            "commands": cmds, "checks": checks,
            "summary": str(plan.get("summary") or "").strip()}
    if not cmds:
        return norm, "没有给出命令"
    if len(cmds) > max_steps:
        return norm, f"命令超过 {max_steps} 条"
    seen_cmds = set()
    for idx, cmd in enumerate(cmds, 1):
        key = _her_task_norm_cmd(cmd)
        if key in seen_cmds:
            return norm, f"命令{idx}重复：{cmd[:80]}"
        seen_cmds.add(key)
    for cmd in cmds:
        bad = _her_task_command_ok(cmd)
        if bad:
            return norm, f"{bad}：{cmd[:80]}"
    if len(checks) > 3:
        return norm, "校验命令超过 3 条"
    if not checks:
        return norm, "缺少校验命令"
    seen_checks = set()
    for j, check in enumerate(checks, 1):
        key = _her_task_norm_cmd(check)
        if key in seen_checks:
            return norm, f"校验{j}重复：{check[:80]}"
        seen_checks.add(key)
        if key in seen_cmds:
            return norm, f"校验{j}：与命令相同"
        if _her_task_check_tautology(check):
            return norm, f"校验{j}：恒真校验"
        bad = _her_task_command_ok(check)
        if bad:
            return norm, f"校验{j}：{bad}"
    if not norm["summary"]:
        return norm, "summary 不能为空"
    return norm, ""


def _her_task_plan_cache_key(goal: str) -> str:
    return str(goal or "").strip()


def _her_task_plan_cache_get(goal: str) -> dict:
    data = _her_memory_load()
    cache = data.get("plan_cache")
    if not isinstance(cache, dict):
        return {}
    item = cache.get(_her_task_plan_cache_key(goal))
    if not isinstance(item, dict):
        return {}
    commands = item.get("commands")
    checks = item.get("checks")
    if not isinstance(commands, list) or not isinstance(checks, list):
        return {}
    return {
        "mode": "command",
        "reason": str(item.get("reason") or ""),
        "commands": [str(c) for c in commands],
        "checks": [str(c) for c in checks],
        "summary": str(item.get("summary") or ""),
    }


def _her_task_plan_cache_save(goal: str, plan: dict) -> None:
    key = _her_task_plan_cache_key(goal)
    if not key or not isinstance(plan, dict):
        return
    data = _her_memory_load()
    cache = data.get("plan_cache")
    if not isinstance(cache, dict):
        cache = {}
    cache.pop(key, None)
    cache[key] = {
        "reason": str(plan.get("reason") or "")[:200],
        "commands": [str(c) for c in (plan.get("commands") or [])],
        "checks": [str(c) for c in (plan.get("checks") or [])],
        "summary": str(plan.get("summary") or "")[:200],
    }
    while len(cache) > _HER_TASK_PLAN_CACHE_LIMIT:
        cache.pop(next(iter(cache)))
    data["plan_cache"] = cache
    _her_memory_save(data)


def _her_task_plan_cache_drop(goal: str) -> None:
    key = _her_task_plan_cache_key(goal)
    data = _her_memory_load()
    cache = data.get("plan_cache")
    if isinstance(cache, dict) and key in cache:
        cache.pop(key, None)
        _her_memory_save(data)


def _her_task_action_failed(result) -> bool:
    text = str(result or "")
    return (text.startswith("FAIL") or "失败" in text or "超时" in text)


def _her_task_judge_action(action: str, result, changed=None) -> tuple[str, str]:
    """每步动作后的确定性结果判定；返回 (outcome, note)。"""
    text = str(result or "").strip()
    if _her_task_action_failed(text):
        return "failed", ""
    if action in ("windows", "ui"):
        return "ui", " ".join(text.split())[:200]
    if changed is False:
        return "stale", "屏幕无变化"
    if changed is True:
        return "changed", ""
    return "unknown", ""


def _her_task_preview_label(preview: str) -> str:
    return "操作引导（未执行）" if preview == "guide" else "预演结果（未执行）"


def _her_task_preview_plan(plan: dict, risks, preview: str) -> str:
    """生成命令计划的预演或操作引导文本，不执行任何命令。"""
    label = _her_task_preview_label(preview)
    lines = [label + "：命令模式"]
    command_title = "按顺序执行以下命令：" if preview == "guide" else "计划命令："
    check_title = "完成后运行以下校验：" if preview == "guide" else "校验命令："
    lines.append(command_title)
    lines.extend(f"  {i}. {cmd}"
                 for i, cmd in enumerate(plan.get("commands") or [], 1))
    lines.append(check_title)
    lines.extend(f"  {i}. {check}"
                 for i, check in enumerate(plan.get("checks") or [], 1))
    if risks:
        lines.append("风险：" + "；".join(risks) + "（正式执行前会请求用户确认）")
    else:
        lines.append("风险：无（无需确认）")
    summary = str(plan.get("summary") or "").strip()
    if summary:
        lines.append(f"完成结果：{summary}")
    lines.append("未执行任何命令。")
    return "\n".join(lines)


def _her_task_describe_action(action: dict, act: str) -> str:
    if act in ("done", "finish", "complete", "完成"):
        return "done：" + str(action.get("summary") or "").strip()[:200]
    params = {k: v for k, v in action.items()
              if k not in ("observation", "plan", "action")
              and v not in ("", None)}
    tail = json.dumps(params, ensure_ascii=False) if params else ""
    desc = (act or "空") + ((" " + tail) if tail else "")
    return desc[:200]


def _her_task_quick_decision(goal: str, available_checks: list[str],
                             frame_changed, last_action: str = "") -> dict | None:
    """轻量快速决策：校验已通过时直接 done，避免不必要的模型往返。"""
    if available_checks and frame_changed is False:
        try:
            checks_ok, _ = _her_task_run_checks(available_checks)
        except Exception:  # noqa: BLE001
            return None
        if checks_ok:
            return {"observation": "快速决策：校验命令通过",
                    "plan": "任务已完成",
                    "action": "done",
                    "summary": "校验命令通过"}
    return None


def _her_task_run_checks(checks, timing=None, step: int = 0) -> tuple[bool, list[str]]:
    """执行完成判定校验命令；返回 (是否全部通过, 记录)。"""
    lines: list[str] = []
    for j, check in enumerate(checks or [], 1):
        started = _her_task_clock()
        action = _her_task_command_name(check)
        try:
            out = _her_desktop_ssh(check + "\n", timeout=15)
        except subprocess.TimeoutExpired:
            lines.append(f"  校验{j}：{check[:100]} -> 超时")
            if timing:
                timing.log("check", started, step=step, action=action,
                           outcome="timeout")
            if _her_accept_rate_enabled():
                _HER_ACCEPT_RATE["pending"] = 0
            return False, lines
        except Exception as exc:  # noqa: BLE001
            lines.append(
                f"  校验{j}：{check[:100]} -> "
                f"{type(exc).__name__}: {str(exc)[:120]}")
            if timing:
                timing.log("check", started, step=step, action=action,
                           outcome="error",
                           error=f"{type(exc).__name__}: {str(exc)[:120]}")
            if _her_accept_rate_enabled():
                _HER_ACCEPT_RATE["pending"] = 0
            return False, lines
        text_out = ((out.stdout or b"") + (out.stderr or b""))
        text_out = text_out.decode("utf-8", "replace").strip()
        lines.append(f"  校验{j}：{check[:100]} -> rc={out.returncode}"
                     + (f" {text_out[-160:]}" if text_out else ""))
        if timing:
            timing.log("check", started, step=step, action=action,
                       outcome=f"rc={out.returncode}")
        if out.returncode != 0:
            if _her_accept_rate_enabled():
                _HER_ACCEPT_RATE["pending"] = 0
            return False, lines
    if _her_accept_rate_enabled():
        _her_accept_rate_record(passed=True)
    return True, lines


def _her_task_execute_plan(goal: str, plan: dict,
                           timing=None, state: dict | None = None
                           ) -> tuple[str, list[str]]:
    """执行已校验并通过确认门的命令计划；失败返回空结果和记录。"""
    if state is not None:
        state.setdefault("checks_ran", False)
        state.setdefault("checks_passed", False)
    history = ["命令模式：" + str(plan.get("reason") or "")[:120]]
    cmds = list(plan.get("commands") or [])
    checks = list(plan.get("checks") or [])
    cmds_ok = True
    for i, cmd in enumerate(cmds, 1):
        started = _her_task_clock()
        action = _her_task_command_name(cmd)
        try:
            out = _her_desktop_ssh(cmd + "\n", timeout=30)
        except subprocess.TimeoutExpired:
            history.append(f"  命令{i}：{cmd[:120]} -> 超时")
            if timing:
                timing.log("command", started, step=i, action=action,
                           outcome="timeout")
            cmds_ok = False
            break
        except Exception as exc:  # noqa: BLE001
            history.append(
                f"  命令{i}：{cmd[:120]} -> "
                f"{type(exc).__name__}: {str(exc)[:120]}")
            if timing:
                timing.log("command", started, step=i, action=action,
                           outcome="error",
                           error=f"{type(exc).__name__}: {str(exc)[:120]}")
            cmds_ok = False
            break
        text_out = ((out.stdout or b"") + (out.stderr or b""))
        text_out = text_out.decode("utf-8", "replace").strip()
        history.append(f"  命令{i}：{cmd[:120]} -> rc={out.returncode}"
                       + (f" {text_out[-160:]}" if text_out else ""))
        if timing:
            timing.log("command", started, step=i, action=action,
                       outcome=f"rc={out.returncode}")
        her_desktop_activity("命令任务", cmd[:120])
        if out.returncode != 0:
            cmds_ok = False
            break
    if not cmds_ok:
        history.append("  命令执行失败；转入视觉循环")
        return "", history
    if state is not None:
        state["checks_ran"] = True
    for j, check in enumerate(checks, 1):
        started = _her_task_clock()
        action = _her_task_command_name(check)
        try:
            out = _her_desktop_ssh(check + "\n", timeout=15)
        except subprocess.TimeoutExpired:
            history.append(f"  校验{j}：{check[:100]} -> 超时")
            history.append("  命令模式未确认；转入视觉循环")
            if timing:
                timing.log("check", started, step=j, action=action,
                           outcome="timeout")
            return "", history
        except Exception as exc:  # noqa: BLE001
            history.append(
                f"  校验{j}：{check[:100]} -> "
                f"{type(exc).__name__}: {str(exc)[:120]}")
            history.append("  命令模式未确认；转入视觉循环")
            if timing:
                timing.log("check", started, step=j, action=action,
                           outcome="error",
                           error=f"{type(exc).__name__}: {str(exc)[:120]}")
            return "", history
        text_out = ((out.stdout or b"") + (out.stderr or b""))
        text_out = text_out.decode("utf-8", "replace").strip()
        history.append(f"  校验{j}：{check[:100]} -> rc={out.returncode}"
                       + (f" {text_out[-160:]}" if text_out else ""))
        if timing:
            timing.log("check", started, step=j, action=action,
                       outcome=f"rc={out.returncode}")
        if out.returncode != 0:
            history.append("  命令模式未确认；转入视觉循环")
            return "", history
    if state is not None:
        state["checks_passed"] = True
    summary = str(plan.get("summary") or plan.get("reason") or "").strip()
    _her_task_plan_cache_save(goal, plan)
    _her_memory_record_task(goal, "done", len(cmds), "命令模式", history)
    return (f"任务完成（命令模式，{len(cmds)}条命令）：{summary}", history)


def _her_task_plan_commands(goal: str, max_steps: int) -> dict:
    prompt = (
        "你是远端 Linux 桌面任务路由器。判断目标能否只靠 shell 命令"
        "稳定完成并校验。\n"
        f"目标：{goal}\n"
        "环境：SSH 登录远端 Linux（root），虚拟桌面 DISPLAY=:99，"
        "可用 bash、xdotool、wmctrl、xterm 等。\n"
        "判断规则：\n"
        "1. 结果能通过命令退出码确认时，mode=command；给出按顺序执行的 "
        "commands 和确认目标的 checks。\n"
        "2. checks 每条都是 shell 命令，只有目标确实完成时退出码才为 0；"
        "禁止使用 true 或恒真命令。\n"
        f"3. commands 最多 {max_steps} 条，checks 最多 3 条；"
        "每条命令自包含、非交互。\n"
        "4. 需要看屏幕、点坐标、识图或判断界面状态时，mode=vision，"
        "commands 和 checks 留空。\n"
        "5. 不执行破坏性操作，不安装软件，不改系统配置。\n"
        "只输出一个 JSON 对象，不要解释，不要 markdown：\n"
        '{"mode":"command|vision","reason":"一句话理由",'
        '"commands":["命令1"],"checks":["校验命令1"],'
        '"summary":"完成时的简短结果"}')
    raw = _her_desktop_text_call(prompt)
    obj = _parse_her_task_json(raw)
    return obj if isinstance(obj, dict) else {}


def _her_task_verify(goal: str, image_path: str) -> dict:
    prompt = (
        "你是电脑任务验收员。根据这张最新截图严格判断目标是否已经完成。\n"
        f"目标：{goal}\n"
        "要求：只有截图中能明确看到目标要求的精确内容/状态时，done 才能为 true；"
        "如果只是文件非空、命令已执行、或内容不完全匹配，done 必须为 false。\n"
        "只输出一个 JSON 对象，不要解释，不要 markdown："
        '{"done": true, "observation": "当前屏幕关键信息", '
        '"summary": "一句话说明结果"}')
    raw = _her_desktop_vision_call(prompt, image_path)
    obj = _parse_her_task_json(raw)
    if not isinstance(obj, dict):
        return {"done": False, "observation": (raw or "")[:200],
                "summary": ""}
    return obj


class _HerFixtureApp:
    """离线桌面任务夹具：脚本化 router/vision/verify/ssh/frames，隔离内存路径。"""

    def __init__(self, fixture=None, *, goal=None, max_steps=None,
                 router=None, vision=None, verify=None, ssh=None,
                 capture=None, frames=None, annotate=None,
                 memory_dir=None, **extra):
        if isinstance(fixture, (str, os.PathLike)):
            with open(fixture, "r", encoding="utf-8") as fh:
                fixture = json.load(fh)
        self.fixture = fixture if isinstance(fixture, dict) else {}
        self.goal = (goal if goal is not None
                     else self.fixture.get("goal")
                     or self.fixture.get("task") or "")
        self.max_steps = (max_steps if max_steps is not None
                          else self.fixture.get("max_steps", 8))
        self.router = (router if router is not None
                      else self.fixture.get("router", self.fixture.get("plan")))
        self.vision = (vision if vision is not None
                       else self.fixture.get("vision", self.fixture.get("plans")))
        self.verify = (verify if verify is not None
                       else self.fixture.get("verify", self.fixture.get("verifies")))
        self.ssh = (ssh if ssh is not None
                    else self.fixture.get("ssh", self.fixture.get("commands")))
        self.capture = capture
        self.frames = (frames if frames is not None
                      else self.fixture.get("frames", self.fixture.get("captures")))
        self.annotate = annotate if annotate is not None else self.fixture.get("annotate")
        if memory_dir is None:
            memory_dir = extra.pop("tmp_path", None) or extra.pop("workdir", None) or extra.pop("memory_dir", None)
        self.memory_dir = memory_dir
        self.extra = extra
        self.calls = {"router": 0, "vision": 0, "verify": 0,
                      "ssh": 0, "capture": 0, "annotate": 0}
        self._saved = {}
        self._tmpdir = None
        self._router_queue = self._to_queue(self.router)
        self._vision_queue = self._to_queue(self.vision)
        self._verify_queue = self._to_queue(self.verify)
        self._ssh_queue = self._to_queue(self.ssh)
        self._frame_index = 0

    @staticmethod
    def _to_queue(value):
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    def _pop(self, queue):
        if not queue:
            return None
        if len(queue) == 1:
            return queue[0]
        return queue.pop(0)

    def _to_json(self, value, prompt=""):
        if value is None:
            return ""
        if callable(value):
            try:
                return value(prompt)
            except TypeError:
                return value()
        if isinstance(value, str):
            return value
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    def _result_obj(self, value):
        if value is None:
            return subprocess.CompletedProcess([], 0, b"", b"")
        if isinstance(value, subprocess.CompletedProcess):
            return value
        if hasattr(value, "returncode"):
            rc = getattr(value, "returncode", 0)
            out = getattr(value, "stdout", b"")
            err = getattr(value, "stderr", b"")
            if isinstance(out, str):
                out = out.encode("utf-8", "replace")
            if isinstance(err, str):
                err = err.encode("utf-8", "replace")
            return subprocess.CompletedProcess([], rc, out or b"", err or b"")
        if isinstance(value, dict):
            rc = int(value.get("returncode", value.get("rc", 0)))
            out = value.get("stdout", value.get("output", ""))
            err = value.get("stderr", value.get("error", ""))
            if isinstance(out, str):
                out = out.encode("utf-8", "replace")
            if isinstance(err, str):
                err = err.encode("utf-8", "replace")
            return subprocess.CompletedProcess([], rc, out or b"", err or b"")
        if isinstance(value, (bytes, bytearray)):
            return subprocess.CompletedProcess([], 0, bytes(value), b"")
        if isinstance(value, str):
            return subprocess.CompletedProcess([], 0, value.encode("utf-8", "replace"), b"")
        if isinstance(value, (list, tuple)):
            # treat as queue handled by caller; fallback
            return subprocess.CompletedProcess([], 0, b"", b"")
        return subprocess.CompletedProcess([], 0, b"", b"")

    def _router(self, prompt, timeout=60):
        self.calls["router"] += 1
        if callable(self.router) and not isinstance(self.router, (list, tuple, dict)):
            try:
                return self.router(prompt)
            except TypeError:
                return self.router()
        item = self._pop(self._router_queue)
        if item is None:
            item = {"mode": "vision", "reason": "fixture", "commands": [], "checks": []}
        if isinstance(item, dict):
            item.setdefault("reason", "fixture")
            item.setdefault("summary", "fixture")
        return self._to_json(item, prompt)

    def _vision(self, prompt, image_path):
        self.calls["vision"] += 1
        if "验收员" in str(prompt):
            self.calls["verify"] += 1
            if callable(self.verify) and not isinstance(self.verify, (list, tuple, dict)):
                try:
                    return self._to_json(self.verify(prompt, image_path), prompt)
                except TypeError:
                    return self._to_json(self.verify(), prompt)
            item = self._pop(self._verify_queue)
            if item is None:
                item = {"done": True, "observation": "fixture verify", "summary": "完成"}
            return self._to_json(item, prompt)
        if callable(self.vision) and not isinstance(self.vision, (list, tuple, dict)):
            try:
                return self._to_json(self.vision(prompt, image_path), prompt)
            except TypeError:
                return self._to_json(self.vision(), prompt)
        item = self._pop(self._vision_queue)
        if item is None:
            item = {"observation": "fixture", "plan": "完成", "action": "done",
                    "summary": "完成"}
        return self._to_json(item, prompt)

    def _ssh(self, script, timeout=30, connect_timeout=10):
        self.calls["ssh"] += 1
        if callable(self.ssh) and not isinstance(self.ssh, (list, tuple, dict)):
            try:
                return self._result_obj(self.ssh(script, timeout=timeout,
                                                connect_timeout=connect_timeout))
            except TypeError:
                return self._result_obj(self.ssh())
        if isinstance(self.ssh, dict):
            # try exact then substring
            key = str(script).strip()
            if key in self.ssh:
                return self._result_obj(self.ssh[key])
            for k, v in self.ssh.items():
                if str(k) in key or key in str(k):
                    return self._result_obj(v)
            # default success
            return subprocess.CompletedProcess([], 0, b"", b"")
        item = self._pop(self._ssh_queue)
        if item is None:
            return subprocess.CompletedProcess([], 0, b"", b"")
        return self._result_obj(item)

    def _capture(self):
        self.calls["capture"] += 1
        if callable(self.capture):
            try:
                return self.capture()
            except TypeError:
                return self.capture()
        if isinstance(self.frames, (list, tuple)) and self.frames:
            idx = min(self._frame_index, len(self.frames) - 1)
            self._frame_index += 1
            path = self.frames[idx]
        else:
            if self._tmpdir is None:
                self._tmpdir = tempfile.mkdtemp()
            path = os.path.join(self._tmpdir, f"shot_{self.calls['capture']}.png")
        if isinstance(path, str):
            try:
                if not os.path.exists(path):
                    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.write(f"frame-{self.calls['capture']}".encode())
            except OSError:
                pass
        return path, ""

    def _annotate(self, image_path, *a, **k):
        self.calls["annotate"] += 1
        if callable(self.annotate):
            try:
                return self.annotate(image_path, *a, **k)
            except TypeError:
                return self.annotate()
        if self.annotate is None:
            return ""
        return self.annotate

    def __enter__(self):
        if self.memory_dir is None:
            self._tmpdir = self._tmpdir or tempfile.mkdtemp()
            self.memory_dir = self._tmpdir
        os.makedirs(self.memory_dir, exist_ok=True)
        self._memory_path = os.path.join(self.memory_dir, "memory.json")
        self._stop_file = os.path.join(self.memory_dir, "stop")
        self._saved = {
            "_HER_MEMORY_DIR": globals().get("_HER_MEMORY_DIR", None),
            "_HER_MEMORY_PATH": globals().get("_HER_MEMORY_PATH", None),
            "_HER_TASK_STOP_FILE": globals().get("_HER_TASK_STOP_FILE", None),
            "_her_desktop_text_call": globals().get("_her_desktop_text_call", None),
            "_her_desktop_vision_call": globals().get("_her_desktop_vision_call", None),
            "_her_desktop_ssh": globals().get("_her_desktop_ssh", None),
            "_her_computer_capture": globals().get("_her_computer_capture", None),
            "_her_computer_annotate": globals().get("_her_computer_annotate", None),
        }
        globals()["_HER_MEMORY_DIR"] = self.memory_dir
        globals()["_HER_MEMORY_PATH"] = self._memory_path
        globals()["_HER_TASK_STOP_FILE"] = self._stop_file
        globals()["_her_desktop_text_call"] = self._router
        globals()["_her_desktop_vision_call"] = self._vision
        globals()["_her_desktop_ssh"] = self._ssh
        globals()["_her_computer_capture"] = self._capture
        globals()["_her_computer_annotate"] = self._annotate
        return self

    def __exit__(self, *exc):
        for key, val in self._saved.items():
            if val is None:
                continue
            globals()[key] = val
        return False


def _her_fixture_run(fixture):
    """运行单个离线夹具，返回 (任务结果, 夹具应用)。"""
    if not isinstance(fixture, dict):
        raise ValueError("夹具必须是 JSON 对象")
    goal = str(fixture.get("goal") or fixture.get("task") or "").strip()
    if not goal:
        raise ValueError("夹具缺少 goal")
    max_steps = fixture.get("max_steps", 8)
    app = _HerFixtureApp(fixture)
    with app:
        result = t_her_computer_task(goal, max_steps=max_steps)
    return result, app


def t_her_computer_replay(path: str, bench: bool = False) -> str:
    """离线回放 JSON 夹具；目录或 bench=True 时运行基准。"""
    target = str(path or "").strip()
    if not target:
        return "需要夹具文件或目录路径"
    if bench or os.path.isdir(target):
        return _her_replay_bench(target)
    try:
        with open(target, "r", encoding="utf-8") as fh:
            fixture = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 无法读取夹具：{exc}"
    try:
        result, app = _her_fixture_run(fixture)
    except ValueError as exc:
        return f"FAIL {exc}"
    stats = (f"调用统计：router={app.calls['router']} vision={app.calls['vision']} "
             f"ssh={app.calls['ssh']} capture={app.calls['capture']}")
    return f"{result}\n{stats}"


def _her_replay_bench(path: str) -> str:
    """批量回放目录中的 JSON 夹具并输出基准报告。"""
    import glob as _glob
    target = str(path or "").strip()
    if not target:
        return "需要夹具文件或目录路径"
    if os.path.isfile(target):
        files = [target]
    elif os.path.isdir(target):
        files = sorted(_glob.glob(os.path.join(target, "*.json")))
    else:
        return f"FAIL 路径不存在：{target}"
    if not files:
        return "FAIL 未找到 JSON 夹具"
    totals = {"router": 0, "vision": 0, "ssh": 0, "capture": 0,
              "verify": 0, "annotate": 0}
    passed = 0
    lines = [f"回放基准（{len(files)} 个夹具）："]
    for fp in files:
        name = os.path.basename(fp)
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                fixture = json.load(fh)
            result, app = _her_fixture_run(fixture)
            ok = "任务完成" in str(result)
            if ok:
                passed += 1
            for key in totals:
                totals[key] += int(app.calls.get(key, 0))
            status = "通过" if ok else "未完成"
            lines.append(f"- {name}：{status}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"- {name}：FAIL {exc}")
    lines.append(f"总计：{passed}/{len(files)} 通过")
    lines.append("调用统计：" + " ".join(
        f"{k}={v}" for k, v in totals.items() if v))
    return "\n".join(lines)


def t_her_computer_task(goal: str, max_steps: int = 8,
                        dry_run: bool = False, guide: bool = False,
                        progress=None) -> str:
    """桌面任务循环：命令可稳定完成时走命令分支，否则走视觉循环。"""
    goal = str(goal or "").strip()
    if not goal:
        return "需要任务目标 goal"
    if not _her_permission_allowed("task"):
        return "FAIL 权限不足：缺少 task 范围"
    preview = ("guide" if _her_confirm_true(guide)
               else "dry_run" if _her_confirm_true(dry_run) else "")
    timing = _HerTaskTiming(goal)

    def _progress(message):
        if callable(progress):
            try:
                progress(str(message))
            except Exception:  # noqa: BLE001
                pass

    _progress(f"开始任务：{goal}")
    try:
        result = _her_task_loop(goal, max_steps, timing, preview=preview,
                               progress=progress)
    except Exception as exc:  # noqa: BLE001
        timing.finish("exception",
                      error=f"{type(exc).__name__}: {str(exc)[:120]}")
        raise
    timing.finish(_her_task_outcome_from_result(result))
    return result


def _her_task_loop(goal: str, max_steps: int, timing: "_HerTaskTiming",
                   preview: str = "", progress=None) -> str:
    try:
        max_steps = max(1, min(int(max_steps), 20))
    except (TypeError, ValueError):
        max_steps = 8

    def _progress(message):
        if callable(progress):
            try:
                progress(str(message))
            except Exception:  # noqa: BLE001
                pass

    history: list[str] = []
    try:
        if os.path.exists(_HER_TASK_STOP_FILE):
            os.remove(_HER_TASK_STOP_FILE)
    except OSError:
        pass
    try:
        _data = _her_memory_load()
        if _data.get("pending_confirm"):
            _data["pending_confirm"] = None
            _her_memory_save(_data)
    except Exception:  # noqa: BLE001
        pass
    prefs_text = _her_memory_preferences_text()
    nudge_text = _her_memory_nudge(goal)
    # UIA 优先：指定窗口时枚举一次可点控件摘要，注入 prompt 让模型按控件名落点，
    # 减少「看图点不准→再截图」的多余 VLM 往返；不指定则零额外开销。
    uia_context = ""
    uia_win = (os.environ.get("HER_CUA_UIA_WINDOW") or "").strip()
    if uia_win and os.environ.get("HER_CUA_UIA_HINT", "1") != "0":
        try:
            from cua_delta import uia_brief
            if os.name == "nt" and WC is not None:
                _hwnd, _actual = WC._find_window(uia_win)
                _items = WC._elements(_actual, "", limit=30) if _hwnd else []
            else:
                _hwnd, _actual = _find_window(uia_win)
                _items = _elements(_actual, "", limit=30) if _hwnd else []
            _brief = uia_brief(_items, limit=15)
            if _brief:
                uia_context = ("当前窗口「" + str(_actual) + "」可点控件"
                               "（优先用控件名操作，少靠猜坐标）：\n" + _brief)
        except Exception:  # noqa: BLE001
            uia_context = ""
    skill_text = ""
    try:
        from assistant_skills import skill_hint as _assistant_skill_hint
        skill_text = _assistant_skill_hint(goal)
    except Exception:  # noqa: BLE001
        skill_text = ""
    if skill_text:
        history.append(skill_text)
    available_checks: list[str] = []
    guide_steps: list[str] = []
    last_guide_sig = None
    t_route = _her_task_clock()
    plan = _her_task_plan_cache_get(goal)
    if plan:
        mode = "command"
        timing.log("route", t_route, outcome="cached")
    else:
        plan = _her_task_plan_commands(goal, max_steps)
        mode = str(plan.get("mode") or "").strip().lower()
        timing.log("route", t_route, outcome=mode or "empty")
    _progress(f"规划模式：{mode or 'vision'}")
    if mode in ("command", "cmd", "shell"):
        t_norm = _her_task_clock()
        plan_norm, bad = _her_task_normalize_plan(plan, max_steps)
        if bad:
            _her_task_plan_cache_drop(goal)
            timing.log("normalize", t_norm, outcome="skip", error=bad)
            history.append(f"命令分支跳过：{bad}；转入视觉循环")
            if preview:
                label = _her_task_preview_label(preview)
                return (f"{label}：命令模式：计划无效（{bad}）；"
                        f"正式运行会转入视觉循环\n未执行任何命令。")
        else:
            timing.log("normalize", t_norm, outcome="ok")
            t_confirm = _her_task_clock()
            hard_risks = []
            risks = []
            for cmd in plan_norm["commands"] + plan_norm["checks"]:
                hr = _her_task_hard_blocked(cmd)
                if hr and hr not in hard_risks:
                    hard_risks.append(hr)
                risk = _her_task_command_risk(
                    cmd, exists=_her_task_path_exists)
                if risk and risk not in risks:
                    risks.append(risk)
            if preview:
                timing.log("confirm", t_confirm, outcome="preview")
                timing.log("preview", _her_task_clock(), outcome=preview)
                return _her_task_preview_plan(plan_norm, risks, preview)
            if hard_risks:
                reason = "；".join(hard_risks)
                timing.log("confirm", t_confirm, outcome="blocked")
                _progress("破坏性操作已拦截")
                return (f"任务已拦截（破坏性操作）：{reason}\n"
                        "未执行任何命令。")
            _auto = (CUA_AUTO.get("on") or FULL_ACCESS.get("on"))
            if risks and not _auto:
                reason = "；".join(risks)
                _her_save_pending_confirm(goal, plan_norm, reason,
                                          remaining=max(1, max_steps))
                _her_memory_record_task(goal, "confirm", 0, "敏感动作待确认",
                                        history)
                timing.log("confirm", t_confirm, outcome="pending")
                _progress("等待用户确认敏感动作")
                preview = " | ".join(
                    cmd[:120] for cmd in plan_norm["commands"][:5])
                return (f"任务待确认（敏感动作）：{reason}\n"
                        "未执行任何命令。请用户在 "
                        f"{int(_HER_CONFIRM_COUNTDOWN_SECONDS)} 秒内确认，调用 "
                        "her_computer_confirm(approve=true) 执行，或 "
                        "approve=false 取消。\n"
                        f"计划命令：{preview}")
            timing.log("confirm", t_confirm, outcome="none")
            timing.mode = "command"
            plan_state: dict = {}
            result, plan_hist = _her_task_execute_plan(
                goal, plan_norm, timing, state=plan_state)
            history.extend(plan_hist)
            if result:
                _progress("命令执行完成")
                return result + "\n" + "\n".join(history[-8:])
            if not plan_state.get("checks_ran"):
                available_checks = list(plan_norm.get("checks") or [])
            timing.mode = "vision"
    timing.mode = "vision"
    consecutive_failures = 0
    last_action_name = ""
    capture_state = {"count": 0,
                     "limit": max(1, int(_HER_SCREEN_MAX_CAPTURES))}
    last_planned_fp = ("", None)
    last_verify_fp = ("", None)
    stale_hint = ""
    frame_path = ""
    frame_fp = ("", None)
    view_path = ""
    frame_from_action = False
    unchanged_streak = 0

    def _cleanup(*paths: str) -> None:
        for _p in paths:
            if _p and os.path.isfile(_p):
                try:
                    os.remove(_p)
                except OSError:
                    pass

    def _capture(tag: str, step_no: int) -> tuple[str, str]:
        if capture_state["count"] >= capture_state["limit"]:
            return "", f"截屏次数达到上限（{capture_state['limit']}）"
        capture_state["count"] += 1
        started = _her_task_clock()
        cap_path, cap_err = _her_computer_capture()
        timing.log("capture", started, step=step_no, action=tag,
                   outcome="error" if cap_err else "ok", error=cap_err)
        return cap_path, cap_err

    for step in range(1, max_steps + 1):
        _progress(f"第 {step}/{max_steps} 步")
        _bg_job_id = _her_task_local_job_id()
        if _bg_job_id:
            with _HER_BG_TASK_LOCK:
                _bg_job = _HER_BG_TASKS.get(_bg_job_id)
            if _bg_job is not None and _bg_job.get("cancel_requested"):
                _cleanup(view_path, frame_path)
                _progress("任务已取消")
                return ("任务已停止：用户请求取消。\n"
                        + "\n".join(history[-8:]))
        if os.path.exists(_HER_TASK_STOP_FILE):
            try:
                os.remove(_HER_TASK_STOP_FILE)
            except OSError:
                pass
            _cleanup(view_path, frame_path)
            _progress("任务已停止")
            return ("任务已停止：用户请求停止。\n"
                    + "\n".join(history[-8:]))
        if (not frame_path
                or _her_screen_force_recapture(unchanged_streak)):
            if frame_path and _her_screen_force_recapture(unchanged_streak):
                _cleanup(frame_path)
                frame_path = ""
                frame_fp = ("", None)
            tag = ("initial" if step == 1 and capture_state["count"] == 0
                   else "check")
            cap_path, cap_err = _capture(tag, step)
            if cap_err:
                _cleanup(view_path, cap_path)
                return (f"任务中止：{cap_err}。\n"
                        + ("\n".join(history[-6:]) if history else ""))
            frame_path = cap_path
            frame_fp = _her_screen_fingerprint(frame_path)
            frame_from_action = False
        changed = None
        if frame_fp[1] is not None and last_planned_fp[1] is not None:
            changed = _her_screen_changed(last_planned_fp, frame_fp)
        if changed is False:
            # 画面未变时继续规划，只复用上一张标注图，不重复截图或标注。
            stale_hint = "上次观察后屏幕无变化，上一步动作可能未生效"
            history.append(
                f"第{step}步：屏幕无变化，复用上一张标注图继续规划")
            if not (view_path and os.path.isfile(view_path)):
                t_annotate = _her_task_clock()
                view_path = _her_computer_annotate(frame_path) or frame_path
                timing.log("annotate", t_annotate, step=step)
        else:
            stale_hint = ""
            if view_path and view_path != frame_path:
                _cleanup(view_path)
            t_annotate = _her_task_clock()
            view_path = _her_computer_annotate(frame_path) or frame_path
            timing.log("annotate", t_annotate, step=step)
        _verify_changed = (last_verify_fp[1] is None
                           or _her_screen_changed(last_verify_fp, frame_fp) is not False)
        quick_action = (_her_task_quick_decision(
            goal, available_checks, changed, last_action_name)
            if _verify_changed else None)
        if quick_action is not None:
            raw = json.dumps(quick_action, ensure_ascii=False)
            action = quick_action
            t_vision = _her_task_clock()
            timing.log("vision", t_vision, step=step, action="quick",
                       outcome="quick")
        else:
            hist = "\n".join(history[-8:]) or "（无）"
            prompt = (
            "你是遥控 Linux 桌面的电脑操作代理。按“观察-规划-执行-校验”工作。\n"
            f"目标：{goal}\n"
            f"这是第 {step}/{max_steps} 步。先看截图并校验上一步是否生效，再决定一个动作。\n"
            f"已完成记录：\n{hist}\n"
            + (f"{stale_hint}\n" if stale_hint else "") +
            (f"{prefs_text}\n" if prefs_text else "") +
            (f"{nudge_text}\n" if nudge_text else "") +
            (f"{skill_text}\n" if skill_text else "") +
            (f"{uia_context}\n" if uia_context else "") +
            "只输出一个 JSON 对象，不要解释，不要 markdown：\n"
            '{"observation":"当前屏幕观察与上一步校验",'
            '"plan":"下一步计划",'
            '"action":"click|type|key|open|browser|fetch|point|notify|windows|ui|scroll|drag|handoff|rollback|wait|done",'
            '"x":0,"y":0,"button":1,"clicks":1,'
            '"text":"","key":"","app":"xterm","seconds":1,'
            '"direction":"down","amount":3,'
            '"x1":0,"y1":0,"x2":0,"y2":0,'
            '"summary":""}\n'
            "规则：坐标是截图像素坐标；每一步只做一个动作；"
            "输入文字前先点输入框，输入后可下一步按 Return；"
            "需要打开网页时用 browser/fetch；需要用户完成登录或 2FA 时用 handoff；"
            "需要指出位置时用 point；确认目标完成时 action=done，并填写 summary。")
            t_vision = _her_task_clock()
            _HER_TASK_LOCAL.change_ratio = _her_screen_change_ratio(
                last_planned_fp, frame_fp)
            raw = _her_desktop_vision_call(prompt, view_path)
            timing.log("vision", t_vision, step=step, action="plan",
                       outcome="ok" if raw else "empty",
                       error="" if raw else "视觉模型无返回")
            if not raw:
                _cleanup(view_path, frame_path)
                return (f"任务中止：视觉模型无返回（第 {step} 步）。"
                        + ("\n" + "\n".join(history[-6:]) if history else ""))
            action = _parse_her_task_json(raw)
            if not isinstance(action, dict):
                _cleanup(view_path, frame_path)
                return f"任务中止：模型输出不是 JSON：{raw[:200]}"
        last_planned_fp = frame_fp
        stale_hint = ""
        act = str(action.get("action") or "").strip().lower()
        obs = str(action.get("observation") or "").strip()[:200]
        plan = str(action.get("plan") or "").strip()[:200]
        history.append(f"第{step}步 观察：{obs}；计划：{plan}；动作：{act}")
        last_action_name = act
        if preview:
            action_desc = _her_task_describe_action(action, act)
            if preview == "guide":
                sig = (obs, plan, act)
                if last_guide_sig is not None and sig == last_guide_sig:
                    guide_steps.append(
                        f"第 {step} 步：检测到重复步骤，停止多步引导。")
                    _cleanup(view_path, frame_path)
                    timing.log("preview", _her_task_clock(), step=step,
                               outcome=preview)
                    return (_her_task_preview_label(preview)
                            + "：视觉模式（多步引导）\n"
                            + "\n\n".join(guide_steps)
                            + "\n未执行任何操作。")
                last_guide_sig = sig
                step_lines = [f"第 {step} 步",
                              f"观察：{obs or '（无）'}",
                              f"操作引导：{plan or '（无）'}",
                              f"建议动作：{action_desc}"]
                guide_steps.append("\n".join(step_lines))
                _progress(f"第 {step} 步引导：{plan or action_desc}")
                if act in ("done", "finish", "complete", "完成"):
                    guide_steps.append("完成：" + str(
                        action.get("summary") or "").strip())
                    _cleanup(view_path, frame_path)
                    timing.log("preview", _her_task_clock(), step=step,
                               outcome=preview)
                    return (_her_task_preview_label(preview)
                            + "：视觉模式（多步引导）\n"
                            + "\n\n".join(guide_steps)
                            + "\n未执行任何操作。")
                # 多步引导：不执行，继续下一步规划
                continue
            lines = [_her_task_preview_label(preview) + "：视觉模式",
                     f"观察：{obs or '（无）'}"]
            lines.append(f"计划：{plan or '（无）'}")
            lines.append(f"下一步动作：{action_desc}")
            lines.append("未执行任何操作。")
            _cleanup(view_path, frame_path)
            timing.log("preview", _her_task_clock(), step=step,
                       outcome=preview)
            return "\n".join(lines)
        if act in ("done", "finish", "complete", "完成"):
            t_verify = _her_task_clock()
            same_as_last_verify = (
                frame_fp[1] is not None
                and last_verify_fp[1] is not None
                and _her_screen_changed(last_verify_fp, frame_fp) is False)
            if same_as_last_verify:
                timing.log("verify", t_verify, step=step, action="done",
                           outcome="skipped")
                verify = {"done": False,
                          "observation": "屏幕自上次验收未变化，直接拒绝 done"}
            elif available_checks:
                checks_ok, check_lines = _her_task_run_checks(
                    available_checks, timing=timing, step=step)
                history.extend(check_lines)
                timing.log("verify", t_verify, step=step, action="done",
                           outcome="checks_ok" if checks_ok else "checks_failed")
                verify = {
                    "done": checks_ok,
                    "observation": ("校验命令通过" if checks_ok
                                    else "校验命令未通过"),
                    "summary": "",
                }
            else:
                verify = _her_task_verify(goal, frame_path)
                timing.log("verify", t_verify, step=step, action="done",
                           outcome="done" if verify.get("done") is True
                           else "not_done")
            if verify.get("done") is True:
                summary = (str(verify.get("summary") or "").strip()
                           or str(action.get("summary") or "").strip()
                           or plan or obs or "校验命令通过")
                _her_memory_record_task(goal, "done", step, summary, history)
                _cleanup(view_path, frame_path)
                return (f"任务完成（{step}步）：{summary}\n"
                        + "\n".join(history[-6:]))
            last_verify_fp = frame_fp
            history.append("  校验未通过："
                           + str(verify.get("observation") or "目标尚未完成")[:200])
            continue
        t_act = _her_task_clock()
        if act == "click":
            result = t_her_computer_click(x=action.get("x"), y=action.get("y"),
                                          button=action.get("button", 1),
                                          clicks=action.get("clicks", 1))
        elif act == "type":
            result = t_her_computer_type(text=str(action.get("text") or ""))
        elif act == "key":
            result = t_her_computer_key(key=str(action.get("key") or ""))
        elif act == "open":
            result = t_her_computer_open(app=str(action.get("app") or "xterm"))
        elif act == "browser":
            result = t_her_computer_open_browser(
                url=str(action.get("url") or action.get("text") or ""))
        elif act == "fetch":
            result = t_her_computer_web_fetch(
                url=str(action.get("url") or action.get("text") or ""))
        elif act == "point":
            result = t_her_computer_point(x=action.get("x"),
                                          y=action.get("y"))
        elif act == "notify":
            result = t_her_computer_notify(
                text=str(action.get("text") or ""))
        elif act == "handoff":
            remaining = max(1, max_steps - step)
            _her_save_handoff(
                goal, history,
                str(action.get("text") or action.get("reason")
                    or "需要用户完成登录或 2FA"),
                remaining=remaining)
            result = "已暂停并交接给用户"
        elif act == "windows":
            result = t_her_computer_windows()
        elif act == "ui":
            result = t_her_computer_ui(window=str(action.get("window") or ""))
        elif act == "scroll":
            result = t_her_computer_scroll(
                direction=str(action.get("direction") or "down"),
                amount=action.get("amount", 3),
                x=action.get("x"), y=action.get("y"))
        elif act == "drag":
            result = t_her_computer_drag(
                x1=action.get("x1", action.get("x")),
                y1=action.get("y1", action.get("y")),
                x2=action.get("x2"), y2=action.get("y2"),
                button=action.get("button", 1))
        elif act == "rollback":
            result = t_her_computer_rollback()
        elif act in ("wait", "sleep"):
            try:
                seconds = max(0.2, min(float(action.get("seconds") or 1), 5))
            except (TypeError, ValueError):
                seconds = 1
            time.sleep(seconds)
            result = f"已等待 {seconds:g} 秒"
        else:
            result = f"不支持的动作：{act or '空'}"
        timing.log("act", t_act, step=step, action=act or "empty",
                   outcome=("failed" if _her_task_action_failed(result)
                            else "ok"))
        result_text = str(result)
        if act == "handoff":
            _cleanup(view_path, frame_path)
            _her_memory_record_task(goal, "handoff", step,
                                    "用户交接", history)
            return (f"任务暂停（交接）：{result_text}\n"
                    + "\n".join(history[-8:]))
        _MUTATING_ACTIONS = {"click", "type", "key", "open", "drag", "point"}
        if (act in _MUTATING_ACTIONS
                and str(result).startswith("FAIL")):
            t_recover = _her_task_clock()
            recovery = t_her_computer_rollback(act, action)
            timing.log("recover", t_recover, step=step, action=act)
            history.append(f"  恢复：{recovery[:120]}")
            result_text = result_text + " | " + recovery
        if _her_task_action_failed(result):
            consecutive_failures += 1
        else:
            consecutive_failures = 0
        if consecutive_failures >= 3:
            if _her_failure_escalation_enabled():
                _cleanup(view_path, frame_path)
                _her_save_handoff(
                    goal, history,
                    f"连续 {consecutive_failures} 步失败，升级为用户确认",
                    remaining=max(1, max_steps - step))
                _her_memory_record_task(
                    goal, "escalated", step,
                    f"连续 {consecutive_failures} 步失败，已升级交接", history)
                return (f"任务暂停（失败升级）：连续 {consecutive_failures} 步失败，"
                        "已交接给用户确认。\n"
                        + "\n".join(history[-8:]))
            _cleanup(view_path, frame_path)
            _her_memory_record_task(goal, "failed", step,
                                    f"连续 {consecutive_failures} 步失败", history)
            return (f"任务中止：连续 {consecutive_failures} 步失败。\n"
                    + "\n".join(history[-8:]))
        history.append(f"  执行：{result_text[:200]}")
        _progress(f"第{step}步 {act or '动作'}：{result_text[:120]}")
        # 动作后只截一张新帧并与动作前比较；未变化时短暂轮询等待界面稳定。
        before_fp = frame_fp
        post_path, post_err = _capture("post", step)
        if post_err:
            _cleanup(view_path, frame_path, post_path)
            return f"任务中止：{post_err}。\n" + "\n".join(history[-8:])
        post_fp = _her_screen_fingerprint(post_path)
        post_changed = _her_screen_changed(before_fp, post_fp)
        attempts = 0
        while (post_changed is False
               and attempts < int(_HER_SCREEN_POLL_MAX_ATTEMPTS)
               and not os.path.exists(_HER_TASK_STOP_FILE)):
            attempts += 1
            interval = _her_screen_adaptive_poll_interval(unchanged_streak)
            if interval:
                time.sleep(interval)
            _cleanup(post_path)
            post_path, post_err = _capture("poll", step)
            if post_err:
                _cleanup(view_path, frame_path, post_path)
                return f"任务中止：{post_err}。\n" + "\n".join(history[-8:])
            post_fp = _her_screen_fingerprint(post_path)
            post_changed = _her_screen_changed(before_fp, post_fp)
        if post_changed is False:
            unchanged_streak += 1
            waited = attempts * max(0.0, float(_HER_SCREEN_POLL_INTERVAL))
            history.append(f"  屏幕无变化（轮询等待约 {waited:.1f}s）")
            # 画面未变：丢弃新帧，保留原帧和标注图供下一步复用。
            _cleanup(post_path)
        else:
            unchanged_streak = 0
            _cleanup(view_path, frame_path)
            frame_path = post_path
            frame_fp = post_fp
            view_path = ""
        frame_from_action = True
        t_judge = _her_task_clock()
        j_outcome, j_note = _her_task_judge_action(
            act, result_text, post_changed)
        timing.log("judge", t_judge, step=step, action=act or "empty",
                   outcome=j_outcome)
        if j_outcome == "ui" and j_note:
            history.append(f"  界面文本：{j_note[:160]}")
    if preview == "guide" and guide_steps:
        _cleanup(view_path, frame_path)
        timing.log("preview", _her_task_clock(), step=max_steps,
                   outcome=preview)
        return (_her_task_preview_label(preview)
                + "：视觉模式（多步引导）\n"
                + "\n\n".join(guide_steps)
                + f"\n共 {len(guide_steps)} 步引导，未执行任何操作。")
    # 最终验收必须基于变化后的最新帧，不能用执行前的旧画面验收。
    if not (frame_path and frame_from_action):
        _cleanup(view_path, frame_path)
        view_path = ""
        end_path, end_err = _capture("final", max_steps)
        if end_err:
            _cleanup(end_path)
            return (f"达到最大步数 {max_steps}，最终截图失败：{end_err}。\n"
                    + "\n".join(history[-8:]))
        frame_path = end_path
        frame_fp = _her_screen_fingerprint(frame_path)
    if (frame_fp[1] is not None and last_verify_fp[1] is not None
            and _her_screen_changed(last_verify_fp, frame_fp) is False):
        _cleanup(view_path, frame_path)
        _her_memory_record_task(goal, "not_done", max_steps,
                                "屏幕未变化，拒绝旧帧验收", history)
        return (f"达到最大步数 {max_steps}，尚未确认完成"
                "（屏幕自上次验收未变化）。\n"
                + "\n".join(history[-8:]))
    t_verify = _her_task_clock()
    if available_checks:
        checks_ok, check_lines = _her_task_run_checks(
            available_checks, timing=timing, step=max_steps)
        history.extend(check_lines)
        timing.log("verify", t_verify, step=max_steps, action="final",
                   outcome="checks_ok" if checks_ok else "checks_failed")
        verify = {
            "done": checks_ok,
            "observation": "校验命令通过" if checks_ok else "校验命令未通过",
            "summary": "校验命令通过" if checks_ok else "",
        }
    else:
        verify = _her_task_verify(goal, frame_path)
        timing.log("verify", t_verify, step=max_steps, action="final",
                   outcome="done" if verify.get("done") is True else "not_done")
    _cleanup(view_path, frame_path)
    if verify.get("done") is True:
        summary = (str(verify.get("summary") or "").strip()
                   or ("校验命令通过" if available_checks else ""))
        _her_memory_record_task(goal, "done", max_steps, summary, history)
        return (f"任务完成：{summary}\n"
                + "\n".join(history[-6:]))
    _her_memory_record_task(goal, "not_done", max_steps, "未确认完成", history)
    return (f"达到最大步数 {max_steps}，尚未确认完成。\n"
            + "\n".join(history[-8:]))


HER_REMOTE_APPS = {"xterm": "xterm", "terminal": "xterm", "终端": "xterm",
                   "tilix": "tilix", "terminator": "tilix"}


def t_her_computer_open(app: str = "xterm") -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    name = str(app or "xterm").strip().lower()
    exe = HER_REMOTE_APPS.get(name)
    if not exe:
        return f"FAIL 远端只允许打开：{', '.join(sorted(HER_REMOTE_APPS))}"
    if exe == "tilix":
        script = ("nohup tilix --title='her@vps' "
                  ">/dev/null 2>&1 &\n")
    else:
        script = ("nohup xterm -title 'her@vps' -geometry 90x26+80+80 "
                  "-bg '#1c1411' -fg '#f5e6d8' >/dev/null 2>&1 &\n")
    try:
        out = _her_desktop_ssh(script, timeout=15)
    except subprocess.TimeoutExpired:
        return "FAIL 远端打开应用超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 远端打开应用失败：{err}"
    her_desktop_activity("打开应用", exe)
    return f"已在远端桌面打开 {exe}"


_HER_MEMORY_DIR = os.path.join(os.path.expanduser("~"), ".config", "prisiragent")
_HER_MEMORY_PATH = os.path.join(_HER_MEMORY_DIR, "her_memory.json")
_HER_HANDOFF_PATH = os.path.join(_HER_MEMORY_DIR, "her_handoff.json")
_HER_TASK_STOP_FILE = "/tmp/her-task-stop"
_HER_PERMISSION_SCOPES: set[str] = {"observe", "act", "task", "file", "system"}
_HER_PERMISSION_LOCK = threading.Lock()
_HER_PERMISSION_AUDIT: list[dict] = []
_HER_PERMISSION_PATH = os.path.join(_HER_MEMORY_DIR, "her_permission_scopes.json")
_HER_PERMISSION_SCOPE_LABELS = {
    "observe": "观察", "act": "操作", "task": "任务",
    "file": "文件", "system": "系统"}
_HER_CONFIRM_COUNTDOWN_SECONDS = float(
    os.environ.get("HER_CONFIRM_COUNTDOWN_SECONDS", "60") or 60)
_HER_STOP_STATE = {"armed_at": 0.0}
_HER_STOP_ARM_INTERVAL = 2.0
_HER_STOP_LOCK = threading.Lock()
_HER_REDACT_PATTERNS = [
    re.compile(
        r"(?i)(password|passwd|pwd|token|secret|api[_-]?key|"
        r"access[_-]?key)\s*[:=]\s*\S+"),
    re.compile(r"(?i)bearer\s+\S+"),
]
_HER_BG_TASKS: dict[str, dict] = {}
_HER_BG_TASK_LOCK = threading.Lock()
_HER_BG_JOB_SEQ = 0
_HER_BG_MAX_CONCURRENCY = 1
_HER_BG_STATUS_LABEL = {"running": "运行中", "done": "已完成",
                        "paused": "待处理", "stopped": "已停止",
                        "cancelling": "取消中", "failed": "未完成"}
_HER_TASK_TIMING_FILE = "her_task_timings.jsonl"
_HER_TASK_TIMING_MAX_BYTES = 200_000
_HER_TASK_TIMING_KEEP_LINES = 400
_HER_TASK_TIMING_LOCK = threading.Lock()
_HER_TASK_SEQ = 0
_HER_TASK_LOCAL = threading.local()


def _her_task_clock() -> float:
    return time.monotonic()


def _her_task_ms(started: float) -> int:
    return max(0, int(round((_her_task_clock() - started) * 1000)))


def _her_task_local_job_id() -> str:
    return str(getattr(_HER_TASK_LOCAL, "job_id", "") or "")


def _her_task_command_name(command: str) -> str:
    """只取命令名，避免把参数或敏感值写进耗时日志。"""
    try:
        leaves, _ = _her_task_leaf_commands(command)
    except Exception:  # noqa: BLE001
        leaves = []
    names: list[str] = []
    for leaf in leaves:
        if leaf:
            name = os.path.basename(str(leaf[0])).lower()
            if name and name not in names:
                names.append(name)
    return ",".join(names)[:60]


def _her_task_outcome_from_result(result: str) -> str:
    lines = str(result or "").strip().splitlines()
    first = lines[0] if lines else ""
    if first.startswith("任务完成"):
        return "done"
    if first.startswith("预演"):
        return "dry_run"
    if first.startswith("操作引导"):
        return "guide"
    if first.startswith("任务待确认"):
        return "confirm"
    if first.startswith("任务暂停") or first.startswith("已暂停"):
        return "paused"
    if first.startswith("任务已停止"):
        return "stopped"
    if first.startswith("任务中止"):
        return "aborted"
    return "failed"


def _her_format_ms(ms) -> str:
    try:
        value = max(0, int(ms))
    except (TypeError, ValueError):
        value = 0
    if value < 1000:
        return f"{value}ms"
    if value < 60000:
        return f"{value / 1000:.2f}s"
    return f"{value // 60000}m{(value % 60000) / 1000:.1f}s"


def _her_task_timing_path() -> str:
    return os.path.join(_HER_MEMORY_DIR, _HER_TASK_TIMING_FILE)


def _her_task_timing_write(entry: dict) -> None:
    path = _her_task_timing_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _HER_TASK_TIMING_LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            try:
                if os.path.getsize(path) > _HER_TASK_TIMING_MAX_BYTES:
                    with open(path, "r", encoding="utf-8") as fh:
                        lines = fh.readlines()
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.writelines(lines[-_HER_TASK_TIMING_KEEP_LINES:])
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _her_task_timing_log(task_id: str, goal: str, stage: str,
                         wall_ms: int, *, mode: str = "", job_id: str = "",
                         step: int = 0, action: str = "", outcome: str = "",
                         error: str = "") -> None:
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ts": round(time.time(), 3),
        "task_id": task_id,
        "job_id": job_id or _her_task_local_job_id(),
        "goal": _her_redact(str(goal or ""))[:80],
        "stage": stage,
        "wall_ms": max(0, int(wall_ms)),
        "mode": str(mode or ""),
        "step": int(step or 0),
        "action": _her_redact(str(action or ""))[:60],
    }
    if outcome:
        entry["outcome"] = _her_redact(str(outcome))[:60]
    if error:
        entry["error"] = _her_redact(str(error))[:120]
    _her_task_timing_write(entry)


class _HerTaskTiming:
    def __init__(self, goal: str, mode: str = ""):
        global _HER_TASK_SEQ
        with _HER_TASK_TIMING_LOCK:
            _HER_TASK_SEQ += 1
            seq = _HER_TASK_SEQ
        self.task_id = f"task-{int(time.time() * 1000)}-{seq}"
        self.goal = str(goal or "")[:80]
        self.mode = str(mode or "")
        self.job_id = _her_task_local_job_id()
        self.started = _her_task_clock()

    def log(self, stage: str, started: float, **fields) -> int:
        wall_ms = _her_task_ms(started)
        fields.setdefault("mode", self.mode)
        fields.setdefault("job_id", self.job_id)
        _her_task_timing_log(self.task_id, self.goal, stage, wall_ms, **fields)
        return wall_ms

    def finish(self, outcome: str, error: str = "") -> int:
        total_ms = _her_task_ms(self.started)
        _her_task_timing_log(self.task_id, self.goal, "total", total_ms,
                             mode=self.mode, job_id=self.job_id,
                             outcome=outcome, error=error)
        return total_ms


def _her_memory_load() -> dict:
    try:
        with open(_HER_MEMORY_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"preferences": {}, "history": [], "corrections": [],
            "handoff": None}


def _her_permission_scopes_load() -> None:
    """从独立文件恢复权限范围；默认全部开启。"""
    try:
        with open(_HER_PERMISSION_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, (list, tuple, set)):
            items = data
        elif isinstance(data, dict):
            items = data.get("permission_scopes")
        else:
            items = None
        if isinstance(items, (list, tuple, set)):
            valid = [str(x).strip().lower()
                     for x in items
                     if str(x).strip().lower()
                     in _HER_PERMISSION_SCOPE_LABELS]
            if valid:
                with _HER_PERMISSION_LOCK:
                    _HER_PERMISSION_SCOPES.clear()
                    _HER_PERMISSION_SCOPES.update(valid)
    except Exception:  # noqa: BLE001
        pass


def _her_permission_scopes_save(items: list[str]) -> None:
    """持久化权限范围与审计记录到独立文件。"""
    try:
        directory = os.path.dirname(_HER_PERMISSION_PATH)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {
            "permission_scopes": list(items),
        }
        with open(_HER_PERMISSION_PATH, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


_her_permission_scopes_load()


def _her_memory_save(data: dict) -> None:
    try:
        os.makedirs(_HER_MEMORY_DIR, exist_ok=True)
        with open(_HER_MEMORY_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _her_memory_preferences_text() -> str:
    data = _her_memory_load()
    prefs = data.get("preferences") or {}
    if not prefs:
        return ""
    parts = [f"{k}={v}" for k, v in list(prefs.items())[:20]]
    return "用户偏好：" + "；".join(parts)


def _her_memory_record_task(goal: str, status: str, steps: int = 0,
                           note: str = "", history: list[str] | None = None) -> None:
    data = _her_memory_load()
    hist = data.setdefault("history", [])
    hist.append({"goal": goal[:200], "status": status,
                 "steps": steps, "note": note[:200],
                 "time": time.strftime("%Y-%m-%d %H:%M:%S")})
    if len(hist) > 50:
        del hist[:-50]
    _her_memory_save(data)
    try:
        from assistant_skills import record_task_skill
        record_task_skill(goal, status, steps, note, history or [])
    except Exception:  # noqa: BLE001
        pass


def t_assistant_skill_approve(candidate_id: str = "") -> str:
    try:
        from assistant_skills import approve_skill, load_candidates
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 导入技能模块失败：{exc}"
    cid = str(candidate_id or "").strip()
    if not cid:
        cands = load_candidates()
        if not cands:
            return "没有待审核的候选技能卡"
        cid = str(cands[0].get("id") or "")
    return (("已批准候选技能卡 " + cid) if approve_skill(cid)
            else ("未批准候选技能卡 " + cid + "（不存在、未通过或步骤为空）"))


def t_assistant_skill_reject(candidate_id: str = "") -> str:
    try:
        from assistant_skills import reject_skill, load_candidates
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 导入技能模块失败：{exc}"
    cid = str(candidate_id or "").strip()
    if not cid:
        cands = load_candidates()
        if not cands:
            return "没有待审核的候选技能卡"
        cid = str(cands[0].get("id") or "")
    return ("已拒绝候选技能卡 " + cid) if reject_skill(cid) else ("未找到候选技能卡 " + cid)


def _formal_skill_card(skill_id: str, passed: bool, ok: str) -> str:
    try:
        from assistant_skills import set_formal_skill_passed, load_skills
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 导入技能模块失败：{exc}"
    sid = str(skill_id or "").strip()
    if not sid:
        skills = load_skills()
        if not skills:
            return "没有待审核的技能卡"
        sid = str(skills[0].get("id") or "")
    return (ok + sid) if set_formal_skill_passed(sid, passed) else ("未找到技能卡 " + sid)


def t_assistant_skill_approve_formal(skill_id: str = "") -> str:
    return _formal_skill_card(skill_id, True, "已批准技能卡 ")


def t_assistant_skill_reject_formal(skill_id: str = "") -> str:
    return _formal_skill_card(skill_id, False, "已拒绝技能卡 ")


def t_assistant_skill_dedupe() -> str:
    try:
        from assistant_skills import dedupe_skills
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 导入技能模块失败：{exc}"
    merged = dedupe_skills()
    if not merged:
        return "没有发现可合并的重复技能卡"
    return "已合并技能卡：" + "，".join(merged)

def load_assistant_profile() -> str:
    try:
        with open(ASSISTANT_PROFILE_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def update_assistant_profile(summary: str, detail: str = "") -> None:
    summary = str(summary or "").strip()
    if not summary:
        return
    line = f"- {summary}"
    if detail:
        line += f"（{str(detail).strip()[:160]}）"
    try:
        os.makedirs(os.path.dirname(ASSISTANT_PROFILE_FILE), exist_ok=True)
        existing = ""
        if os.path.exists(ASSISTANT_PROFILE_FILE):
            with open(ASSISTANT_PROFILE_FILE, "r", encoding="utf-8") as fh:
                existing = fh.read()
        if line in existing:
            return
        with open(ASSISTANT_PROFILE_FILE, "a", encoding="utf-8") as fh:
            if not existing.strip():
                fh.write("# 用户画像\n\n")
            fh.write(line + "\n")
        compact_assistant_profile()
    except OSError:
        pass


def t_assistant_profile_update(summary: str, detail: str = "") -> str:
    """更新用户画像，供语音直接调用。"""
    summary = str(summary or "").strip()
    if not summary:
        return "需要 summary"
    try:
        update_assistant_profile(summary, str(detail or "").strip())
    except Exception as exc:  # noqa: BLE001
        return f"画像更新失败：{type(exc).__name__}: {str(exc)[:120]}"
    return f"已更新用户画像：{summary}"


def compact_assistant_profile(max_lines: int = 60) -> None:
    """Deduplicate and crop the assistant profile file."""
    try:
        if not os.path.exists(ASSISTANT_PROFILE_FILE):
            return
        with open(ASSISTANT_PROFILE_FILE, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        seen = set()
        kept = []
        for ln in lines:
            s = ln.strip()
            if s.startswith("#"):
                kept.append(ln)
                continue
            if not s:
                continue
            if s in seen:
                continue
            seen.add(s)
            kept.append(ln)
        # keep header + last (max_lines-1) entries
        header = [ln for ln in kept if ln.strip().startswith("#")]
        body = [ln for ln in kept if not ln.strip().startswith("#") and ln.strip()]
        if len(body) > max_lines:
            body = body[-max_lines:]
        out = ("\n".join(header + [""] + body)).strip() + "\n"
        with open(ASSISTANT_PROFILE_FILE, "w", encoding="utf-8") as fh:
            fh.write(out)
    except OSError:
        pass

def t_her_computer_memory_set(key: str, value: str = "",
                             scope: str = "preference") -> str:
    key = str(key or "").strip()
    if not key:
        return "FAIL 需要记忆键名 key"
    data = _her_memory_load()
    if str(scope or "").strip().lower() in ("correction", "纠正", "feedback"):
        data.setdefault("corrections", []).append(
            {"key": key, "value": str(value),
             "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        if len(data["corrections"]) > 50:
            del data["corrections"][:-50]
    else:
        data.setdefault("preferences", {})[key] = str(value)
    _her_memory_save(data)
    return f"已记住：{key} = {str(value)[:120]}"


def t_her_computer_memory_get(key: str = "") -> str:
    data = _her_memory_load()
    prefs = data.get("preferences") or {}
    key = str(key or "").strip()
    if key:
        if key in prefs:
            return f"{key} = {prefs[key]}"
        hits = [c for c in (data.get("corrections") or [])
                if c.get("key") == key]
        if hits:
            return f"{key} 纠正记录：" + " | ".join(
                str(c.get("value", "")) for c in hits[-5:])
        return f"未找到记忆：{key}"
    if not prefs and not data.get("corrections"):
        return "当前没有已保存的偏好或纠正"
    lines = ["偏好："]
    lines.extend(f"  {k} = {v}" for k, v in prefs.items())
    corrs = data.get("corrections") or []
    if corrs:
        lines.append("纠正：")
        for c in corrs[-10:]:
            lines.append(f"  {c.get('key')} = {c.get('value')}")
    return "\n".join(lines)


def t_her_computer_memory_list() -> str:
    data = _her_memory_load()
    prefs = data.get("preferences") or {}
    corrs = data.get("corrections") or []
    hist = data.get("history") or []
    out = [f"偏好 {len(prefs)} 条，纠正 {len(corrs)} 条，"
           f"任务历史 {len(hist)} 条"]
    if prefs:
        out.append("偏好：" + "；".join(
            f"{k}={v}" for k, v in list(prefs.items())[:10]))
    if hist:
        out.append("最近任务：")
        for h in hist[-5:]:
            out.append(f"  [{h.get('status')}] {h.get('goal')}"
                       f" ({h.get('steps', 0)}步)")
    return "\n".join(out)


def t_her_computer_memory_delete(key: str) -> str:
    key = str(key or "").strip()
    if not key:
        return "FAIL 需要键名 key"
    data = _her_memory_load()
    prefs = data.get("preferences") or {}
    removed = False
    if key in prefs:
        del prefs[key]
        removed = True
    corrs = [c for c in (data.get("corrections") or [])
             if c.get("key") != key]
    if len(corrs) != len(data.get("corrections") or []):
        removed = True
        data["corrections"] = corrs
    if removed:
        _her_memory_save(data)
        return f"已删除记忆：{key}"
    return f"未找到记忆：{key}"


def t_her_computer_stop(reason: str = "") -> str:
    """急停需要两次调用确认，避免误触。"""
    if not _her_permission_allowed("system"):
        return "FAIL 权限不足：缺少 system 范围"
    now = time.monotonic()
    with _HER_STOP_LOCK:
        armed_at = float(_HER_STOP_STATE.get("armed_at") or 0.0)
        if now - armed_at <= _HER_STOP_ARM_INTERVAL:
            _HER_STOP_STATE["armed_at"] = 0.0
            try:
                with open(_HER_TASK_STOP_FILE, "w", encoding="utf-8") as fh:
                    fh.write(str(reason or "user requested stop"))
            except Exception as exc:  # noqa: BLE001
                return f"FAIL 无法写入停止标志：{exc}"
            return "已请求停止当前 her 桌面任务（急停）"
        _HER_STOP_STATE["armed_at"] = now
    return ("已收到第一次停止请求；"
            "2 秒内再调用一次 her_computer_stop 确认急停")


def t_her_computer_resume() -> str:
    if not _her_permission_allowed("system"):
        return "FAIL 权限不足：缺少 system 范围"
    try:
        if os.path.exists(_HER_TASK_STOP_FILE):
            os.remove(_HER_TASK_STOP_FILE)
    except OSError:
        pass
    data = _her_memory_load()
    handoff = data.get("handoff")
    if isinstance(handoff, dict):
        return ("已清除停止标志。待恢复交接："
                + str(handoff.get("reason") or handoff.get("goal") or "")[:200])
    return "已清除停止标志，可以继续任务"


def t_her_computer_status() -> str:
    with _HER_PERMISSION_LOCK:
        scopes = sorted(_HER_PERMISSION_SCOPES)
    stopped = os.path.exists(_HER_TASK_STOP_FILE)
    data = _her_memory_load()
    handoff = data.get("handoff")
    pending = data.get("pending_confirm")
    lines = [f"停止标志：{'是' if stopped else '否'}",
             "权限范围：" + ", ".join(scopes),
             f"确认倒计时：{int(_HER_CONFIRM_COUNTDOWN_SECONDS)} 秒"]
    if isinstance(handoff, dict):
        lines.append("待恢复交接：" + str(
            handoff.get("reason") or handoff.get("goal") or "")[:200])
    else:
        lines.append("无待恢复交接")
    if isinstance(pending, dict):
        remaining = ""
        expires_at = pending.get("expires_at")
        if expires_at is not None:
            sec = max(0, int(float(expires_at) - time.time()))
            remaining = f"，剩余 {sec} 秒"
        lines.append("待确认敏感动作：" + str(
            pending.get("reason") or "需确认")[:120]
            + "（目标：" + str(pending.get("goal") or "")[:80] + "）"
            + remaining)
    else:
        lines.append("无待确认敏感动作")
    return "\n".join(lines)


def t_her_computer_annotate_tool(path: str, x=None, y=None,
                                 label: str = "") -> str:
    out = _her_computer_annotate(str(path or ""), x, y, label)
    return out if out else "FAIL 标注失败"


def _her_remote(script: str, timeout: int = 15):
    """执行远端脚本，返回 (结果, 错误文本)；超时时结果为 None。"""
    try:
        out = _her_desktop_ssh(script, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "超时"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return out, err
    return out, ""


def t_her_computer_point(x=None, y=None) -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    try:
        xi = int(x); yi = int(y)
    except (TypeError, ValueError):
        return "FAIL 需要整数 x/y 坐标"
    ax, ay = xi, yi
    if not (0 <= ax <= 4096 and 0 <= ay <= 4096):
        return "FAIL 坐标超出范围"
    script = f"xdotool mousemove --sync {ax} {ay}\n"
    out, err = _her_remote(script, 10)
    if out is None:
        return "FAIL 远端指针移动超时"
    if err:
        return f"FAIL 远端指针移动失败：{err}"
    her_desktop_activity("指针", f"({xi}, {yi})")
    return f"已将远端指针移动到 ({xi}, {yi})"


def t_her_computer_notify(text: str = "") -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    text = str(text or "").strip()
    if not text:
        return "FAIL 通知内容为空"
    script = ("notify-send 'her desktop' "
              + shlex.quote(text[:200]) + "\n")
    out, err = _her_remote(script, 10)
    if out is None:
        return "FAIL 远端通知超时"
    if err:
        return f"FAIL 远端通知失败：{err}"
    her_desktop_activity("通知", text[:80])
    return f"已发送远端通知：{text[:80]}"


def t_her_computer_open_browser(url: str = "") -> str:
    if not _her_permission_allowed("act"):
        return "FAIL 权限不足：缺少 act 范围"
    url = str(url or "").strip()
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    if url:
        script = ("nohup xterm -title 'her@vps' "
                  "-geometry 100x30+60+60 -bg '#1c1411' -fg '#f5e6d8' "
                  f"-e lynx {shlex.quote(url)} >/dev/null 2>&1 &\n")
    else:
        script = ("nohup xterm -title 'her@vps' "
                  "-geometry 100x30+60+60 -bg '#1c1411' -fg '#f5e6d8' "
                  "-e lynx >/dev/null 2>&1 &\n")
    out, err = _her_remote(script, 15)
    if out is None:
        return "FAIL 远端打开浏览器超时"
    if err:
        return f"FAIL 远端打开浏览器失败：{err}"
    her_desktop_activity("打开浏览器", url or "lynx")
    return f"已在远端桌面打开 lynx 浏览器" + (f"：{url}" if url else "")


def t_her_computer_web_fetch(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return "FAIL 需要网址 url"
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    script = f"lynx -dump -nolist {shlex.quote(url)}\n"
    out, err = _her_remote(script, 45)
    if out is None:
        return "FAIL 远端网页抓取超时"
    if err:
        return f"FAIL 远端网页抓取失败：{err}"
    text = (out.stdout or b"").decode("utf-8", "replace").strip()
    if not text:
        return "远端网页抓取为空"
    her_desktop_activity("网页抓取", url)
    return text[:6000]


def t_her_computer_file_list(path: str = ".") -> str:
    if not _her_permission_allowed("file"):
        return "FAIL 权限不足：缺少 file 范围"
    path = str(path or ".").strip()
    if not path or "\n" in path:
        return "FAIL 路径不合法"
    script = f"ls -la {shlex.quote(path)}\n"
    out, err = _her_remote(script, 15)
    if out is None:
        return "FAIL 远端列目录超时"
    if err:
        return f"FAIL 远端列目录失败：{err}"
    text = (out.stdout or b"").decode("utf-8", "replace").strip()
    her_desktop_activity("远端列目录", path)
    return text or "远端目录为空"


def t_her_computer_file_read(path: str) -> str:
    if not _her_permission_allowed("file"):
        return "FAIL 权限不足：缺少 file 范围"
    path = str(path or "").strip()
    if not path or "\n" in path:
        return "FAIL 路径不合法"
    base = os.path.basename(path).lower()
    if any(tok in base for tok in (
            "password", "passwd", "secret", ".env", "id_rsa",
            "id_ed25519", "shadow")):
        return "FAIL 隐私保护：拒绝读取可能包含敏感信息的文件"
    script = f"base64 -w0 {shlex.quote(path)}\n"
    out, err = _her_remote(script, 30)
    if out is None:
        return "FAIL 远端读文件超时"
    if err:
        return f"FAIL 远端读文件失败：{err}"
    raw = (out.stdout or b"").strip()
    try:
        data = base64.b64decode(raw)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 远端读文件解码失败：{exc}"
    if b"\x00" in data[:2048]:
        return f"远端二进制文件，大小 {len(data)} 字节：{path}"
    text = data.decode("utf-8", errors="replace")
    her_desktop_activity("远端读文件", path)
    return text[:6000] if text else f"远端文件为空：{path}"


def _her_confirm_true(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in (
        "1", "true", "yes", "y", "confirm", "approve", "确认", "同意")


def t_her_computer_file_write(path: str, content: str = "",
                              confirm: bool = False) -> str:
    if not _her_permission_allowed("file"):
        return "FAIL 权限不足：缺少 file 范围"
    path = str(path or "").strip()
    if not path or "\n" in path:
        return "FAIL 路径不合法"
    qpath = shlex.quote(path)
    check, err = _her_remote(f"test -e {qpath}\n", 10)
    if check is None:
        return "FAIL 远端写文件检查超时"
    if check.returncode not in (0, 1):
        detail = err or ((check.stderr or b"").decode("utf-8", "replace")[-200:])
        return f"FAIL 远端写文件检查失败：{detail}"
    if check.returncode == 0 and not _her_confirm_true(confirm):
        return (f"需要确认：远端文件已存在 {path}，未覆盖。"
                "请用户确认后传 confirm=true 重试")
    text = "" if content is None else str(content)
    b64 = base64.b64encode(text.encode("utf-8")).decode()
    script = (f"mkdir -p $(dirname {qpath}) && "
              f"printf '%s' {shlex.quote(b64)} | base64 -d > {qpath}\n")
    out, err = _her_remote(script, 30)
    if out is None:
        return "FAIL 远端写文件超时"
    if err:
        return f"FAIL 远端写文件失败：{err}"
    her_desktop_activity("远端写文件", path)
    return f"已写入远端文件 {path}（{len(text)} 字）"


def _her_save_pending_confirm(goal: str, plan: dict, reason: str = "",
                              remaining: int = 8) -> None:
    try:
        remaining = max(1, min(int(remaining), 20))
    except (TypeError, ValueError):
        remaining = 8
    data = _her_memory_load()
    data["pending_confirm"] = {
        "goal": str(goal or "")[:300],
        "plan": plan if isinstance(plan, dict) else {},
        "reason": str(reason or "")[:300],
        "remaining": remaining,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "expires_at": time.time()
        + _HER_CONFIRM_COUNTDOWN_SECONDS,
        "countdown": int(_HER_CONFIRM_COUNTDOWN_SECONDS),
    }
    _her_memory_save(data)


def _her_save_handoff(goal: str, history: list, reason: str = "",
                      remaining: int = 8) -> None:
    try:
        remaining = max(1, min(int(remaining), 20))
    except (TypeError, ValueError):
        remaining = 8
    data = _her_memory_load()
    data["handoff"] = {
        "goal": str(goal or "")[:300],
        "reason": str(reason or "")[:300],
        "history": list(history or [])[-12:],
        "remaining": remaining,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _her_memory_save(data)


def t_her_computer_handoff(reason: str = "", goal: str = "",
                           remaining: int = 8) -> str:
    note = str(reason or "需要用户完成登录或 2FA").strip()
    _her_save_handoff(goal, [], note, remaining=remaining)
    return (f"已暂停并交接给用户：{note}。"
            "请完成登录/2FA 后调用 her_computer_resume，再继续任务。")


def _her_task_succeeded(text: str) -> bool:
    """只认首行成功前缀，避免历史记录里的“任务完成”误判。"""
    first = str(text or "").strip().splitlines()
    return bool(first) and first[0].startswith("任务完成")


def t_her_computer_task_resume(goal: str = "") -> str:
    data = _her_memory_load()
    handoff = data.get("handoff")
    if not isinstance(handoff, dict):
        return "没有待恢复的交接任务"
    goal = str(goal or handoff.get("goal") or "").strip()
    if not goal:
        return ("交接记录缺少任务目标，无法自动恢复；"
                "请提供 goal 或重新发起任务")
    try:
        remaining = max(1, min(int(handoff.get("remaining") or 8), 20))
    except (TypeError, ValueError):
        remaining = 8
    try:
        if os.path.exists(_HER_TASK_STOP_FILE):
            os.remove(_HER_TASK_STOP_FILE)
    except OSError:
        pass
    try:
        result = t_her_computer_task(goal, max_steps=remaining)
    except Exception as exc:  # noqa: BLE001
        handoff["reason"] = (str(handoff.get("reason") or "")
                             + f" | 异常：{exc}")[:300]
        data["handoff"] = handoff
        _her_memory_save(data)
        return f"恢复失败：{type(exc).__name__}: {exc}"
    text = str(result or "")
    if _her_task_succeeded(text):
        data["handoff"] = None
        _her_memory_save(data)
    else:
        handoff["reason"] = (str(handoff.get("reason") or "")
                             + " | 上次未成功，可重试")[:300]
        data["handoff"] = handoff
        _her_memory_save(data)
    return text


def t_her_computer_confirm(approve: bool = False) -> str:
    data = _her_memory_load()
    pending = data.get("pending_confirm")
    if not isinstance(pending, dict):
        return "没有待确认的敏感动作"
    expires_at = pending.get("expires_at")
    if expires_at is not None and time.time() > float(expires_at):
        data["pending_confirm"] = None
        _her_memory_save(data)
        return ("待确认已过期（"
                + str(int(pending.get("countdown") or _HER_CONFIRM_COUNTDOWN_SECONDS))
                + "秒），已取消")
    if not _her_confirm_true(approve):
        data["pending_confirm"] = None
        _her_memory_save(data)
        return "已取消待确认的敏感动作"
    goal = str(pending.get("goal") or "").strip()
    plan = pending.get("plan")
    try:
        remaining = max(1, min(int(pending.get("remaining") or 8), 20))
    except (TypeError, ValueError):
        remaining = 8
    data["pending_confirm"] = None
    _her_memory_save(data)
    if not goal:
        return "待确认记录缺少任务目标，无法执行"
    plan_norm, bad = _her_task_normalize_plan(plan, remaining)
    if bad:
        return f"待确认命令已失效：{bad}"
    result, hist = _her_task_execute_plan(goal, plan_norm)
    if result:
        return result + "\n" + "\n".join(hist[-8:])
    return "已确认，但命令执行未成功：\n" + "\n".join(hist[-8:])


def _bg_announce_process_done(key: str, info: dict, rc) -> None:
    if not _UI_ACTIVE.get("on"):
        return
    command = str(info.get("command") or "").strip()
    tail = " ".join(str(info.get("output") or "").split())[-160:]
    state = f"退出码 {rc}" if rc is not None else "已结束"
    text = f"后台进程 {key} 已结束（{state}）：{command[:80]}"
    if tail:
        text += f"。输出：{tail}"
    try:
        _her_announce(text)
    except Exception:  # noqa: BLE001
        pass


_HER_ANNOUNCE_LOCK = threading.Lock()
_HER_ANNOUNCE_QUEUE: list[dict] = []
_HER_PLAYBACK_PENDING = False
_HER_PLAYBACK_GEN = 0
_HER_PLAYBACK_TIMEOUT = 60.0
_HER_PLAYBACK_TIMEOUT_PER_CHAR = 0.4
_HER_PLAYBACK_TIMEOUT_MAX = 600.0


def _her_show_announcement(item: dict) -> None:
    """在持有 TURN_LOCK 时追加一条后台告知；有扬声器就播报。"""
    text = str(item.get("text") or "")
    if not text:
        return
    try:
        append_conversation_turn("", text)
    except Exception:  # noqa: BLE001
        pass
    ui_set(add={"role": "assistant", "text": text})
    spoken = False
    speaker = ACTIVE_SPEAKER
    if item.get("speak", True) and speaker is not None:
        try:
            ui_set("speaking")
            say_local(speaker, text[:300], tts=True)
            spoken = True
        except Exception:  # noqa: BLE001
            pass
        finally:
            ui_set("idle")
    log_event("bg_announce", chars=len(text), spoken=spoken)


def _her_flush_announcements() -> None:
    """空闲时按先后顺序显示并播报排队中的后台告知；忙或等前端播完时保持排队。"""
    if _HER_PLAYBACK_PENDING:
        return
    while True:
        if not TURN_LOCK.acquire(blocking=False):
            return
        try:
            with _HER_ANNOUNCE_LOCK:
                if not _HER_ANNOUNCE_QUEUE:
                    return
                item = _HER_ANNOUNCE_QUEUE.pop(0)
            _her_show_announcement(item)
        except Exception:  # noqa: BLE001
            pass
        finally:
            TURN_LOCK.release()


def _her_announce(text: str, speak: bool = True) -> str:
    """后台任务/进程结束时排队告知；当前回合结束后追加显示并语音播报。"""
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:500]
    if not text or not _UI_ACTIVE.get("on"):
        return ""
    with _HER_ANNOUNCE_LOCK:
        _HER_ANNOUNCE_QUEUE.append({"text": text, "speak": bool(speak)})
    _her_flush_announcements()
    return text


def _her_playback_timeout_for(reply_chars: int = 0) -> float:
    """按回复字数计算播放等待超时秒数；长回复留足朗读时间。"""
    raw = os.environ.get("HER_PLAYBACK_DONE_TIMEOUT")
    if raw is None:
        base = _HER_PLAYBACK_TIMEOUT
    else:
        try:
            base = float(raw)
        except (TypeError, ValueError):
            base = _HER_PLAYBACK_TIMEOUT
    if base <= 0:
        return 0.0
    try:
        chars = max(0, int(reply_chars or 0))
    except (TypeError, ValueError):
        chars = 0
    timeout = base + chars * _HER_PLAYBACK_TIMEOUT_PER_CHAR
    return min(_HER_PLAYBACK_TIMEOUT_MAX, timeout)


def _her_schedule_playback_timeout(reply_chars: int = 0) -> None:
    """前端一直不发 playback_done 时，超时后仍刷新排队的后台告知。"""
    global _HER_PLAYBACK_GEN
    _HER_PLAYBACK_GEN += 1
    gen = _HER_PLAYBACK_GEN
    timeout = _her_playback_timeout_for(reply_chars)
    if timeout <= 0:
        return

    def _wait() -> None:
        time.sleep(timeout)
        if _HER_PLAYBACK_GEN == gen and _HER_PLAYBACK_PENDING:
            try:
                log_event("playback_done_timeout", timeout=timeout,
                          reply_chars=int(reply_chars or 0))
            except Exception:  # noqa: BLE001
                pass
            _her_playback_done()

    threading.Thread(target=_wait, name="her-playback-timeout",
                     daemon=True).start()


def _release_turn(flush: bool = True, flush_announcements: bool | None = None,
                  defer: bool = False, defer_flush: bool = False,
                  defer_announcement: bool = False,
                  defer_announcements: bool = False,
                  reply_chars: int = 0, **_kw) -> None:
    """结束当前回合：回到 idle，释放锁，再按需补播排队的后台告知。

    文字/浏览器回合的回复音频由前端播放，补播需等前端播完后再触发，
    因此这些回合传入 defer/flush=False，不在服务器回合结束时补播。
    """
    if flush_announcements is not None:
        flush = bool(flush_announcements)
    if defer or defer_flush or defer_announcement or defer_announcements:
        flush = False
    ui_set("idle")
    TURN_LOCK.release()
    if flush:
        _her_flush_announcements()
    else:
        # 保持排队，等前端音频播完后通过 /os1/local/playback_done 触发
        global _HER_PLAYBACK_PENDING
        _HER_PLAYBACK_PENDING = True
        _her_schedule_playback_timeout(reply_chars)


def _her_playback_done() -> None:
    """前端本轮回复音频播完后调用：刷新排队的后台告知。"""
    global _HER_PLAYBACK_PENDING, _HER_PLAYBACK_GEN
    _HER_PLAYBACK_GEN += 1
    _HER_PLAYBACK_PENDING = False
    _her_flush_announcements()


# 兼容可能的命名
_her_flush_after_playback = _her_playback_done
_her_playback_finished = _her_playback_done
playback_done = _her_playback_done
flush_announcements_after_playback = _her_playback_done


def _her_bg_status_from_result(result: str) -> tuple[str, str]:
    lines = str(result or "").strip().splitlines()
    first = lines[0] if lines else ""
    if first.startswith("任务完成"):
        return "done", "桌面任务完成"
    if first.startswith("任务暂停") or first.startswith("任务待确认"):
        return "paused", "桌面任务待处理"
    if first.startswith("任务已停止"):
        return "stopped", "桌面任务已停止"
    return "failed", "桌面任务未完成"


def _her_local_notify(text: str = "") -> str:
    text = str(text or "").strip()
    if not text:
        return "FAIL 通知内容为空"
    exe = shutil.which("notify-send")
    if not exe:
        return "FAIL 本机没有 notify-send"
    try:
        out = subprocess.run([exe, "her desktop", text[:200]],
                             capture_output=True, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return f"FAIL 本地通知失败：{type(exc).__name__}: {exc}"
    if out.returncode != 0:
        err = (out.stderr or b"").decode("utf-8", "replace")[-200:]
        return f"FAIL 本地通知失败：{err}"
    return f"已发送本地通知：{text[:80]}"


def _her_bg_notify(text: str) -> str:
    local = _her_local_notify(text)
    if not str(local).startswith("FAIL"):
        return local
    remote = t_her_computer_notify(text)
    if not str(remote).startswith("FAIL"):
        return remote
    return f"通知失败：{str(local)[:100]} | {str(remote)[:100]}"


def _her_bg_worker(job_id: str, goal: str, max_steps: int) -> None:
    _HER_TASK_LOCAL.job_id = job_id
    try:
        try:
            result = t_her_computer_task(goal, max_steps)
        except Exception as exc:  # noqa: BLE001
            result = f"任务异常：{type(exc).__name__}: {exc}"
    finally:
        _HER_TASK_LOCAL.job_id = ""
    text = str(result or "")
    status, label = _her_bg_status_from_result(text)
    finished = time.strftime("%Y-%m-%d %H:%M:%S")
    now = time.time()
    with _HER_BG_TASK_LOCK:
        job = _HER_BG_TASKS.get(job_id)
        if job is not None:
            try:
                elapsed_ms = max(0, int(round(
                    (now - float(job.get("started_ts") or now)) * 1000)))
            except (TypeError, ValueError):
                elapsed_ms = 0
            job.update({"status": status, "result": text,
                        "finished_at": finished, "elapsed_ms": elapsed_ms})
    try:
        notify_result = _her_bg_notify(f"{label}：{goal[:80]}")
    except Exception as exc:  # noqa: BLE001
        notify_result = f"FAIL 通知异常：{type(exc).__name__}: {exc}"
    try:
        her_desktop_activity(label, f"{job_id} {goal[:80]}", status=status)
    except Exception:  # noqa: BLE001
        pass
    with _HER_BG_TASK_LOCK:
        job = _HER_BG_TASKS.get(job_id)
        if job is not None:
            job["notify_result"] = str(notify_result)[:200]
    summary = " ".join(text.split())[:300]
    announce = f"{label}：{goal[:80]}"
    if summary:
        announce += f"。{summary}"
    try:
        _her_announce(announce)
    except Exception:  # noqa: BLE001
        pass


def t_her_computer_task_start(goal: str, max_steps: int = 8,
                              idempotency_key: str = "") -> str:
    goal = str(goal or "").strip()
    if not goal:
        return "需要任务目标 goal"
    if not _her_permission_allowed("task"):
        return "FAIL 权限不足：缺少 task 范围"
    try:
        max_steps = max(1, min(int(max_steps), 20))
    except (TypeError, ValueError):
        max_steps = 8
    key = str(idempotency_key or "").strip()
    global _HER_BG_JOB_SEQ
    with _HER_BG_TASK_LOCK:
        if key:
            for job in _HER_BG_TASKS.values():
                if str(job.get("idempotency_key") or "") == key:
                    return (f"已存在后台桌面任务 {job['id']}（幂等）："
                            f"{job.get('goal', '')[:80]}")
        running_jobs = [j for j in _HER_BG_TASKS.values()
                        if j.get("status") in ("running", "cancelling")]
        if len(running_jobs) >= _HER_BG_MAX_CONCURRENCY:
            job = running_jobs[-1]
            return (f"已有后台桌面任务正在运行：{job['id']}"
                    f"（{job.get('goal', '')[:80]}）。"
                    "请等待完成或调用 her_computer_task_status 查询")
        _HER_BG_JOB_SEQ += 1
        job_id = f"desk-{int(time.time() * 1000)}-{_HER_BG_JOB_SEQ}"
        _HER_BG_TASKS[job_id] = {
            "id": job_id,
            "goal": goal[:300],
            "max_steps": max_steps,
            "status": "running",
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_ts": time.time(),
            "elapsed_ms": 0,
            "finished_at": "",
            "result": "",
            "notify_result": "",
            "idempotency_key": key,
        }
        if len(_HER_BG_TASKS) > 20:
            for old_id, old in list(_HER_BG_TASKS.items()):
                if old.get("status") != "running" and old_id != job_id:
                    _HER_BG_TASKS.pop(old_id, None)
                    break
    thread = threading.Thread(target=_her_bg_worker,
                              args=(job_id, goal, max_steps), daemon=True)
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001
        with _HER_BG_TASK_LOCK:
            _HER_BG_TASKS.pop(job_id, None)
        return f"FAIL 启动后台任务失败：{type(exc).__name__}: {exc}"
    return f"已启动后台桌面任务 {job_id}：{goal[:120]}"


def t_her_computer_task_status(job_id: str = "") -> str:
    if not _her_permission_allowed("task"):
        return "FAIL 权限不足：缺少 task 范围"
    key = str(job_id or "").strip()
    with _HER_BG_TASK_LOCK:
        if key:
            job = _HER_BG_TASKS.get(key)
            if job is None:
                return f"未找到后台桌面任务：{key}"
            job = dict(job)
        else:
            if not _HER_BG_TASKS:
                return "暂无后台桌面任务"
            jobs = list(_HER_BG_TASKS.values())
            running = [j for j in jobs if j.get("status") == "running"]
            job = dict(running[-1] if running else jobs[-1])
    label = _HER_BG_STATUS_LABEL.get(str(job.get("status")),
                                    str(job.get("status")))
    elapsed_ms = job.get("elapsed_ms") or 0
    if job.get("status") == "running":
        try:
            elapsed_ms = max(0, int(round(
                (time.time() - float(job.get("started_ts") or time.time()))
                * 1000)))
        except (TypeError, ValueError):
            elapsed_ms = 0
    lines = [
        f"任务ID：{job.get('id', '')}",
        f"状态：{label}",
        f"目标：{job.get('goal', '')}",
        f"步数上限：{job.get('max_steps', '')}",
        f"开始时间：{job.get('started_at', '')}",
        f"耗时：{_her_format_ms(elapsed_ms)}",
    ]
    if job.get("finished_at"):
        lines.append(f"结束时间：{job.get('finished_at')}")
    if job.get("notify_result"):
        lines.append(f"完成通知：{str(job.get('notify_result'))[:200]}")
    if job.get("result"):
        lines.append("结果：" + str(job.get("result")).replace("\n", " | ")[:800])
    return "\n".join(lines)


def t_her_computer_task_cancel(job_id: str = "") -> str:
    """请求取消一个运行中的后台桌面任务；底层复用急停标志。"""
    if not _her_permission_allowed("task"):
        return "FAIL 权限不足：缺少 task 范围"
    key = str(job_id or "").strip()
    with _HER_BG_TASK_LOCK:
        if key:
            job = _HER_BG_TASKS.get(key)
        else:
            running = [j for j in _HER_BG_TASKS.values()
                       if j.get("status") == "running"]
            job = running[-1] if running else None
        if job is None:
            return (f"未找到后台桌面任务：{key}" if key
                    else "暂无运行中的后台桌面任务")
        if job.get("status") not in ("running", "cancelling"):
            return (f"后台桌面任务未在运行：{job['id']}"
                    f"（状态：{job.get('status')}）")
        job["cancel_requested"] = True
        job["status"] = "cancelling"
        job_id = str(job["id"])
    return (f"已请求取消后台桌面任务 {job_id}；"
            "任务将在当前步骤结束后停止")


def t_her_computer_observe() -> str:
    """MCP/WebSocket 接口：捕获当前桌面并返回截图/标注路径。"""
    if not _her_permission_allowed("observe"):
        return "FAIL 权限不足：缺少 observe 范围"
    path, err = _her_computer_capture()
    if err:
        return f"FAIL {err}"
    try:
        view = _her_computer_annotate(path) or path
    except Exception:  # noqa: BLE001
        view = path
    return f"截图：{path}\n标注：{view}"


def _her_permission_allowed(scope: str) -> bool:
    with _HER_PERMISSION_LOCK:
        return str(scope or "").strip().lower() in _HER_PERMISSION_SCOPES


def t_her_computer_permission_scopes(scopes=None, *, action=None,
                                     profile=None, audit: bool = False,
                                     limit: int = 20) -> str:
    """按 action 执行权限操作：get/set/profile/audit。"""
    act = str(action or "").strip().lower()
    if not act:
        return "FAIL 需要显式 action（get/set/profile/audit）"
    if act in ("get", "status", "list"):
        with _HER_PERMISSION_LOCK:
            current = sorted(_HER_PERMISSION_SCOPES)
        return ("当前权限范围："
                + ", ".join(current) or "（无）")

    if act == "audit":
        try:
            n = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            n = 20
        items = _HER_PERMISSION_AUDIT[-n:]
        if not items:
            return "无权限范围变更记录"
        lines = []
        for entry in items:
            scopes_text = ", ".join(entry.get("scopes") or [])
            lines.append(f"{entry.get('time', '')}：{scopes_text}")
        return "\n".join(lines)

    if act == "profile":
        profile_name = str(profile or "").strip().lower() if profile is not None else ""
        if not profile_name:
            with _HER_PERMISSION_LOCK:
                current = sorted(_HER_PERMISSION_SCOPES)
            lines = ["权限配置："]
            for key, vals in _HER_PERMISSION_PROFILES.items():
                lines.append(f"- {key}：{', '.join(vals)}")
            lines.append("当前：" + ", ".join(current))
            return "\n".join(lines)
        if profile_name not in _HER_PERMISSION_PROFILES:
            return ("FAIL 未知权限配置：" + profile_name
                    + "（可选：" + ", ".join(_HER_PERMISSION_PROFILES) + "）")
        scopes = list(_HER_PERMISSION_PROFILES[profile_name])
        applied_profile = profile_name
    else:
        applied_profile = ""

    if scopes is None or (isinstance(scopes, str) and not str(scopes).strip()):
        # set 无 scopes 时，若为 profile 已设置 scopes；否则返回当前。
        if applied_profile:
            pass
        else:
            with _HER_PERMISSION_LOCK:
                current = sorted(_HER_PERMISSION_SCOPES)
            return ("当前权限范围："
                    + ", ".join(current) or "（无）")

    if isinstance(scopes, str):
        items = [x.strip().lower()
                 for x in scopes.replace(",", " ").split()]
    elif isinstance(scopes, (list, tuple, set)):
        items = [str(x).strip().lower() for x in scopes]
    else:
        return "FAIL scopes 必须是字符串或列表"
    valid = set(_HER_PERMISSION_SCOPE_LABELS)
    bad = [x for x in items if x not in valid]
    if bad:
        return f"FAIL 无效权限范围：{', '.join(bad)}"

    with _HER_PERMISSION_LOCK:
        if "system" not in _HER_PERMISSION_SCOPES and "system" not in items:
            return "FAIL 权限不足：缺少 system 范围"
    with _HER_PERMISSION_LOCK:
        _HER_PERMISSION_SCOPES.clear()
        _HER_PERMISSION_SCOPES.update(items)
        current = sorted(_HER_PERMISSION_SCOPES)
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scopes": current,
    }
    _HER_PERMISSION_AUDIT.append(entry)
    del _HER_PERMISSION_AUDIT[:-50]
    _her_permission_scopes_save(current)
    result = "已设置权限范围：" + ", ".join(current)
    if applied_profile:
        return f"已应用权限配置 {applied_profile}：{result}"
    return result

_HER_PERMISSION_PROFILES = {
    "readonly": ["observe"],
    "operator": ["observe", "act", "task", "file"],
    "admin": ["observe", "act", "task", "file", "system"],
}



def t_her_computer_act(action=None) -> str:
    """MCP/WebSocket 接口：执行单个桌面动作（JSON 或 dict）。"""
    if isinstance(action, str):
        try:
            action = json.loads(action or "{}")
        except json.JSONDecodeError:
            return "FAIL action 必须是 JSON 对象"
    if not isinstance(action, dict):
        return "FAIL action 必须是对象"
    act = str(action.get("action") or "").strip().lower()
    if not act:
        return "FAIL action 缺少 action 字段"
    scope = "observe" if act in ("windows", "ui") else "act"
    if not _her_permission_allowed(scope):
        return f"FAIL 权限不足：缺少 {scope} 范围"
    handlers = {
        "click": lambda a: t_her_computer_click(
            x=a.get("x"), y=a.get("y"),
            button=a.get("button", 1), clicks=a.get("clicks", 1)),
        "type": lambda a: t_her_computer_type(text=str(a.get("text") or "")),
        "key": lambda a: t_her_computer_key(key=str(a.get("key") or "")),
        "open": lambda a: t_her_computer_open(app=str(a.get("app") or "xterm")),
        "browser": lambda a: t_her_computer_open_browser(
            url=str(a.get("url") or a.get("text") or "")),
        "fetch": lambda a: t_her_computer_web_fetch(
            url=str(a.get("url") or a.get("text") or "")),
        "point": lambda a: t_her_computer_point(x=a.get("x"), y=a.get("y")),
        "notify": lambda a: t_her_computer_notify(text=str(a.get("text") or "")),
        "windows": lambda a: t_her_computer_windows(),
        "ui": lambda a: t_her_computer_ui(window=str(a.get("window") or "")),
        "scroll": lambda a: t_her_computer_scroll(
            direction=str(a.get("direction") or "down"),
            amount=a.get("amount", 3),
            x=a.get("x"), y=a.get("y")),
        "drag": lambda a: t_her_computer_drag(
            x1=a.get("x1", a.get("x")),
            y1=a.get("y1", a.get("y")),
            x2=a.get("x2"), y2=a.get("y2"),
            button=a.get("button", 1)),
        "rollback": lambda a: t_her_computer_rollback(),
    }
    if act in ("wait", "sleep"):
        try:
            seconds = max(0.2, min(float(action.get("seconds") or 1), 5))
        except (TypeError, ValueError):
            seconds = 1
        time.sleep(seconds)
        return f"已等待 {seconds:g} 秒"
    handler = handlers.get(act)
    if handler is None:
        return f"FAIL 不支持的动作：{act}"
    return handler(action)


def t_her_computer_instant_command(command=None, cmd=None, script=None,
                                   timeout=30) -> str:
    """即时执行一条已通过安全校验的命令，不走完整桌面任务循环。"""
    value = command if command is not None else (cmd if cmd is not None else script)
    command_text = str(value or "").strip()
    if not command_text:
        return "需要命令 command"
    if not _her_permission_allowed("task"):
        return "FAIL 权限不足：缺少 task 范围"
    bad = _her_task_command_ok(command_text)
    if bad:
        return f"FAIL 命令未通过安全校验：{bad}"
    risk = _her_task_command_risk(command_text)
    if risk:
        return f"FAIL 命令需要确认，不能即时执行：{risk}"
    try:
        timeout_value = max(1, min(int(timeout), 120))
    except (TypeError, ValueError):
        timeout_value = 30
    try:
        out = _her_desktop_ssh(command_text + "\n", timeout=timeout_value)
    except subprocess.TimeoutExpired:
        her_desktop_activity("即时命令", command_text[:120], status="timeout")
        return f"命令超时（{timeout_value} 秒）：{command_text}"
    except Exception as exc:  # noqa: BLE001
        her_desktop_activity("即时命令", command_text[:120], status="error")
        return f"FAIL 命令执行失败：{type(exc).__name__}: {str(exc)[:160]}"
    text = ((out.stdout or b"") + (out.stderr or b""))
    text = text.decode("utf-8", "replace").strip()
    status = "done" if out.returncode == 0 else "failed"
    her_desktop_activity("即时命令", command_text[:120], status=status)
    if not text:
        text = "(无输出)"
    if out.returncode != 0:
        return (f"命令失败 rc={out.returncode}：{command_text}\n"
                f"{text[-1000:]}")
    return f"命令完成 rc=0：{command_text}\n{text[-1000:]}"



def t_ask_local(prompt: str) -> str:
    body = json.dumps({"model": "dr-tulu2-4b",
                       "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": 512, "temperature": 0.3}).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8082/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return (json.load(r)["choices"][0]["message"].get("content") or "")[:2000]


MCP_SCRIPT = os.path.join(os.path.dirname(HERE), "local_mcp_server.py")
MCP_ROOT = os.path.join(RUN_DIR, "mcp")
MCP_SERVERS_FILE = os.path.join(RUN_DIR, "mcp_servers.json")
MCP_PROTOCOL = "2025-06-18"
_MCP_SERVERS: dict = {}      # id -> {id, kind, target, argv?, tools, registered}
_MCP_LOADED = False
_PENDING_MCP: dict | None = None   # 待确认的 {target, name}


def _mcp_stdio_exchange(argv: list, method: str, params: dict | None = None,
                        timeout: float = 120, cwd: str | None = None) -> dict:
    """开一个 stdio MCP 会话，握手后发一条请求，拿结果就关。"""
    box: dict = {}

    def work():
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                bufsize=1, cwd=cwd, env=env)
        except OSError as exc:
            box["err"] = RuntimeError(f"启动命令失败：{exc}")
            return
        box["proc"] = proc

        def send(obj):
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv(want_id):
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == want_id:
                    return msg

        try:
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": _mcp_init_params()})
            recv(1)
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": method,
                  "params": params or {}})
            box["msg"] = recv(2)
        except Exception as exc:  # noqa: BLE001
            box["err"] = exc
        finally:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if "msg" in box and box["msg"]:
        return box["msg"]
    proc = box.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    if "err" in box:
        raise box["err"]
    raise RuntimeError("MCP 调用超时" if t.is_alive() else "MCP 没有返回")


def _mcp_init_params() -> dict:
    return {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "lingxi-voice", "version": "1.0"}}


def _mcp_local_exchange(method: str, params: dict | None = None,
                        timeout: float = 120) -> dict:
    """跟本机 local_mcp_server.py 说话。"""
    if not os.path.isfile(MCP_SCRIPT):
        raise RuntimeError(f"找不到 MCP 服务：{MCP_SCRIPT}")
    return _mcp_stdio_exchange(
        [sys.executable, MCP_SCRIPT, "--root", MCP_ROOT], method, params,
        timeout, cwd=os.path.dirname(MCP_SCRIPT))


def _mcp_session(method: str, params: dict | None = None,
                 timeout: float = 120) -> dict:
    """兼容旧调用：默认走本机 MCP 服务。"""
    return _mcp_local_exchange(method, params, timeout)


def _mcp_parse_body(raw: str, msg_id) -> dict | None:
    """MCP 可能回 JSON，也可能回 SSE（data: {...}）；取 id 对得上的那条。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            obj = next((o for o in obj if o.get("id") == msg_id), obj[0] if obj else None)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
    for chunk in lines:
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(obj, dict) and (obj.get("id") == msg_id
                                      or obj.get("result") or obj.get("error")):
            return obj
    return None


def _mcp_http_post(url: str, payload: dict, session_id: str | None,
                   timeout: float,
                   extra_headers: dict | None = None) -> tuple[dict | None, str | None]:
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream",
               "User-Agent": "lingxi-voice/1.0"}
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        sid = r.headers.get("Mcp-Session-Id") or session_id
        raw = r.read().decode("utf-8", "replace")
    return _mcp_parse_body(raw, payload.get("id")), sid


def _mcp_http_exchange(url: str, method: str, params: dict | None = None,
                       timeout: float = 120,
                       extra_headers: dict | None = None) -> dict:
    """对流式 HTTP MCP：initialize → initialized 通知 → 一条请求。"""
    obj, sid = _mcp_http_post(url, {"jsonrpc": "2.0", "id": 1,
                                   "method": "initialize",
                                   "params": _mcp_init_params()}, None, timeout,
                              extra_headers)
    if obj is None:
        raise RuntimeError("MCP 没有回应 initialize")
    if obj.get("error"):
        raise RuntimeError("MCP initialize 失败："
                           + json.dumps(obj["error"], ensure_ascii=False)[:120])
    try:
        _mcp_http_post(url, {"jsonrpc": "2.0",
                             "method": "notifications/initialized"}, sid, timeout,
                       extra_headers)
    except urllib.error.HTTPError:
        pass
    obj, _ = _mcp_http_post(url, {"jsonrpc": "2.0", "id": 2, "method": method,
                                 "params": params or {}}, sid, timeout,
                            extra_headers)
    if obj is None:
        raise RuntimeError("MCP 没有返回结果")
    return obj


def _mcp_exchange(server: dict, method: str, params: dict | None = None,
                  timeout: float = 120) -> dict:
    """按登记的方式（http / stdio）发一条 MCP 请求。"""
    if server.get("kind") == "http":
        return _mcp_http_exchange(server["target"], method, params, timeout,
                                  server.get("headers"))
    argv = server.get("argv")
    if not argv:
        raise RuntimeError("这个 MCP 没有启动命令")
    cwd = server.get("cwd") or None
    return _mcp_stdio_exchange(argv, method, params, timeout, cwd)


def _mcp_result_text(msg: dict) -> str:
    """把 tools/call 的返回变成一句人话。"""
    if msg.get("error"):
        return "MCP 返回错误：" + json.dumps(msg["error"], ensure_ascii=False)[:200]
    result = msg.get("result") or {}
    parts = [c.get("text", "") for c in (result.get("content") or [])
             if isinstance(c, dict)]
    text = "\n".join(p for p in parts if p)
    return text[:3000] or "（MCP 没有返回文本）"


def _mcp_slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return s[:24] or "mcp"


def _make_mcp_runner(server: dict, tool_name: str):
    def run(**kwargs) -> str:
        return _mcp_call_tool(server, tool_name, kwargs)
    run.__name__ = "mcp_" + tool_name
    return run


def _mcp_call_tool(server: dict, tool_name: str, args: dict,
                   timeout: float = 300) -> str:
    try:
        msg = _mcp_exchange(server, "tools/call",
                            {"name": tool_name, "arguments": args or {}}, timeout)
    except Exception as exc:  # noqa: BLE001
        return f"MCP 调用失败：{type(exc).__name__}: {str(exc)[:120]}"
    return _mcp_result_text(msg)


def _drop_mcp_server(sid: str) -> None:
    """取消一个服务注册过的工具（重连时先清旧的，不留重复）。"""
    srv = _MCP_SERVERS.pop(sid, None)
    if not srv:
        return
    for name in srv.get("registered") or []:
        TOOL_RUNNERS.pop(name, None)


def _register_mcp_tools(server: dict, tools: list) -> list[str]:
    """把 MCP 工具并进 TOOLS / TOOL_RUNNERS，返回登记后的工具名。"""
    sid = server["id"]
    # 重名检测覆盖已注册的执行器（TOOLS 单入口化后不再含 MCP 工具名）
    taken = ({t["function"]["name"] for t in TOOLS} | set(TOOL_RUNNERS))
    names = []
    for t in tools:
        raw = str(t.get("name") or "").strip()
        if not raw:
            continue
        fname = raw if raw not in taken else f"mcp_{sid}_{raw}"
        schema = t.get("inputSchema") or t.get("input_schema") or {}
        if not isinstance(schema, dict):
            schema = {}
        desc = str(t.get("description") or "").split("\n")[0][:80]
        # 工具通过 call_tool 统一暴露，不直接加入 TOOLS，避免数量超限
        TOOL_RUNNERS[fname] = _make_mcp_runner(server, raw)
        taken.add(fname)
        names.append(fname)
    return names


def _save_mcp_servers() -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(MCP_SERVERS_FILE, "w", encoding="utf-8") as fh:
        json.dump(list(_MCP_SERVERS.values()), fh, ensure_ascii=False, indent=1)


def load_mcp_servers() -> None:
    """把上次接上的 MCP 工具登记回来；不连服务器，调用时才连。"""
    if not os.path.isfile(MCP_SERVERS_FILE):
        return
    try:
        with open(MCP_SERVERS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    for server in data if isinstance(data, list) else []:
        sid = str((server or {}).get("id") or "")
        if not sid or sid in _MCP_SERVERS or not server.get("tools"):
            continue
        _MCP_SERVERS[sid] = server
        server["registered"] = _register_mcp_tools(server, server["tools"])


def ensure_mcp_servers() -> None:
    """每轮对话前调一次：首次把存着的 MCP 工具载回来。"""
    global _MCP_LOADED
    if _MCP_LOADED:
        return
    _MCP_LOADED = True
    load_mcp_servers()


def t_mcp_connect(target: str, name: str = "") -> str:
    """先不连：把地址记下来，问一句“确认”再连。"""
    global _PENDING_MCP
    raw = str(target or "").strip().strip('"').strip("'")
    if not raw:
        return "请给一个 MCP 地址（http://…）或启动命令，例如 python C:/x/server.py"
    low = raw.lower()
    if low.startswith("ssh ") or " ssh " in low or low.startswith("ssh-"):
        return ("这看起来是 SSH 命令，不是 MCP 服务。"
                "要执行 SSH/Shell 命令请用 run_command，不要用 mcp_connect。")
    _PENDING_MCP = {"target": raw, "name": str(name or "").strip()}
    return (f"已记下这个 MCP：{raw}\n"
            "要连上并读取它的工具吗？说“确认”我就连，说“取消”就放弃。")


def _mcp_connect_now(target: str, name: str = "") -> str:
    """真正去连一个 MCP（由 mcp_confirm 调用）。"""
    raw = str(target or "").strip().strip('"').strip("'")
    if not raw:
        return "请给一个 MCP 地址（http://…）或启动命令，例如 python C:/x/server.py"
    server: dict = {"kind": "http" if raw.lower().startswith(
        ("http://", "https://")) else "stdio", "target": raw}
    if server["kind"] == "http":
        base = urllib.parse.urlparse(raw).netloc or "http"
    else:
        try:
            # posix=False：保留 Windows 路径里的反斜杠（C:\\Python\\python.exe）
            server["argv"] = [p.strip('"').strip("'") for p in
                              shlex.split(raw, posix=False)]
        except ValueError as exc:
            return f"启动命令解析失败：{exc}"
        if not server["argv"]:
            return "启动命令是空的"
        base = os.path.splitext(os.path.basename(server["argv"][0]))[0] or "stdio"
    sid = _mcp_slug(name or base)
    server["id"] = sid
    try:
        msg = _mcp_exchange(server, "tools/list", {}, 60)
    except Exception as exc:  # noqa: BLE001
        log_event("mcp_connect", target=raw[:120], ok=False,
                  error=f"{type(exc).__name__}: {str(exc)[:120]}")
        return f"MCP 连不上：{type(exc).__name__}: {str(exc)[:120]}"
    if msg.get("error"):
        return "MCP 返回错误：" + json.dumps(msg["error"], ensure_ascii=False)[:200]
    tools = (msg.get("result") or {}).get("tools") or []
    if not tools:
        return "连上了，但对方没有返回工具。"
    _drop_mcp_server(sid)
    server["tools"] = tools
    _MCP_SERVERS[sid] = server
    names = _register_mcp_tools(server, tools)
    server["registered"] = names
    _save_mcp_servers()
    log_event("mcp_connect", target=raw[:120], ok=True, server=sid,
              tools=len(tools))
    preview = "、".join(names[:8]) + ("…" if len(names) > 8 else "")
    return (f"已接上 MCP「{sid}」，共 {len(tools)} 个工具：{preview}。"
            "这些工具下一句就能用；已经存下，下次启动自动恢复。")


def t_mcp_confirm(action: str = "confirm") -> str:
    """确认或取消待接的 MCP。"""
    global _PENDING_MCP
    act = (action or "confirm").strip().lower()
    if act == "cancel":
        if _PENDING_MCP is None:
            return "没有待接的 MCP。"
        target = _PENDING_MCP["target"]
        _PENDING_MCP = None
        return f"已取消，不接「{target}」。"
    if _PENDING_MCP is None:
        return "没有待接的 MCP；先说要接哪个地址或命令。"
    target = _PENDING_MCP["target"]
    name = _PENDING_MCP["name"]
    _PENDING_MCP = None
    return _mcp_connect_now(target, name)


def t_mcp_servers(action: str = "list", name: str = "") -> str:
    """列出已接 MCP，或按名字删掉一个。"""
    act = (action or "list").strip().lower()
    if act == "delete":
        sid = str(name or "").strip()
        if not sid or sid not in _MCP_SERVERS:
            return f"没找到服务「{sid}」；先用 list 看有哪些。"
        _drop_mcp_server(sid)
        _save_mcp_servers()
        return f"已断开并删除「{sid}」及其工具。"
    if not _MCP_SERVERS:
        return "还没有接上任何 MCP 服务。"
    lines = [f"已接 {len(_MCP_SERVERS)} 个 MCP 服务："]
    for sid, srv in _MCP_SERVERS.items():
        n = len(srv.get("registered") or srv.get("tools") or [])
        lines.append(f"- {sid}：{n} 个工具，{srv.get('target', '')}")
    return "\n".join(lines)


def t_mcp_tools() -> str:
    try:
        ensure_mcp_servers()
    except Exception:  # noqa: BLE001
        pass
    if not _MCP_SERVERS:
        try:
            msg = _mcp_session("tools/list", {}, 40)
        except Exception as exc:  # noqa: BLE001
            return f"MCP 连不上：{type(exc).__name__}: {str(exc)[:120]}"
        tools = ((msg.get("result") or {}).get("tools") or [])
        if not tools:
            return "还没有接上任何 MCP 服务。"
        lines = [f"本机 MCP 共 {len(tools)} 个工具："]
        for t in tools:
            desc = str(t.get("description") or "").split("\n")[0][:50]
            lines.append(f"- {t.get('name')}：{desc}")
        return "\n".join(lines)
    total = sum(len(s.get("registered") or []) for s in _MCP_SERVERS.values())
    lines = [f"共 {len(_MCP_SERVERS)} 个 MCP 服务，{total} 个工具："]
    for sid, srv in _MCP_SERVERS.items():
        registered = srv.get("registered") or []
        raw_tools = srv.get("tools") or []
        lines.append(f"服务「{sid}」（{srv.get('target', '')}）共 {len(registered)} 个：")
        for i, fname in enumerate(registered):
            desc = ""
            if i < len(raw_tools):
                desc = str(raw_tools[i].get("description") or "").split("\n")[0][:50]
            lines.append(f"- {fname}：{desc}")
    return "\n".join(lines)


def t_mcp_call(tool: str, args: str = "") -> str:
    tool = str(tool or "").strip()
    raw = str(args or "").strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        return "参数不是合法 JSON，请用 {\"key\": \"value\"} 这种形式"
    if not isinstance(parsed, dict):
        return "参数必须是 JSON 对象"
    if tool in TOOL_RUNNERS:
        try:
            return TOOL_RUNNERS[tool](**parsed)
        except Exception as exc:  # noqa: BLE001
            return f"MCP 调用失败：{type(exc).__name__}: {str(exc)[:120]}"
    try:
        msg = _mcp_session("tools/call", {"name": tool, "arguments": parsed}, 300)
    except Exception as exc:  # noqa: BLE001
        return f"MCP 调用失败：{type(exc).__name__}: {str(exc)[:120]}"
    return _mcp_result_text(msg)


IMAGE_DIR = os.path.join(RUN_DIR, "ui", "images")
VISION_PROMPT = ("请阅读这张图片：如果是文档/表格，转成结构化 Markdown；"
                 "如果是截图，描述界面结构和文字；如果是照片，客观描述内容。")


def _cloud_vision_call(base: str, key: str, model: str, prompt: str,
                       b64: str, mime: str, timeout: float = 180) -> str:
    content = [{"type": "text", "text": prompt},
               {"type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"}}]
    body = {"model": model, "messages": [{"role": "user", "content": content}],
            "max_tokens": 4096, "temperature": 0}
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0",
                 "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text = msg.get("content") or ""
    if isinstance(text, list):
        text = "\n".join(str(p.get("text", "")) for p in text
                         if isinstance(p, dict))
    if not str(text).strip():
        rd = msg.get("reasoning_details") or msg.get("reasoning") or ""
        if isinstance(rd, list):
            text = "\n".join(str(p.get("text", "")) for p in rd
                             if isinstance(p, dict))
            if not str(text).strip():
                text = "\n".join(str(p) for p in rd)
        elif isinstance(rd, dict):
            text = rd.get("text") or rd.get("content") or str(rd)
        else:
            text = str(rd)
    return str(text).strip()


OMNI_REALTIME_MODEL = "qwen3.8-omni-flash-realtime"
OMNI_REALTIME_URL = ("wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model="
                     + OMNI_REALTIME_MODEL)


def _bailian_key() -> str:
    key = os.environ.get("BAILIAN_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(os.path.join(RUN_DIR, "bailian_key.txt"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _resolve_xauthority() -> str:
    """运行时解析 X authority 文件路径，避免重启后 /tmp/serverauth.* 变化导致失效。

    优先使用 Xorg 当前使用的 -auth 文件（重启后路径会变化），
    ~/.Xauthority 可能过期，仅作最后回退。"""
    # 1. Xorg 进程命令行 -auth 参数（最可靠）
    try:
        import subprocess as _sp
        out = _sp.run(["pgrep", "-a", "Xorg"], capture_output=True,
                      text=True, timeout=5)
        for line in (out.stdout or "").splitlines():
            parts = line.split()
            if "-auth" in parts:
                idx = parts.index("-auth")
                if idx + 1 < len(parts) and os.path.isfile(parts[idx + 1]):
                    return parts[idx + 1]
    except Exception:  # noqa: BLE001
        pass
    # 2. 最新的 /tmp/serverauth.*
    try:
        import glob as _g
        cands = [p for p in _g.glob("/tmp/serverauth.*")
                 if os.path.isfile(p)]
        if cands:
            cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            return cands[0]
    except Exception:  # noqa: BLE001
        pass
    # 3. ~/.Xauthority 回退
    xa = os.path.join(os.path.expanduser("~"), ".Xauthority")
    if os.path.isfile(xa) and os.path.getsize(xa) > 0:
        return xa
    return os.environ.get("XAUTHORITY", "")


def describe_screen_context() -> str:
    """截图当前屏幕，用 AIHUBMIX qwen3-vl-plus 生成简洁描述，注入对话上下文。

    失败时返回空字符串，不阻塞对话。"""
    try:
        import sys as _sys
        if _sys.platform != "win32":
            os.environ.setdefault("DISPLAY", ":0")
            # 运行时解析 X authority 文件（重启后 /tmp/serverauth.* 会变化）
            _xa = _resolve_xauthority()
            if _xa:
                os.environ["XAUTHORITY"] = _xa
        from PIL import ImageGrab  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return ""
    base = os.environ.get("AIHUBMIX_BASE_URL", "").strip()
    key = os.environ.get("AIHUBMIX_API_KEY", "").strip()
    if not base or not key:
        return ""
    try:
        import sys as _sys
        if _sys.platform != "win32":
            # Linux：PIL.ImageGrab 在 X11 下常返回黑屏，改用 scrot
            import subprocess as _sp
            import tempfile as _tf
            tmp = _tf.mktemp(suffix=".png")
            try:
                _sp.run(["scrot", "-z", tmp], check=True,
                        env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0"),
                             "XAUTHORITY": os.environ.get("XAUTHORITY", "")},
                        timeout=10)
                with open(tmp, "rb") as fh:
                    raw = fh.read()
            finally:
                try: os.remove(tmp)
                except OSError: pass
            jpg = _jpeg_under(raw, 190 * 1024)
        else:
            im = ImageGrab.grab()
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=70)
            jpg = _jpeg_under(buf.getvalue(), 190 * 1024)
    except Exception:  # noqa: BLE001
        return ""
    b64 = base64.b64encode(jpg).decode()
    prompt = ("请用中文简洁描述当前屏幕画面：正在显示什么应用/窗口、主要文字或内容、"
              "用户可能在做什么。不超过 80 字。")
    vlm_model = os.environ.get("SCREEN_VLM_MODEL", "qwen3-vl-plus").strip() or "qwen3-vl-plus"
    try:
        text = _cloud_vision_call(base, key, vlm_model, prompt, b64,
                                  "image/jpeg", timeout=30)
    except Exception:  # noqa: BLE001
        return ""
    text = (text or "").strip()
    if len(text) > 200:
        text = text[:200]
    return text


def _jpeg_under(src, limit: int = 190 * 1024) -> bytes:
    """转成 JPEG 字节并压到 limit 以内（百炼实时图像上限 256KB base64）。"""
    from PIL import Image
    im = Image.open(src) if isinstance(src, str) else Image.open(io.BytesIO(src))
    im = im.convert("RGB")
    if max(im.size) > 1080:
        im.thumbnail((1080, 1080))
    for _ in range(12):
        for q in (85, 70, 55, 40, 30):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=True)
            if buf.tell() <= limit:
                return buf.getvalue()
        w, h = im.size
        im = im.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))))
    raise RuntimeError("图片压缩后仍超过 190KB")


async def _omni_ws_ask(jpegs: list, prompt: str, timeout: float) -> str:
    """走实时协议发图：input_image_buffer.append（先用一小段静音占位）。"""
    import aiohttp
    key = _bailian_key()
    silence = base64.b64encode(b"\x00\x00" * 1600).decode()
    text: list[str] = []
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(
                OMNI_REALTIME_URL,
                headers={"Authorization": f"Bearer {key}"}, timeout=30) as ws:
            await ws.send_json({
                "type": "session.update",
                "session": {
                    "modalities": ["text"],
                    "instructions": "你是灵犀看图助手，用中文简洁回答。",
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": None}})
            await ws.send_json({"type": "input_audio_buffer.append",
                                "audio": silence})
            for jpg in jpegs:
                await ws.send_json({"type": "input_image_buffer.append",
                                    "image": base64.b64encode(jpg).decode()})
            await ws.send_json({"type": "input_audio_buffer.commit"})
            await ws.send_json({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": prompt}]}})
            await ws.send_json({"type": "response.create"})
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("omni 实时看图超时")
                msg = await asyncio.wait_for(ws.receive(), timeout=left)
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise RuntimeError("omni 实时连接已关闭")
                ev = json.loads(msg.data)
                typ = ev.get("type", "")
                if typ.endswith("text.delta") or typ.endswith("audio_transcript.delta"):
                    text.append(ev.get("delta") or "")
                elif typ in ("error", "session.error"):
                    err = ev.get("error") or {}
                    raise RuntimeError(str(err.get("message") or "")[:200]
                                       or "omni 返回错误")
                elif typ == "response.done":
                    break
    out = "".join(text).strip()
    if not out:
        raise RuntimeError("omni 返回空结果")
    return out


def _omni_realtime_vision(jpegs: list, prompt: str, timeout: float = 240) -> str:
    """同步入口：新线程里跑 asyncio，避免和已有事件循环冲突。"""
    box: dict = {}

    def work() -> None:
        try:
            box["ok"] = asyncio.run(_omni_ws_ask(jpegs, prompt, timeout))
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout + 15)
    if th.is_alive():
        raise TimeoutError("omni 实时看图超时")
    if "err" in box:
        raise box["err"]
    return box.get("ok") or ""


def t_read_image(path: str, prompt: str = "") -> str:
    path = str(path or "").strip().strip('"')
    if not os.path.isfile(path):
        return f"图片不存在：{path}"
    ext = os.path.splitext(path)[1].lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".bmp": "image/bmp",
            ".gif": "image/gif"}.get(ext)
    if not mime:
        return f"不支持的图片格式：{ext}"
    with open(path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    question = str(prompt or "").strip() or VISION_PROMPT
    errors = []
    if _bailian_key():
        try:
            text = _omni_realtime_vision([_jpeg_under(path)], question)
            if text:
                return text[:4000]
            errors.append("omni-realtime: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"omni-realtime: {type(exc).__name__} {str(exc)[:80]}")
    for label, burl, kurl, model in (
            ("gemini", "GEMINI_BASE_URL", "GEMINI_API_KEY",
             "gemini-3-flash-preview"),
            ("qwen3-vl", "AIHUBMIX_BASE_URL", "AIHUBMIX_API_KEY",
             "qwen3-vl-plus")):
        base = os.environ.get(burl, "")
        key = os.environ.get(kurl, "")
        if not base or not key:
            continue
        try:
            text = _cloud_vision_call(base, key, model, question, b64, mime)
            if text:
                return text[:4000]
            errors.append(f"{label}: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {type(exc).__name__} {str(exc)[:80]}")
    return "读图失败：" + ("；".join(errors) or "未配置云端视觉模型")


def _cloud_vision_multi(base: str, key: str, model: str, prompt: str,
                       images: list, timeout: float = 300) -> str:
    """多图视觉调用。images: list of (b64, mime)。"""
    content = [{"type": "text", "text": prompt}]
    for b64, mime in images:
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"}})
    body = {"model": model, "messages": [{"role": "user", "content": content}],
            "max_tokens": 4096, "temperature": 0}
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0",
                 "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text = msg.get("content") or ""
    if isinstance(text, list):
        text = "\n".join(str(p.get("text", "")) for p in text
                         if isinstance(p, dict))
    return str(text).strip()


def _ffmpeg_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    cand = f"C:/pinokio/bin/miniforge/Library/bin/{name}.exe"
    if os.path.isfile(cand):
        return cand
    return name


def _extract_video_frames(path: str, n: int, outdir: str) -> list:
    """按每秒 1 帧抽帧，最多 n 张。"""
    subprocess.run(
        [_ffmpeg_bin("ffmpeg"), "-v", "error", "-i", path,
         "-vf", "fps=1,scale='min(896,iw)':-2", "-frames:v", str(n),
         "-q:v", "4", "-y", os.path.join(outdir, "frame_%02d.jpg")],
        capture_output=True)
    frames = sorted(os.path.join(outdir, f) for f in os.listdir(outdir)
                    if f.startswith("frame_") and f.endswith(".jpg"))
    if not frames:  # 不到 1 秒的短视频：取开头一帧
        out = os.path.join(outdir, "frame_01.jpg")
        subprocess.run(
            [_ffmpeg_bin("ffmpeg"), "-v", "error", "-ss", "0", "-i", path,
             "-frames:v", "1", "-vf", "scale='min(896,iw)':-2", "-y", out],
            capture_output=True)
        frames = [out] if os.path.exists(out) else []
    return frames


def t_read_video(path: str, prompt: str = "", frames: int = 6) -> str:
    path = str(path or "").strip().strip('"')
    if not os.path.isfile(path):
        return f"视频不存在：{path}"
    n = max(1, min(int(frames or 6), 30))
    question = str(prompt or "").strip() or ("这些图片是同一段视频每秒一帧的抽帧，"
                                            "按时间顺序排列。请描述视频内容、"
                                            "主要画面与变化，必要时给出时间线。")
    with tempfile.TemporaryDirectory() as td:
        frame_paths = _extract_video_frames(path, n, td)
        if not frame_paths:
            return "抽帧失败：无法读取视频或 ffmpeg 不可用"
        raw_frames = []
        for fp in frame_paths:
            raw_frames.append(_jpeg_under(fp))
        images = [(base64.b64encode(jpg).decode(), "image/jpeg")
                  for jpg in raw_frames]
    errors = []
    if _bailian_key():
        try:
            text = _omni_realtime_vision(raw_frames, question)
            if text:
                return text[:4000]
            errors.append("omni-realtime: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"omni-realtime: {type(exc).__name__} {str(exc)[:80]}")
    for label, burl, kurl, model in (
            ("gemini", "GEMINI_BASE_URL", "GEMINI_API_KEY",
             "gemini-3-flash-preview"),
            ("qwen3-vl", "AIHUBMIX_BASE_URL", "AIHUBMIX_API_KEY",
             "qwen3-vl-plus")):
        base = os.environ.get(burl, "")
        key = os.environ.get(kurl, "")
        if not base or not key:
            continue
        try:
            text = _cloud_vision_multi(base, key, model, question, images)
            if text:
                return text[:4000]
            errors.append(f"{label}: 空结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {type(exc).__name__} {str(exc)[:80]}")
    return "读视频失败：" + ("；".join(errors) or "未配置云端视觉模型")


def t_image_generate(prompt: str, style: str = "") -> str:
    prompt = str(prompt or "").strip()
    if not prompt:
        return "缺少图片描述"
    if style:
        prompt += f"，风格：{style}"
    base = os.environ.get("AIHUBMIX_BASE_URL", "")
    key = os.environ.get("AIHUBMIX_API_KEY", "")
    if not base or not key:
        return "未配置 AIHUBMIX_API_KEY"
    body = {"model": "gemini-2.5-flash-image",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1024, "temperature": 0}
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.load(resp)
    except Exception as exc:  # noqa: BLE001
        return f"生成图片失败：{str(exc)[:160]}"
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    for part in msg.get("multi_mod_content") or []:
        inline = (part or {}).get("inline_data") or {}
        raw = inline.get("data")
        mime = inline.get("mime_type") or "image/png"
        if raw:
            os.makedirs(IMAGE_DIR, exist_ok=True)
            ext = ".jpg" if "jpeg" in mime or "jpg" in mime else ".png"
            out = os.path.join(IMAGE_DIR, f"gen_{int(time.time())}{ext}")
            with open(out, "wb") as fh:
                fh.write(base64.b64decode(raw))
            return f"图片已生成：{out}"
    return f"生成图片失败：返回里没有图片（{str(msg.get('content'))[:120]}）"


def t_mail_refresh(limit: int = 20) -> str:
    if PRIVATE["on"]:
        return "不留痕模式：没有拉取或写入邮件。"
    try:
        count = refresh_inbox_mail(limit)
    except Exception as exc:  # noqa: BLE001
        return f"刷新邮箱失败：{str(exc)[:160]}"
    return f"已刷新 AgentMail 收件箱，共 {count} 封邮件"


def t_mail_send(to: str, subject: str, text: str) -> str:
    recipients = [x.strip() for x in str(to).replace(";", ",").split(",")
                  if x.strip()]
    if not recipients:
        return "缺少收件人地址"
    return prepare_mail_send(recipients, subject, text)


def t_mail_reply(number: int, text: str) -> str:
    items = load_inbox()
    try:
        number = int(number)
    except (TypeError, ValueError):
        return "需要提供收件箱编号"
    target = next((m for m in items if m.get("number") == number), None)
    if not target:
        return f"收件箱里没有第 {number} 封"
    item_id = str(target.get("id") or "")
    if not item_id.startswith("agentmail_"):
        return "这条不是 AgentMail 邮件，无法回复"
    return prepare_mail_reply(target, text)


def agentmail_agenda(days: int = 7) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    now = datetime.now(timezone.utc)
    before = now + timedelta(days=max(1, min(int(days), 90)))
    query = urllib.parse.urlencode({
        "after": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "before": before.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": 50,
    })
    return _agentmail_request("GET", f"/{ib}/calendar/agenda?{query}")


def agentmail_create_event(title: str, start: str, end: str,
                           description: str = "", location: str = "",
                           all_day: bool = False) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    body = {"title": title, "start": start, "end": end,
            "timezone": "Asia/Shanghai"}
    if description:
        body["description"] = description
    if location:
        body["location"] = location
    if all_day:
        body["all_day"] = True
    return _agentmail_request("POST", f"/{ib}/calendar/events", body)


def agentmail_delete_event(event_id: str) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    eid = urllib.parse.quote(event_id, safe="")
    return _agentmail_request("DELETE", f"/{ib}/calendar/events/{eid}")


def load_caldav() -> dict:
    cfg = _load_json(CALDAV_FILE, None)
    if not isinstance(cfg, dict) or not cfg.get("url"):
        raise RuntimeError("未配置 CalDAV（runs/voice/ui/caldav.json）")
    return cfg


def _caldav_request(cfg: dict, method: str, url: str | None = None,
                    body=None, headers=None, timeout=25):
    target = url or cfg["url"]
    token = base64.b64encode(
        f"{cfg.get('username', '')}:{cfg.get('password', '')}".encode()).decode()
    h = {"Authorization": "Basic " + token,
         "User-Agent": "lingxi-caldav/1.0"}
    if headers:
        h.update(headers)
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(target, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def _ical_time(value: str, tz):
    v = (value or "").strip()
    try:
        if v.endswith("Z"):
            return (datetime.strptime(v, "%Y%m%dT%H%M%SZ")
                    .replace(tzinfo=timezone.utc).astimezone(tz))
        if "T" in v:
            return datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=tz)
        return datetime.strptime(v[:8], "%Y%m%d").replace(tzinfo=tz)
    except ValueError:
        return None


def _parse_caldav_events(xml_text: str, tz) -> list[dict]:
    events = []
    for block in re.findall(r"<(?:D:)?response>(.*?)</(?:D:)?response>",
                            xml_text, re.S):
        href_m = re.search(r"<(?:D:)?href>(.*?)</(?:D:)?href>", block, re.S)
        href = href_m.group(1) if href_m else ""
        data_m = re.search(
            r"<(?:C:)?calendar-data>(.*?)</(?:C:)?calendar-data>", block, re.S)
        if not data_m:
            continue
        raw = html.unescape(data_m.group(1)).replace("\r\n", "\n")
        raw = re.sub(r"\n[ \t]", "", raw)
        fields = {}
        for line in raw.splitlines():
            if line.startswith(("SUMMARY", "LOCATION", "DESCRIPTION", "UID")):
                key, _, val = line.partition(":")
                fields[key.split(";")[0].upper()] = val
            elif line.startswith("DTSTART"):
                fields["DTSTART"] = line.rsplit(":", 1)[-1]
            elif line.startswith("DTEND"):
                fields["DTEND"] = line.rsplit(":", 1)[-1]
        start = _ical_time(fields.get("DTSTART", ""), tz)
        if not start:
            continue
        end = _ical_time(fields.get("DTEND", ""), tz)
        events.append({
            "href": href, "uid": fields.get("UID", ""),
            "title": fields.get("SUMMARY", "(无标题)"),
            "location": fields.get("LOCATION", ""),
            "description": fields.get("DESCRIPTION", ""),
            "start": start, "end": end,
            "start_text": start.strftime("%m-%d %H:%M"),
        })
    events.sort(key=lambda e: e["start"])
    return events


def caldav_agenda(days: int = 7) -> list:
    cfg = load_caldav()
    tz = timezone(timedelta(hours=8))
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=max(1, min(int(days), 90)))
    body = (
        '<?xml version="1.0"?>'
        '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        '<D:prop><D:getetag/><C:calendar-data/></D:prop>'
        '<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">'
        f'<C:time-range start="{now.strftime("%Y%m%dT%H%M%SZ")}" '
        f'end="{end.strftime("%Y%m%dT%H%M%SZ")}"/>'
        '</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>')
    _, text = _caldav_request(
        cfg, "REPORT", body=body,
        headers={"Depth": "1",
                 "Content-Type": "application/xml; charset=utf-8"})
    return _parse_caldav_events(text, tz)


def caldav_create(title: str, start: str, end: str,
                  description: str = "", location: str = "") -> dict:
    cfg = load_caldav()
    tz = timezone(timedelta(hours=8))
    local_start = datetime.strptime(start.strip(), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz)
    local_end = datetime.strptime(end.strip(), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz)
    uid = f"lingxi-{int(time.time())}@local"

    def ics_time(dt):
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def esc(value):
        return (str(value).replace("\\", "\\\\").replace("\n", "\\n")
                .replace(",", "\\,").replace(";", "\\;"))

    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//lingxi//caldav//EN",
        "BEGIN:VEVENT", f"UID:{uid}",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{ics_time(local_start)}", f"DTEND:{ics_time(local_end)}",
        f"SUMMARY:{esc(title)}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{esc(description)}")
    if location:
        lines.append(f"LOCATION:{esc(location)}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    url = cfg["url"].rstrip("/") + "/" + urllib.parse.quote(uid, safe="@") + ".ics"
    _caldav_request(cfg, "PUT", url, "\r\n".join(lines) + "\r\n",
                    {"Content-Type": "text/calendar; charset=utf-8"})
    return {"uid": uid, "href": url, "start": start, "end": end}


def caldav_delete(href: str) -> None:
    cfg = load_caldav()
    if href.startswith("http"):
        url = href
    else:
        parsed = urllib.parse.urlparse(cfg["url"])
        url = f"{parsed.scheme}://{parsed.netloc}/{href.lstrip('/')}"
    _caldav_request(cfg, "DELETE", url)


def t_caldav_agenda(days: int = 7) -> str:
    try:
        events = caldav_agenda(days)
    except Exception as exc:  # noqa: BLE001
        return f"查询 CalDAV 日程失败：{str(exc)[:160]}"
    if not events:
        lines = [f"未来 {days} 天没有日程"]
        text = lines[0]
    else:
        lines = []
        for e in events[:10]:
            line = f"{e['start_text']} · {e['title']}"
            if e.get("location"):
                line += f" · {e['location']}"
            lines.append(line)
        text = f"未来 {days} 天有 {len(events)} 项日程：" + "；".join(lines)
    try:
        set_note_canvas(f"未来 {days} 天日程", lines)
    except Exception:  # noqa: BLE001
        pass
    return text


# ---------------------------------------------------------------- 高风险动作复核
def local_brain_ready(timeout: float = 1.5) -> bool:
    """离线脑是否在线：断网时本地 llama-server 必须绑在本机回环上。"""
    root = os.environ.get("OFFLINE_BASE",
                          "http://127.0.0.1:8082/v1").rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    try:
        with urllib.request.urlopen(root + "/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _review_endpoint() -> tuple[str, str]:
    base = os.environ.get("OFFLINE_BASE" if OFFLINE["on"] else "REVIEW_BASE",
                          "http://127.0.0.1:8082/v1").rstrip("/")
    model = os.environ.get("OFFLINE_MODEL" if OFFLINE["on"] else "REVIEW_MODEL",
                           "dr-tulu2-4b")
    return base, model


def _parse_iso(value: str):
    text = str(value or "").strip().replace("/", "-")
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _llm_cross_check(kind: str, lines: list[str]) -> dict | None:
    """本地脑第二意见：默认关闭（4B 复核噪声大），ACTION_REVIEW_LLM=1 才启用。"""
    if os.environ.get("ACTION_REVIEW_LLM", "").lower() not in ("1", "true", "on"):
        return None
    if OFFLINE["on"] or not local_brain_ready(timeout=0.8):
        return None
    base, model = _review_endpoint()
    prompt = ("你是操作复核员。下面是助手准备执行的高风险动作，请判断有没有明显问题"
              "（收件人/主题/时间/对象矛盾、信息缺失、可能误操作）。"
              "只输出 JSON：{\"ok\":true/false,\"concern\":\"一句话\"}\n动作："
              + "；".join(str(x)[:120] for x in lines[:6]))
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": 120, "temperature": 0}).encode()
    req = urllib.request.Request(base + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            content = json.load(r)["choices"][0]["message"].get("content") or ""
    except Exception:  # noqa: BLE001  复核失败不阻塞主流程
        return None
    data = None
    m = re.search(r"\{.*\}", content, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
        except ValueError:
            data = None
    if not isinstance(data, dict):
        return None
    return {"ok": bool(data.get("ok", True)),
            "concern": str(data.get("concern") or "")[:80]}


def review_action(kind: str, lines: list[str], facts: dict | None = None) -> dict:
    """规则复核 + 在线时的本地脑第二意见；不通过就不执行。"""
    facts = facts or {}
    issues: list[str] = []
    if kind in ("mail_send", "mail_reply"):
        if kind == "mail_send":
            to = facts.get("to") or []
            if not to:
                issues.append("没有收件人")
            bad = [x for x in to
                   if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", str(x))]
            if bad:
                issues.append("收件人格式可疑：" + "、".join(bad[:3]))
        if not str(facts.get("subject") or "").strip():
            issues.append("主题为空")
        body = str(facts.get("text") or "").strip()
        if len(body) < 2:
            issues.append("正文过短")
        if "附件" in body:
            issues.append("正文提到附件，但当前不能发附件")
    elif kind == "event_create":
        start = _parse_iso(facts.get("start"))
        end = _parse_iso(facts.get("end"))
        if start is None or end is None:
            issues.append("时间格式看不懂")
        else:
            if end <= start:
                issues.append("结束时间不晚于开始时间")
            if start < datetime.now() - timedelta(minutes=5):
                issues.append("开始时间已经过去")
        if not str(facts.get("title") or "").strip():
            issues.append("日程标题为空")
    elif kind == "event_delete":
        if not (facts.get("href") or facts.get("event_id")):
            issues.append("没有指定要删除的日程")
    source = "rules"
    warning = ""
    if not issues:
        llm = _llm_cross_check(kind, lines)
        if llm is not None:
            source = "llm"
            if not llm["ok"]:
                # 本地脑的第二意见只作提醒，不单独阻断动作
                warning = llm["concern"] or "复核有疑问"
    log_event("action_review", action_kind=kind, ok=not issues,
              issues=issues[:3], warning=warning, source=source)
    return {"ok": not issues, "issues": issues, "warning": warning,
            "source": source}


def _review_line(review: dict) -> str:
    if review.get("issues"):
        return "复核：注意——" + "；".join(review["issues"][:2])
    if review.get("warning"):
        return "复核：提醒——" + str(review["warning"])[:60]
    return "复核：通过"


def t_caldav_create(title: str, start: str, end: str,
                    description: str = "", location: str = "") -> str:
    review = review_action("event_create",
                           [f"标题：{title}", f"开始：{start}", f"结束：{end}"],
                           {"title": title, "start": start, "end": end})
    if not review["ok"]:
        return f"没创建日程：{_review_line(review)}。请确认时间后再试"
    try:
        result = caldav_create(title, start, end, description, location)
    except Exception as exc:  # noqa: BLE001
        return f"创建 CalDAV 日程失败：{str(exc)[:160]}"
    return (f"已创建日程：{start} · {title}"
            f"（uid={result.get('uid', '')}；{_review_line(review)}）")


def t_caldav_delete(href: str) -> str:
    if not href:
        return "需要提供日程的 href（可先查询日程获取）"
    review = review_action("event_delete", [f"删除：{href}"], {"href": href})
    if not review["ok"]:
        return f"没删除：{_review_line(review)}"
    try:
        caldav_delete(href)
    except Exception as exc:  # noqa: BLE001
        return f"删除 CalDAV 日程失败：{str(exc)[:160]}"
    return "已删除该日程"


def set_note_canvas(title: str, lines: list[str]) -> dict:
    canvas = {
        "title": title[:80], "subtitle": "", "createdAt": time.time(),
        "cards": [{
            "kind": "ReadbackConfirmCard",
            "id": f"note_{int(time.time())}",
            "stakes": "shared",
            "title": title[:80],
            "summaryLines": [str(x)[:200] for x in lines[:12]],
            "confirmAction": {"label": "刷新日程",
                              "speakablePhrase": "刷新日程",
                              "tone": "primary"},
            "cancelAction": {"label": "回到对话",
                             "speakablePhrase": "回到对话"},
        }],
    }
    _save_json(CANVAS_FILE, canvas)
    return canvas


def _event_line(event: dict) -> str:
    start = str(event.get("start") or "")
    title = str(event.get("title") or "(无标题)")
    loc = str(event.get("location") or "")
    status = str(event.get("status") or "")
    line = f"{start} · {title}"
    if loc:
        line += f" · {loc}"
    if status and status != "confirmed":
        line += f"（{status}）"
    return line


def t_calendar_agenda(days: int = 7) -> str:
    try:
        data = agentmail_agenda(days)
    except Exception as exc:  # noqa: BLE001
        return f"查询日程失败：{str(exc)[:160]}"
    events = data.get("events") or []
    if not events:
        lines = [f"未来 {days} 天没有日程"]
        text = lines[0]
    else:
        lines = [_event_line(e) for e in events[:10]]
        text = f"未来 {days} 天有 {len(events)} 项日程：" + "；".join(lines)
    try:
        set_note_canvas(f"未来 {days} 天日程", lines)
    except Exception:  # noqa: BLE001
        pass
    return text


def t_calendar_create(title: str, start: str, end: str,
                      description: str = "", location: str = "",
                      all_day: bool = False) -> str:
    review = review_action("event_create",
                           [f"标题：{title}", f"开始：{start}", f"结束：{end}"],
                           {"title": title, "start": start, "end": end})
    if not review["ok"]:
        return f"没创建日程：{_review_line(review)}。请确认时间后再试"
    try:
        result = agentmail_create_event(title, start, end, description,
                                        location, all_day)
    except Exception as exc:  # noqa: BLE001
        return f"创建日程失败：{str(exc)[:160]}"
    event = result.get("event") or {}
    event_id = str(event.get("event_id") or "")
    return (f"已创建日程：{start} · {title}"
            + (f"（id={event_id}）" if event_id else "")
            + f"（{_review_line(review)}）")


def t_calendar_delete(event_id: str) -> str:
    review = review_action("event_delete", [f"删除：{event_id}"],
                           {"event_id": event_id})
    if not review["ok"]:
        return f"没删除：{_review_line(review)}"
    try:
        agentmail_delete_event(event_id)
    except Exception as exc:  # noqa: BLE001
        return f"删除日程失败：{str(exc)[:160]}"
    return f"已删除日程 {event_id}"


# 恢复被误删的辩论函数（从旧字节码模块兜底）
try:
    import importlib.machinery as _im, importlib.util as _iu, os as _os
    _old_pyc = _os.path.join(_os.path.dirname(os.path.abspath(__file__)),
                             "__pycache__", "voice_orchestrator.cpython-313.pyc")
    if _os.path.isfile(_old_pyc):
        _loader = _im.SourcelessFileLoader("voice_orchestrator_old", _old_pyc)
        _spec = _iu.spec_from_loader("voice_orchestrator_old", _loader)
        _old_mod = _iu.module_from_spec(_spec)
        _loader.exec_module(_old_mod)
        for _name in dir(_old_mod):
            if _name not in globals() and not _name.startswith("__"):
                try:
                    globals()[_name] = getattr(_old_mod, _name)
                except Exception:
                    pass
except Exception:
    if "t_debate" not in globals():
        def t_debate(question):
            return "辩论功能暂不可用"
    if "run_debate" not in globals():
        def run_debate(brain, question):
            return "辩论功能暂不可用"


TOOL_ARG_ALIASES = {
    "computer_windows": {},
    "computer_screenshot": {"window": ["title", "app", "window_title"],
                            "grid": ["with_grid", "show_grid"]},
    "computer_click": {"window": ["title", "app", "window_title"],
                       "element": ["control", "button", "label"],
                       "cell": ["grid_cell"],
                       "clicks": ["count", "repeat", "double"],
                       "x": ["left"], "y": ["top"]},
    "computer_type": {"window": ["title", "app", "window_title"],
                      "element": ["control", "field"],
                      "text": ["content", "value"]},
    "computer_key": {"key": ["keys", "key_name", "按键"],
                     "window": ["title", "app", "window_title"],
                     "repeat": ["times", "count"]},
    "remember": {"summary": ["content", "text", "info", "message", "fact",
                             "value", "memory", "note"],
                 "detail": ["details", "description", "extra", "note_detail"],
                 "category": ["type", "kind", "class", "cat"]},
    "search_files": {"query": ["q", "text", "keyword", "name", "pattern",
                              "filename", "file"],
                     "limit": ["n", "count", "max", "max_results"]},
    "read_file": {"path": ["file", "file_path", "filename", "filepath", "p"],
                  "offset": ["start", "skip"],
                  "max_chars": ["limit", "max", "max_length", "chars"]},
    "run_command": {"command": ["cmd", "script", "bash", "line", "code",
                                "powershell", "shell"]},
    "recall_memory": {"query": ["q", "text", "keyword", "search"]},
    "inbox_add": {"sender": ["from", "source", "author"],
                  "subject": ["title"],
                  "snippet": ["text", "content", "body", "message", "note"],
                  "category": ["type", "kind"],
                  "vip": ["important"],
                  "keeper_score": ["score"]},
    "show_canvas": {"title": ["name", "heading"],
                    "subtitle": ["desc", "description"],
                    "items": ["options", "list", "cards", "data"]},
    "mail_send": {"to": ["recipient", "email", "address"],
                  "subject": ["title"],
                  "text": ["body", "content", "message"]},
    "mail_reply": {"to": ["recipient", "email", "address"],
                   "subject": ["title"],
                   "text": ["body", "content", "message"]},
    "open_url": {"url": ["link", "href", "address", "website", "uri"]},
    "write_file": {"path": ["file", "file_path", "filename", "filepath"],
                   "content": ["text", "body", "data"],
                   "append": ["mode", "append_mode"]},
    "arrange_windows": {"layout": ["mode", "arrangement"],
                        "windows": ["titles", "apps"],
                        "gap": ["spacing"]},
    "blackboard": {"text": ["content", "message"],
                   "shapes": ["drawings", "items"],
                   "duration": ["seconds", "timeout"],
                   "background": ["bg", "theme"]},
    "her_computer_arrange_windows": {"layout": ["mode", "arrangement"],
                                    "windows": ["titles", "apps"],
                                    "gap": ["spacing"]},
}


def _normalize_tool_args(tool_name: str, args: any) -> any:
    """把 LLM 常用的别名参数名映射到工具正式参数名，避免参数错误。"""
    if not isinstance(args, dict):
        return args
    aliases = TOOL_ARG_ALIASES.get(str(tool_name or "").strip(), {})
    out = dict(args)
    # 先按别名表映射
    for canonical, alt_names in aliases.items():
        if out.get(canonical) in (None, ""):
            for alt in alt_names:
                if alt in out and out.get(alt) not in (None, ""):
                    out[canonical] = out.pop(alt)
                    break
        else:
            # canonical 已存在时，仍移除别名键，避免多余 kwargs
            for alt in alt_names:
                out.pop(alt, None)
    # 通用：如果只剩一个别名键且工具只有一个正式参数，尽力映射
    return out


def _coerce_tool_args(tool_name: str, args: any) -> any:
    """在调用工具前，把字符串形式的数值/布尔别名强制转换为正确类型。"""
    if not isinstance(args, dict):
        return args
    runner = TOOL_RUNNERS.get(str(tool_name or "").strip())
    if runner is None:
        return args
    try:
        import inspect as _inspect
        sig = _inspect.signature(runner)
    except (TypeError, ValueError):
        return args
    out = dict(args)
    for pname, param in sig.parameters.items():
        if pname not in out:
            continue
        ann = param.annotation
        ann_name = ann if isinstance(ann, str) else getattr(ann, "__name__", str(ann))
        val = out[pname]
        if ann_name == "int" and isinstance(val, str):
            try:
                out[pname] = int(val.strip())
            except (TypeError, ValueError):
                pass
        elif ann_name == "float" and isinstance(val, str):
            try:
                out[pname] = float(val.strip())
            except (TypeError, ValueError):
                pass
        elif ann_name == "bool":
            if isinstance(val, str):
                out[pname] = val.strip().lower() in ("true", "1", "yes", "on")
            elif isinstance(val, int):
                out[pname] = bool(val)
    return out


def _prepare_tool_args(tool_name: str, args: any) -> any:
    """统一做别名映射与类型转换，简化工具调用前处理。"""
    args = _normalize_tool_args(tool_name, args)
    return _coerce_tool_args(tool_name, args)


def t_call_tool(name: str, args: any = None) -> str:
    """通过统一入口调用任意已注册工具，避免工具数量超限。"""
    tool_name = str(name or "").strip()
    if tool_name not in TOOL_RUNNERS:
        return f"未知工具: {tool_name}"
    if isinstance(args, str):
        raw = args.strip()
        try:
            args = json.loads(raw) if raw else {}
        except ValueError:
            return "args 不是合法 JSON"
    elif args is None:
        args = {}
    if not isinstance(args, dict):
        return "args 必须是 JSON 对象"
    args = _prepare_tool_args(tool_name, args)
    if MODE["name"] == "offline" and tool_name in CLOUD_TOOLS:
        return f"离线模式已开启，{tool_name} 需要联网，已跳过"
    try:
        return TOOL_RUNNERS[tool_name](**args)
    except Exception as exc:  # noqa: BLE001
        return (f"工具 {tool_name} 调用失败："
                f"{type(exc).__name__}: {str(exc)[:160]}")


TOOL_RUNNERS = {"call_tool": t_call_tool, "search_files": t_search_files, "read_file": t_read_file,
                "write_file": t_write_file,
                "assistant_skill_approve": t_assistant_skill_approve,
                "assistant_skill_reject": t_assistant_skill_reject,
                "assistant_skill_dedupe": t_assistant_skill_dedupe,
                "assistant_profile_update": t_assistant_profile_update,
                "run_command": t_run_command, "run_tests": t_run_tests, "vps_exec": t_vps_exec,
                "remember": t_remember, "recall_memory": t_recall_memory,
                "search_conversation": t_search_conversation,
                "inbox_add": t_inbox_add,
                "mail_refresh": t_mail_refresh,
                "mail_send": t_mail_send, "mail_reply": t_mail_reply,
                "calendar_agenda": t_calendar_agenda,
                "calendar_create": t_calendar_create,
                "calendar_delete": t_calendar_delete,
                "caldav_agenda": t_caldav_agenda,
                "caldav_create": t_caldav_create,
                "caldav_delete": t_caldav_delete,
                "show_canvas": t_show_canvas, "computer_open": t_computer_open,
                "web_search": t_web_search, "open_url": t_open_url,
                "computer_click": t_computer_click,
                "computer_key": t_computer_key,
                "arrange_windows": t_arrange_windows,
                "blackboard": t_blackboard,
                "computer_type": t_computer_type,
                "computer_ui": t_computer_ui,
                "computer_windows": t_computer_windows,
                "computer_screenshot": t_computer_screenshot,
                "computer_control": t_computer_control,
                "her_computer_screenshot": t_her_computer_screenshot,
                "her_computer_click": t_her_computer_click,
                "her_computer_arrange_windows": t_her_computer_arrange_windows,
                "her_computer_type": t_her_computer_type,
                "her_computer_key": t_her_computer_key,
                "her_computer_windows": t_her_computer_windows,
                "her_computer_ui": t_her_computer_ui,
                "her_computer_scroll": t_her_computer_scroll,
                "her_computer_drag": t_her_computer_drag,
                "her_computer_rollback": t_her_computer_rollback,
                "her_computer_open": t_her_computer_open,
                "her_computer_task": t_her_computer_task,
                "her_computer_memory_set": t_her_computer_memory_set,
                "her_computer_memory_get": t_her_computer_memory_get,
                "her_computer_memory_list": t_her_computer_memory_list,
                "her_computer_memory_delete": t_her_computer_memory_delete,
                "her_computer_stop": t_her_computer_stop,
                "her_computer_resume": t_her_computer_resume,
                "her_computer_status": t_her_computer_status,
                "her_computer_annotate": t_her_computer_annotate_tool,
                "her_computer_point": t_her_computer_point,
                "her_computer_notify": t_her_computer_notify,
                "her_computer_open_browser": t_her_computer_open_browser,
                "her_computer_web_fetch": t_her_computer_web_fetch,
                "her_computer_file_list": t_her_computer_file_list,
                "her_computer_file_read": t_her_computer_file_read,
                "her_computer_file_write": t_her_computer_file_write,
                "her_computer_handoff": t_her_computer_handoff,
                "her_computer_task_resume": t_her_computer_task_resume,
                "her_computer_confirm": t_her_computer_confirm,
                "her_computer_task_start": t_her_computer_task_start,
                "her_computer_task_status": t_her_computer_task_status,
                "her_computer_task_cancel": t_her_computer_task_cancel,
                "her_computer_replay": t_her_computer_replay,
                "her_computer_permission_scopes": t_her_computer_permission_scopes,
                "her_computer_observe": t_her_computer_observe,
                "her_computer_run_task": t_her_computer_task,
                "her_computer_command": t_her_computer_instant_command,
                "her_computer_instant_command": t_her_computer_instant_command,
                "her_computer_run_command": t_her_computer_instant_command,
                "her_computer_instant": t_her_computer_instant_command,
                "her_computer_act": t_her_computer_act,
                "read_webpage": t_read_webpage,
                "lightpanda_read": t_lightpanda_read,
                "lightpanda_form": t_lightpanda_form,
                "lightpanda_import_cookies": t_lightpanda_import_cookies,
                "file_replace": t_file_replace,
                "apply_patch": t_apply_patch,
                "edit_file": t_edit_file,
                "tree": t_tree,
                "copy_file": t_copy_file,
                "move_file": t_move_file,
                "diff_files": t_diff_files,
                "dir_size": t_dir_size,
                "chmod": t_chmod,
                "archive": t_archive,
                "http_request": t_http_request,
                "http_download": t_http_download,
                "path_policy": t_path_policy,
                "process_health": t_process_health,
                "service_status": t_service_status,
                "http_download": t_http_download,
                "pdf_text": t_pdf_text,
                "query_file": t_query_file,
                "sqlite_query": t_sqlite_query,
                "git_worktree": t_git_worktree,
                "network_check": t_network_check,
                "read_binary_file": t_read_binary_file,
                "write_binary_file": t_write_binary_file,
                "delete_file": t_delete_file,
                "list_files": t_list_files,
                "open_file": t_open_file,
                "code_search": t_code_search,
                "fetch_url": t_fetch_url,
                "start_process": t_start_process,
                "send_process_input": t_send_process_input,
                "process_stats": t_process_stats,
                "read_process": t_read_process,
                "stop_process": t_stop_process,
                "list_processes": t_list_processes,
                "git_status": t_git_status,
                "git_diff": t_git_diff,
                "git_log": t_git_log,
                "git_merge": t_git_merge,
                "git_commit": t_git_commit,
                "git_branch": t_git_branch,
                "git_checkout": t_git_checkout,
                "git_blame": t_git_blame,
                "git_show": t_git_show,
                "git_stash": t_git_stash,
                "git_revert": t_git_revert,
                "preview_file": t_preview_file,
                "write_html": t_write_html,
                "lingxi_rpc": t_lingxi_rpc,
                "read_image": t_read_image,
                "read_video": t_read_video,
                "image_generate": t_image_generate,
                "debate": t_debate,
                "mcp_tools": t_mcp_tools, "mcp_call": t_mcp_call,
                "mcp_connect": t_mcp_connect, "mcp_confirm": t_mcp_confirm,
                "mcp_servers": t_mcp_servers,
                "ask_local": t_ask_local}


# ---------------------------------------------------------------- TTS
PLAY = {"proc": None, "aux": None}
SPEECH_EPOCH = {"v": 0}


def interrupt_speech() -> str:
    """打断当前朗读：杀掉 ffplay / SAPI，关掉流式 TTS 连接。

    aux 可能是 bl 子进程（有 poll/kill），也可能是直连 SSE 的响应对象
    （有 close），两种都要能停。
    """
    stopped = False
    for key in ("proc", "aux"):
        proc = PLAY.get(key)
        if proc is None:
            continue
        if hasattr(proc, "poll"):
            if proc.poll() is not None:
                PLAY[key] = None
                continue
            try:
                proc.kill()
            except OSError:
                pass
            if hasattr(proc, "wait"):
                try:
                    proc.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    pass
        else:
            for name in ("close", "release"):
                fn = getattr(proc, name, None)
                if fn is None:
                    continue
                try:
                    fn()
                    break
                except Exception:  # noqa: BLE001
                    pass
        stopped = True
        PLAY[key] = None
    # 即使当前没有正在播放的进程，也要推进 epoch，取消 SentenceSpeaker
    # 队列里尚未朗读的句子，避免“点开始说话后仍继续乱说”。
    SPEECH_EPOCH["v"] += 1
    log_event("speech_interrupt")
    return "已停止朗读" if stopped else "当前没有在朗读"


class Speaker:
    """支持离线 SAPI、Edge 在线神经语音、Fish Audio(os1-her 同款云端音色)。"""

    def __init__(self, voice: str = "huihui", rate: str = "+0%", volume: int = 100):
        self.rate = rate or "+0%"
        self.volume = max(0, min(100, int(volume)))
        self._parse_voice(voice)

    def _parse_voice(self, voice: str) -> None:
        self.voice = (voice or "huihui").strip()
        if self.voice.startswith("fish:"):
            self.engine, self.voice_id = "fish", self.voice[5:]
        elif self.voice.startswith("bailian:"):
            self.engine = "bailian"
            self.voice_id = self.voice[8:] or "longanlingxi_v3.1"
        elif self.voice in BAILIAN_VOICES:
            self.engine, self.voice_id = "bailian", self.voice
        elif self.voice in EDGE_VOICES:
            self.engine, self.voice_id = "edge", EDGE_VOICES[self.voice]
        elif self.voice.lower().endswith("neural"):
            self.engine, self.voice_id = "edge", self.voice
        elif self.voice in SAPI_VOICES:
            self.engine, self.voice_id = "sapi", SAPI_VOICES[self.voice]
        elif self.voice in ("local", "espeak", "piper", "local-tts") or \
                self.voice.startswith(("local:", "espeak:", "piper:")):
            self.engine = "local"
            if ":" in self.voice:
                self.voice_id = self.voice.split(":", 1)[1].strip() or "auto"
            else:
                self.voice_id = self.voice
        else:
            self.engine, self.voice_id = "sapi", self.voice

    def set_voice(self, voice: str) -> None:
        """运行时切换音色（PTT / 浏览器 / 打字共用同一实例）。"""
        self._parse_voice(voice)

    def describe(self) -> str:
        return f"{self.engine}:{self.voice_id} rate={self.rate} vol={self.volume}"

    def say(self, text: str) -> None:
        if not text:
            return
        try:
            if self.engine == "edge":
                try:
                    self._edge(text)
                except Exception as exc:  # edge-tts 缺失/断网时不让助手“哑巴”
                    print(f"[TTS Edge 失败，回退 huihui] {str(exc)[-200:]}")
                    Speaker("huihui", self.rate, self.volume)._sapi(text)
            elif self.engine == "bailian":
                try:
                    self._bailian(text)
                except Exception as exc:  # 额度/网络失败时不让助手“哑巴”
                    print(f"[TTS 百炼失败，回退 Edge] {str(exc)[-200:]}")
                    try:
                        Speaker("xiaoxiao", self.rate, self.volume)._edge(text)
                    except Exception:
                        Speaker("huihui", self.rate, self.volume)._sapi(text)
            elif self.engine == "fish":
                self._fish(text)
            elif self.engine == "local":
                self._local(text)
            else:
                self._sapi(text)
        except Exception as exc:  # noqa: BLE001
            print(f"[TTS 失败:{self.engine}] {exc}")

    @staticmethod
    def _ffplay() -> str:
        return os.environ.get("HER_FFPLAY") or shutil.which("ffplay") or "ffplay"

    @classmethod
    def _play(cls, path: str) -> None:
        proc = subprocess.Popen([cls._ffplay(), "-nodisp", "-autoexit",
                                 "-loglevel", "quiet", path])
        PLAY["proc"] = proc
        try:
            proc.wait(timeout=180)
        finally:
            if PLAY["proc"] is proc:
                PLAY["proc"] = None

    def _sapi(self, text: str) -> None:
        import base64  # noqa: PLC0415
        try:
            rate_num = int(float(str(self.rate).replace("%", "")) / 10)
        except ValueError:
            rate_num = 0
        rate_num = max(-10, min(10, rate_num))
        # 文本走 UTF-8 临时文件：后台进程的 stdin 代码页不一定是 UTF-8，
        # 直接 ReadToEnd() 会拿到乱码，SAPI 就会“乱说”。
        os.makedirs(RUN_DIR, exist_ok=True)
        txt = os.path.join(
            RUN_DIR,
            f"tts_sapi_{os.getpid()}_{threading.get_ident()}_"
            f"{int(time.time() * 1000)}.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        ps = ("Add-Type -AssemblyName System.Speech;"
              "$v=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              "try{$v.SelectVoice($env:TTS_VOICE)}catch{};"
              "$v.Rate=[int]$env:TTS_RATE;$v.Volume=[int]$env:TTS_VOLUME;"
              "$v.Speak([IO.File]::ReadAllText($env:TTS_TEXT,"
              "[Text.Encoding]::UTF8))")
        encoded = base64.b64encode(ps.encode("utf-16-le")).decode()
        env = dict(os.environ, TTS_VOICE=self.voice_id, TTS_RATE=str(rate_num),
                   TTS_VOLUME=str(self.volume), TTS_TEXT=txt)
        try:
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-EncodedCommand", encoded],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            PLAY["proc"] = proc
            try:
                _, err = proc.communicate(timeout=120)
            finally:
                if PLAY["proc"] is proc:
                    PLAY["proc"] = None
            if proc.returncode != 0:
                raise RuntimeError((err or b"").decode("utf-8", "replace")[-300:])
        finally:
            try:
                os.remove(txt)
            except OSError:
                pass

    def _local(self, text: str) -> None:
        import shutil as _shutil  # noqa: PLC0415
        os.makedirs(RUN_DIR, exist_ok=True)
        wav = os.path.join(RUN_DIR, f"tts_local_{os.getpid()}_{threading.get_ident()}_{int(time.time()*1000)}.wav")
        txt = wav[:-4] + ".txt"
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            piper_bin = _shutil.which("piper")
            model = os.environ.get("PIPER_MODEL", "").strip()
            if piper_bin and model and os.path.isfile(model):
                with open(txt, "r", encoding="utf-8") as fin:
                    subprocess.run([piper_bin, "--model", model, "--output_file", wav],
                                   stdin=fin, capture_output=True, text=True, timeout=120)
            else:
                espeak = _shutil.which("espeak-ng") or "espeak-ng"
                subprocess.run([espeak, "-v", "zh", "-w", wav, text],
                               capture_output=True, text=True, timeout=120)
            if not os.path.exists(wav):
                raise RuntimeError("本地 TTS 未生成音频")
            self._play(wav)
        finally:
            for pth in (wav, txt):
                try:
                    os.remove(pth)
                except OSError:
                    pass

    def _edge_voice_id(self) -> str:
        """Edge 回退音色：非 Edge 音色（如百炼 ID）用默认晓晓。"""
        vid = str(self.voice_id or "")
        return vid if vid.lower().endswith("neural") else EDGE_VOICES["xiaoxiao"]

    _EDGE_PY_CACHE = {"py": ""}

    @classmethod
    def _edge_python(cls) -> str:
        """找能跑 edge_tts 的解释器：环境变量 → 当前 Python → 已知系统
        Python（venv 未装 edge-tts 时兜底），一次性探测并缓存。"""
        env = os.environ.get("EDGE_TTS_PYTHON", "").strip()
        if env:
            return env
        if cls._EDGE_PY_CACHE["py"]:
            return cls._EDGE_PY_CACHE["py"]
        cands = []
        if _edge_tts_available():
            cands.append(sys.executable)
        if os.name == "nt":
            for p in (r"C:\Program Files\Python312\python.exe",
                      r"C:\Program Files\Python313\python.exe",
                      r"C:\Program Files\Python311\python.exe"):
                if os.path.exists(p):
                    cands.append(p)
        if SYS_PY and os.path.exists(SYS_PY) and SYS_PY not in cands:
            cands.append(SYS_PY)
        if sys.executable not in cands:
            cands.append(sys.executable)
        for p in cands:
            try:
                r = subprocess.run([p, "-c", "import edge_tts"],
                                   capture_output=True, timeout=20)
                if r.returncode == 0:
                    cls._EDGE_PY_CACHE["py"] = p
                    return p
            except Exception:  # noqa: BLE001
                continue
        return sys.executable or "python3"

    def _edge_bytes(self, text: str) -> tuple[bytes, str]:
        """用 Edge 神经语音合成一段 MP3，返回 (音频字节, MIME)。"""
        os.makedirs(RUN_DIR, exist_ok=True)
        tmp = os.path.join(
            RUN_DIR,
            f"tts_edge_{os.getpid()}_{threading.get_ident()}_"
            f"{int(time.time() * 1000)}.mp3")
        txt = tmp[:-4] + ".txt"
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            out = subprocess.run(
                [self._edge_python(), "-m", "edge_tts",
                 "--voice", self._edge_voice_id(),
                 f"--rate={self.rate}", "--volume=+0%", "--file", txt,
                 "--write-media", tmp],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            if out.returncode != 0 or not os.path.exists(tmp):
                raise RuntimeError((out.stderr or out.stdout or "")[-300:])
            with open(tmp, "rb") as fh:
                return fh.read(), "audio/mpeg"
        finally:
            for p in (tmp, txt):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _edge(self, text: str) -> None:
        data, _mime = self._edge_bytes(text)
        tmp = os.path.join(RUN_DIR, "tts_edge.mp3")
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(data)
        try:
            self._play(tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _bailian(self, text: str) -> None:
        """优先直连百炼 SSE（首包约 1~2 秒），失败再退回 bl CLI。"""
        if self._bailian_stream(text):
            return
        self._bailian_file(text)

    def _bailian_params(self) -> dict:
        rate = 1.0
        try:
            rate = max(0.5, min(2.0,
                                1.0 + float(str(self.rate).replace("%", ""))
                                / 100.0))
        except ValueError:
            pass
        return {"voice": self.voice_id, "format": "pcm",
                "sample_rate": 24000, "rate": round(rate, 2),
                "volume": max(0, min(100, round(self.volume / 2)))}

    def _bailian_sse_events(self, text: str, timeout: tuple = (5, 60)):
        """POST 百炼 TTS SSE，逐块 yield 解码后的 24k PCM 字节。"""
        key = bailian_tts_key()
        if not key:
            raise RuntimeError("缺少百炼 TTS key")
        body = {"model": BAILIAN_MODEL,
                "input": {"text": text, **self._bailian_params()}}
        sess = _tts_session()
        resp = sess.post(
            BAILIAN_TTS_URL, json=body, stream=True, timeout=timeout,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json",
                     "X-DashScope-SSE": "enable",
                     "Accept": "text/event-stream",
                     "User-Agent": "Mozilla/5.0"})
        try:
            if resp.status_code != 200:
                detail = (resp.text or "")[:200]
                raise RuntimeError(f"tts HTTP {resp.status_code} {detail}")
            PLAY["aux"] = resp
            for raw in resp.iter_lines(decode_unicode=True):
                if not raw or not raw.startswith("data:"):
                    continue
                data = raw[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except ValueError:
                    continue
                out = ev.get("output") or {}
                aud = out.get("audio") or {}
                b64 = aud.get("data")
                if b64:
                    yield base64.b64decode(b64)
        finally:
            if PLAY.get("aux") is resp:
                PLAY["aux"] = None
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _bailian_direct_stream(self, text: str) -> bool:
        """直连百炼 SSE 边合成边播：PCM 直接喂 ffplay。"""
        t0 = time.time()
        player = None
        sent = 0
        try:
            player = subprocess.Popen(
                [self._ffplay(), "-nodisp", "-autoexit", "-loglevel", "quiet",
                 "-f", "s16le", "-ar", "24000", "-ch_layout", "mono",
                 "-"],
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            PLAY["proc"] = player
            for chunk in self._bailian_sse_events(text):
                if not chunk:
                    continue
                try:
                    player.stdin.write(chunk)
                    player.stdin.flush()
                except (BrokenPipeError, OSError):
                    break
                if sent == 0:
                    log_event("tts_first_audio",
                              elapsed_s=round(time.time() - t0, 2),
                              engine="bailian-sse")
                sent += len(chunk)
        except Exception as exc:  # noqa: BLE001
            if sent == 0:
                log_event("tts_direct_error", error=str(exc)[:160])
                print(f"[TTS 百炼直连失败，回退 bl] {str(exc)[:160]}")
        finally:
            if player is not None:
                try:
                    player.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    player.wait(timeout=180)
                except Exception:  # noqa: BLE001
                    player.kill()
                if PLAY["proc"] is player:
                    PLAY["proc"] = None
        if sent:
            log_event("tts_stream", chars=len(text), bytes=sent,
                      elapsed_s=round(time.time() - t0, 1),
                      engine="bailian-sse")
        return sent > 0

    def _bailian_stream(self, text: str) -> bool:
        """先试直连百炼 SSE，失败再用已登录的 bl CLI 流式合成。"""
        if self._bailian_direct_stream(text):
            return True
        return self._bailian_stream_bl(text)

    def _bailian_stream_bl(self, text: str) -> bool:
        """边合成边播（bl CLI 退路）：输出 24k 单声道 PCM 喂 ffplay。

        返回 False 表示没有送出任何音频，调用方可以退回整段合成。
        """
        os.makedirs(RUN_DIR, exist_ok=True)
        txt = os.path.join(RUN_DIR, "tts_bailian_stream.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        env = dict(os.environ, BAILIAN_CALLER_TYPE="agent",
                   BAILIAN_CALLER_NAME="trae", BAILIAN_SKILL_NAME="bailian-gen",
                   BAILIAN_SKILL_VERSION="2.7.2", NO_COLOR="1",
                   BL_NO_AUTO_UPDATE="1")
        rate = 1.0
        try:
            rate = max(0.5, min(2.0, 1.0 + float(str(self.rate).replace("%", "")) / 100.0))
        except ValueError:
            pass
        cmd = self._bl_cmd(["speech", "synthesize", "--text-file", txt,
                            "--model", BAILIAN_MODEL, "--voice", self.voice_id,
                            "--stream", "--format", "pcm",
                            "--sample-rate", "24000",
                            "--rate", f"{rate:.2f}",
                            "--volume", str(max(0, min(100, round(self.volume / 2))))])
        t0 = time.time()
        node = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env)
        player = None
        sent = 0
        try:
            player = subprocess.Popen(
                [self._ffplay(), "-nodisp", "-autoexit", "-loglevel", "quiet",
                 "-f", "s16le", "-ar", "24000", "-ch_layout", "mono",
                 "-"],
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            PLAY["proc"], PLAY["aux"] = player, node
            while True:
                chunk = node.stdout.read(8192)
                if not chunk:
                    break
                try:
                    player.stdin.write(chunk)
                    player.stdin.flush()
                except (BrokenPipeError, OSError):
                    break
                if sent == 0:
                    log_event("tts_first_audio", elapsed_s=round(time.time() - t0, 2))
                sent += len(chunk)
        finally:
            if player is not None:
                try:
                    player.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    player.wait(timeout=180)
                except Exception:  # noqa: BLE001
                    player.kill()
                if PLAY["proc"] is player:
                    PLAY["proc"] = None
            if node.poll() is None:
                node.kill()
            if PLAY["aux"] is node:
                PLAY["aux"] = None
            try:
                os.remove(txt)
            except OSError:
                pass
        if sent:
            log_event("tts_stream", chars=len(text), bytes=sent,
                      elapsed_s=round(time.time() - t0, 1))
        return sent > 0

    def _bailian_file(self, text: str) -> None:
        """整段合成再播放（流式不可用时的退路）。"""
        tmp = os.path.join(RUN_DIR, "tts_bailian.mp3")
        txt = os.path.join(RUN_DIR, "tts_bailian.txt")
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        env = dict(os.environ, BAILIAN_CALLER_TYPE="agent",
                   BAILIAN_CALLER_NAME="trae", BAILIAN_SKILL_NAME="bailian-gen",
                   BAILIAN_SKILL_VERSION="2.7.2", NO_COLOR="1",
                   BL_NO_AUTO_UPDATE="1")
        rate = 1.0
        try:
            rate = max(0.5, min(2.0, 1.0 + float(str(self.rate).replace("%", "")) / 100.0))
        except ValueError:
            pass
        cmd = self._bl_cmd(["speech", "synthesize", "--text-file", txt,
                            "--model", BAILIAN_MODEL, "--voice", self.voice_id,
                            "--format", "mp3", "--rate", f"{rate:.2f}",
                            "--volume", str(max(0, min(100, round(self.volume / 2)))),
                            "--out", tmp])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 timeout=120, env=env)
            if out.returncode != 0 or not os.path.exists(tmp):
                detail = (out.stderr or out.stdout or "")[-400:]
                raise RuntimeError(f"bl rc={out.returncode} {detail}")
            self._play(tmp)
        finally:
            for p in (tmp, txt):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def synth_bytes(self, text: str) -> tuple[bytes, str]:
        """只合成不播放，返回 (音频字节, MIME)，供浏览器远程播放。"""
        os.makedirs(RUN_DIR, exist_ok=True)
        if self.engine == "sapi":
            # 离线模式：SAPI 合成到 wav 给浏览器，断网时也能出声
            # 用唯一文件名，避免并发合成互相覆盖（固定名会 IOException）
            tmp = os.path.join(
                RUN_DIR,
                f"tts_remote_sapi_{os.getpid()}_{threading.get_ident()}_"
                f"{int(time.time() * 1000)}.wav")
            try:
                rate_num = int(float(str(self.rate).replace("%", "")) / 10)
            except ValueError:
                rate_num = 0
            rate_num = max(-10, min(10, rate_num))
            txt = os.path.join(
                RUN_DIR,
                f"tts_sapi_{os.getpid()}_{threading.get_ident()}_"
                f"{int(time.time() * 1000)}.txt")
            with open(txt, "w", encoding="utf-8") as fh:
                fh.write(text)
            ps = ("Add-Type -AssemblyName System.Speech;"
                  "$v=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                  "try{$v.SelectVoice($env:TTS_VOICE)}catch{};"
                  "$v.Rate=[int]$env:TTS_RATE;$v.Volume=[int]$env:TTS_VOLUME;"
                  "$v.SetOutputToWaveFile($env:TTS_OUT);"
                  "$v.Speak([IO.File]::ReadAllText($env:TTS_TEXT,"
                  "[Text.Encoding]::UTF8));$v.Dispose()")
            encoded = base64.b64encode(ps.encode("utf-16-le")).decode()
            env = dict(os.environ, TTS_VOICE=self.voice_id, TTS_RATE=str(rate_num),
                       TTS_VOLUME=str(self.volume), TTS_OUT=tmp, TTS_TEXT=txt)
            try:
                last_err = ""
                for attempt in range(2):  # 偶发文件占用时重试一次
                    out = subprocess.run(
                        ["powershell", "-NoProfile", "-EncodedCommand", encoded],
                        capture_output=True, timeout=120, env=env)
                    if out.returncode == 0 and os.path.exists(tmp):
                        with open(tmp, "rb") as fh:
                            data = fh.read()
                        log_event("tts_sapi", voice=self.voice_id,
                                  rate=self.rate, volume=self.volume,
                                  chars=len(text), bytes=len(data))
                        return data, "audio/wav"
                    last_err = str((out.stderr or b"")[-200:])
                    log_event("tts_synth_retry", attempt=attempt + 1,
                              chars=len(text))
                    time.sleep(0.2)
                raise RuntimeError(last_err)
            finally:
                for p in (tmp, txt):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        if self.engine == "bailian":
            try:
                pcm = bytearray()
                for chunk in self._bailian_sse_events(text):
                    pcm.extend(chunk)
                if pcm:
                    import io as _io  # noqa: PLC0415
                    import wave as _wave  # noqa: PLC0415
                    buf = _io.BytesIO()
                    with _wave.open(buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(24000)
                        wf.writeframes(bytes(pcm))
                    data = buf.getvalue()
                    log_event("tts_synth_direct", chars=len(text),
                              bytes=len(data), engine="bailian-sse")
                    return data, "audio/wav"
            except Exception as exc:  # noqa: BLE001
                print(f"[TTS 百炼直连合成失败，回退 bl] {str(exc)[:160]}")
            tmp = os.path.join(RUN_DIR, "tts_remote.mp3")
            txt = os.path.join(RUN_DIR, "tts_remote.txt")
            with open(txt, "w", encoding="utf-8") as fh:
                fh.write(text)
            env = dict(os.environ, BAILIAN_CALLER_TYPE="agent",
                       BAILIAN_CALLER_NAME="trae", BAILIAN_SKILL_NAME="bailian-gen",
                       BAILIAN_SKILL_VERSION="2.7.2", NO_COLOR="1",
                       BL_NO_AUTO_UPDATE="1")
            rate = 1.0
            try:
                rate = max(0.5, min(2.0, 1.0 + float(str(self.rate).replace("%", "")) / 100.0))
            except ValueError:
                pass
            cmd = self._bl_cmd(["speech", "synthesize", "--text-file", txt,
                                "--model", BAILIAN_MODEL, "--voice", self.voice_id,
                                "--format", "mp3", "--rate", f"{rate:.2f}",
                                "--volume", str(max(0, min(100, round(self.volume / 2)))),
                                "--out", tmp])
            try:
                out = subprocess.run(cmd, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace",
                                     timeout=120, env=env)
                if out.returncode != 0 or not os.path.exists(tmp):
                    raise RuntimeError((out.stderr or out.stdout or "")[-300:])
                with open(tmp, "rb") as fh:
                    return fh.read(), "audio/mpeg"
            except Exception as exc:  # noqa: BLE001
                print(f"[TTS 百炼 bl 回退失败，改用 Edge] {str(exc)[:160]}")
            finally:
                for p in (tmp, txt):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            try:
                data, mime = self._edge_bytes(text)
                log_event("tts_synth_fallback", chars=len(text),
                          bytes=len(data), engine="edge")
                return data, mime
            except Exception as exc:  # noqa: BLE001
                print(f"[TTS 百炼/Edge 合成均失败，本轮静音] {str(exc)[:160]}")
        if self.engine == "edge":
            return self._edge_bytes(text)
        raise RuntimeError(f"音色 {self.engine} 不支持远程合成")

    @staticmethod
    def _bl_cmd(args: list[str]) -> list[str]:
        """直接用 node 跑 CLI 入口，避开 PowerShell/cmd 脚本 shim。"""
        entry = os.environ.get("BL_CLI_ENTRY")
        if not entry and os.name == "nt":
            appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
            entry = os.path.join(appdata, "npm", "node_modules",
                                 "bailian-cli", "dist", "bailian.mjs")
        node = shutil.which("node") or "node"
        if entry and os.path.exists(entry):
            return [node, entry] + args
        if os.name == "nt":
            bl = shutil.which("bl.cmd") or shutil.which("bl") or "bl.cmd"
            if bl.lower().endswith(".ps1"):
                bl = bl[:-4] + ".cmd"
        else:
            bl = shutil.which("bl") or "bl"
        return [bl] + args

    def _fish(self, text: str) -> None:
        api_key = os.environ.get("FISH_API_KEY") or os.environ.get("FISH_AUDIO_API_KEY")
        if not api_key:
            raise RuntimeError("未设置 FISH_API_KEY（os1-her 的音色 ID 也需在 Fish 账号中）")
        body = json.dumps({"text": text, "reference_id": self.voice_id,
                           "format": "mp3", "mp3_bitrate": 128}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.fish.audio/v1/tts", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + api_key})
        with urllib.request.urlopen(req, timeout=120) as r:
            audio = r.read()
        os.makedirs(RUN_DIR, exist_ok=True)
        tmp = os.path.join(RUN_DIR, "tts_fish.mp3")
        with open(tmp, "wb") as fh:
            fh.write(audio)
        try:
            self._play(tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def list_voices() -> None:
    print("离线 SAPI（无需网络，--voice 用别名或全名）：")
    for alias, full in SAPI_VOICES.items():
        print(f"  {alias:<10} {full}")
    print("\nEdge 在线神经语音（需网络+edge-tts 模块，--voice 用别名或完整 Voice Name）"
          + ("" if _edge_tts_available() else "  [当前解释器未装 edge-tts，选 Edge 会回退 huihui]"))
    for alias, full in EDGE_VOICES.items():
        print(f"  {alias:<10} {full}")
    print(f"\n百炼在线音色（--voice 直接用 ID；模型 {BAILIAN_MODEL}，需已登录 bl）：")
    for voice_id, desc in BAILIAN_VOICES.items():
        print(f"  {voice_id:<22} {desc}")
    print("  例：--voice longanlingxi_v3.1（龙安灵希）或 bailian:<voice_id>")
    print("\nFish Audio / os1-her：--voice fish:<reference_id>，并先设置 FISH_API_KEY")
    print("os1-her 仓库本身不含音频或固定音色；其音色来自 .env 的 "
          "FISH_VOICE_1_ID / FISH_VOICE_2_ID / FISH_OPERATOR_VOICE_ID。")


# ---------------------------------------------------------------- 进程/服务
def http_health(timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(ASR_BASE + "/health", timeout=timeout) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        return None


def port_pid(port: int) -> int | None:
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=20).stdout
        for line in out.splitlines():
            if f":{port}" in line and "LISTENING" in line.upper():
                return int(line.split()[-1])
    except Exception:  # noqa: BLE001
        pass
    return None


def read_pid(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def write_pid(path: str, pid: int) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(pid))


def clear_pid(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def kill_pid(pid: int) -> bool:
    import sys as _sys
    try:
        if _sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        else:
            import signal as _sig
            os.kill(pid, _sig.SIGTERM)
        return True
    except Exception:  # noqa: BLE001
        return False


def _wmi_spawn(argv: list[str], cwd: str) -> int:
    """通过 WMI 让系统服务创建进程，脱离当前终端作业对象，避免被回收。"""
    command_line = subprocess.list2cmdline(argv)
    script = (
        "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{"
        f"CommandLine={_ps_quote(command_line)}; CurrentDirectory={_ps_quote(cwd)}}};"
        "if($r.ReturnValue -ne 0){exit $r.ReturnValue}; $r.ProcessId")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    out = subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", encoded],
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=60)
    lines = (out.stdout or "").strip().splitlines()
    if not lines:
        raise RuntimeError(f"WMI create no output: rc={out.returncode} "
                           f"{(out.stderr or '')[-300:]}")
    pid = int(lines[-1])
    if not pid:
        raise RuntimeError(f"WMI create failed: {out.stderr[-300:]}")
    return pid


def _ps_quote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def service_start() -> int:
    health = http_health()
    if health:
        pid = port_pid(8731) or read_pid(ASR_PID_FILE)
        if pid:
            write_pid(ASR_PID_FILE, pid)
        print(f"ASR 服务已在运行 (pid={pid}, model_loaded={health.get('model_loaded')})")
        return 0
    os.makedirs(RUN_DIR, exist_ok=True)
    log_path = os.path.join(RUN_DIR, "asr_daemon.log")
    import sys as _sys
    try:
        if _sys.platform == "win32":
            pid = _wmi_spawn([SYS_PY, os.path.join("voice_input", "asr_daemon.py")], ASR_SRC)
        else:
            env = dict(os.environ)
            env["PYTHONPATH"] = AGENT_ROOT
            env.setdefault("DISPLAY", ":0")
            flog = open(log_path, "ab")
            proc = subprocess.Popen(
                [sys.executable, os.path.join(AGENT_ROOT, "voice_input", "asr_daemon.py")],
                cwd=AGENT_ROOT, stdout=flog, stderr=flog,
                env=env, start_new_session=True)
            pid = proc.pid
    except Exception as exc:  # noqa: BLE001
        print(f"ASR 启动失败: {exc}，见 {log_path}")
        return 1
    write_pid(ASR_PID_FILE, pid)
    deadline = time.time() + 90
    while time.time() < deadline:
        health = http_health(timeout=2)
        if health:
            print(f"ASR 服务已启动 (pid={pid}, "
                  f"model_loaded={health.get('model_loaded')}, port=8731)")
            return 0
        if not _pid_alive(pid):
            print(f"ASR 进程退出 rc 未知，见 {log_path} 与 ~/.voice_input/logs/asr_daemon.log")
            return 1
        time.sleep(2)
    print(f"ASR 90 秒内未就绪，见 {log_path}")
    return 1


def service_stop() -> int:
    pid = port_pid(8731) or read_pid(ASR_PID_FILE)
    if not pid:
        print("ASR 服务未运行")
        clear_pid(ASR_PID_FILE)
        return 0
    kill_pid(pid)
    clear_pid(ASR_PID_FILE)
    time.sleep(1)
    print(f"ASR 服务已停止 (pid={pid})")
    return 0


def service_status() -> int:
    health = http_health()
    if not health:
        print("ASR 服务未运行")
        return 1
    print(f"ASR 运行中 pid={port_pid(8731)} model_loaded={health.get('model_loaded')} "
          f"mic_muted={health.get('mic_muted')} ws={health.get('ws_endpoint')}")
    return 0


def find_chat_pids() -> list[int]:
    """列出所有后台对话进程（可能因旧版本残留多个）。

    必须排除自身 pid：前台 `--chat start --ptt ...` 进程的命令行同样命中
    voice_orchestrator + --ptt 判据，否则 chat_start 会把发起调用的自己
    误判为已在运行的后台对话而拒绝启动（WMI 与 pgrep 分支同理）。
    """
    import sys as _sys
    me = os.getpid()
    if _sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
              "Where-Object { $_.CommandLine -match 'voice_orchestrator\\.py\"?\\s+--ptt' } | "
              "Select-Object -ExpandProperty ProcessId")
        encoded = base64.b64encode(ps.encode("utf-16-le")).decode()
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", encoded],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=30)
            return [int(line.strip()) for line in (out.stdout or "").splitlines()
                    if line.strip().isdigit() and int(line.strip()) != me]
        except Exception:  # noqa: BLE001
            return []
    # Linux: pgrep
    try:
        out = subprocess.run(["pgrep", "-f", r"voice_orchestrator\.py\s+--ptt"],
                             capture_output=True, text=True, timeout=10)
        return [int(x) for x in (out.stdout or "").split()
                if x.isdigit() and int(x) != me]
    except Exception:  # noqa: BLE001
        return []


def find_chat_pid() -> int | None:
    """从命令行兜底查找真正的对话进程（WMI 外壳 PID 会退出）。"""
    pids = find_chat_pids()
    return pids[0] if pids else None


def chat_status() -> int:
    pid = read_pid(CHAT_PID_FILE)
    if not (pid and _pid_alive(pid)):
        pid = find_chat_pid()
        if pid:
            write_pid(CHAT_PID_FILE, pid)
    alive = bool(pid and _pid_alive(pid))
    if alive:
        print(f"对话已开启 (pid={pid})；停止：--chat stop")
    else:
        print("对话未开启（前台运行不计入后台状态）")
    service_status()
    return 0 if alive else 1


def chat_start(args) -> int:
    pid = read_pid(CHAT_PID_FILE)
    existing = find_chat_pids()
    if (pid and _pid_alive(pid)) or existing:
        alive = pid if (pid and _pid_alive(pid)) else (existing[0] if existing else 0)
        print(f"对话已在运行 (pid={alive})；先执行 --chat stop")
        return 1
    if not http_health():
        rc = service_start()
        if rc != 0:
            return rc
    os.makedirs(RUN_DIR, exist_ok=True)
    out_log = os.path.join(RUN_DIR, "chat.log")
    err_log = os.path.join(RUN_DIR, "chat.err.log")
    # 旧版 PS5 重定向可能留下 UTF-16/UTF-8 混合文件，先轮转，避免继续乱码。
    if os.path.exists(out_log):
        legacy = out_log + ".legacy"
        try:
            os.replace(out_log, legacy)
        except OSError:
            pass
    arg_list = [os.path.abspath(__file__), "--ptt",
                "--brain", args.brain, "--voice", args.voice,
                "--rate", args.rate, "--volume", str(args.volume),
                "--hotkey", args.hotkey, "--text-hotkey", args.text_hotkey,
                "--realtime-hotkey", args.realtime_hotkey,
                "--screen-hotkey", args.screen_hotkey]
    if getattr(args, "realtime_barge_in", False):
        arg_list.append("--realtime-barge-in")
    if getattr(args, "silence_ms", None):
        arg_list += ["--silence-ms", str(args.silence_ms)]
    if args.input_device is not None:
        arg_list += ["--input-device", str(args.input_device)]
    if args.no_ui:
        arg_list.append("--no-ui")
    else:
        arg_list += ["--ui-port", str(args.ui_port)]
    if args.ui_token:
        arg_list += ["--ui-token", args.ui_token]
    if getattr(args, "offline", False):
        arg_list.append("--offline")
    if getattr(args, "offline_base", ""):
        arg_list += ["--offline-base", args.offline_base]
    if getattr(args, "offline_model", ""):
        arg_list += ["--offline-model", args.offline_model]
    if args.no_tts:
        arg_list.append("--no-tts")
    # 由 Python 自己以 UTF-8 写 stdout/stderr；不要用 PS5 的 *>>（会写成 UTF-16）。
    import sys as _sys
    if _sys.platform == "win32":
        ps_args = ",".join(_ps_quote(x) for x in arg_list)
        launcher = (
            "$env:PYTHONIOENCODING='utf-8';"
            f"$p=Start-Process -FilePath {_ps_quote(sys.executable)} "
            f"-ArgumentList @({ps_args}) -WindowStyle Hidden -PassThru "
            f"-RedirectStandardOutput {_ps_quote(out_log)} "
            f"-RedirectStandardError {_ps_quote(err_log)};"
            "$p.Id")
        try:
            pid = _wmi_spawn(
                ["powershell", "-NoProfile", "-EncodedCommand",
                 base64.b64encode(launcher.encode("utf-16-le")).decode()], AGENT_ROOT)
        except Exception as exc:  # noqa: BLE001
            print(f"对话启动失败: {exc}")
            return 1
    else:
        # Linux：直接 spawn，日志重定向到文件
        try:
            os.makedirs(RUN_DIR, exist_ok=True)
            fout = open(out_log, "ab")
            ferr = open(err_log, "ab")
            proc = subprocess.Popen(
                [sys.executable, "-u"] + arg_list,
                cwd=AGENT_ROOT, stdout=fout, stderr=ferr,
                start_new_session=True)
            pid = proc.pid
        except Exception as exc:  # noqa: BLE001
            print(f"对话启动失败: {exc}")
            return 1
    write_pid(CHAT_PID_FILE, pid)
    # 等真正的 Python 进程写入自己的 PID
    deadline = time.time() + 12
    real_pid = None
    while time.time() < deadline:
        candidate = read_pid(CHAT_PID_FILE)
        if candidate and candidate != pid and _pid_alive(candidate):
            real_pid = candidate
            break
        found = find_chat_pid() if _sys.platform == "win32" else None
        if found and found != pid:
            real_pid = found
            write_pid(CHAT_PID_FILE, found)
            break
        # Linux: the spawned pid itself is the real process
        if _sys.platform != "win32" and _pid_alive(pid):
            real_pid = pid
            break
        time.sleep(1)
    if not real_pid:
        clear_pid(CHAT_PID_FILE)
        print(f"对话启动失败，见 {err_log}")
        return 1
    print(f"对话已后台开启 (pid={real_pid}, hotkey={args.hotkey}, "
          f"voice={args.voice}, brain={args.brain})")
    if not args.no_ui:
        print(f"对话界面: http://127.0.0.1:{args.ui_port}/?token="
              f"{load_ui_token(args.ui_token)}")
    print(f"按 [{args.hotkey}] 开启连续对话（说完自动接着听，再按一次结束）；"
          f"说「退出程序」关闭助手。事件日志：{EVENT_LOG}")
    return 0


def chat_stop() -> int:
    pid = read_pid(CHAT_PID_FILE)
    pids = set(find_chat_pids())
    if pid and _pid_alive(pid):
        pids.add(pid)
    if not pids:
        print("后台对话未运行")
        clear_pid(CHAT_PID_FILE)
        return 0
    for p in pids:
        kill_pid(p)
    clear_pid(CHAT_PID_FILE)
    print(f"对话已关闭 (pid={', '.join(str(p) for p in pids)})；"
          f"ASR 服务仍在运行，可用 --service stop 一并关闭")
    return 0


# ---------------------------------------------------------------- 主循环
def tool_inventory(tools: list) -> str:
    """把当前真正可用的工具清单写进 system，保证模型报的数量与事实一致。"""
    all_names = sorted(n for n in TOOL_RUNNERS.keys() if n != "call_tool")
    total = len(all_names)
    cloud_count = len([n for n in all_names if n in CLOUD_TOOLS])
    local_count = total - cloud_count
    if MODE["name"] == "offline":
        names = [n for n in all_names if n not in CLOUD_TOOLS]
    else:
        names = all_names
    net = [n for n in names if n in CLOUD_TOOLS]
    local = [n for n in names if n not in CLOUD_TOOLS]
    label = MODE_LABEL.get(MODE["name"], MODE["name"])
    return (f"\n\n【当前模式】{label}；可用工具共 {len(names)} 个。"
            f"本机工具 {len(local)} 个：{'、'.join(local)}。"
            f"联网工具 {len(net)} 个：{'、'.join(net) if net else '无'}。"
            f"\n三档模式工具数：在线 {total} 个、混合 {total} 个、离线 {local_count} 个"
            f"（离线不含 {cloud_count} 个联网工具）。"
            "用户问工具数量或清单时，严格按这段回答，不要凭印象猜。")


class SentenceSpeaker:
    """流式分句朗读：文字一边生成，第一句先合成并播放。"""

    END_CHARS = "。！？!?；;\n"

    def __init__(self, speaker: Speaker, on_start=None,
                 epoch: int | None = None):
        self.speaker = speaker
        self.on_start = on_start
        self.epoch = SPEECH_EPOCH["v"] if epoch is None else epoch
        self.buf = ""
        self.q: queue.Queue = queue.Queue()
        self.started = False
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _cut(self) -> int | None:
        buf = self.buf
        for i, ch in enumerate(buf):
            if ch in self.END_CHARS:
                j = i + 1
                while j < len(buf) and buf[j] in "”’\"')）】》":
                    j += 1
                return j
        if len(buf) > 60:
            for i in range(min(len(buf), 120) - 1, 20, -1):
                if buf[i] in "，,、：:":
                    return i + 1
        if len(buf) >= 140:
            return 140
        return None

    def feed(self, delta: str) -> None:
        if not delta or SPEECH_EPOCH["v"] != self.epoch:
            return
        self.buf += delta
        while True:
            cut = self._cut()
            if cut is None:
                break
            piece = self.buf[:cut]
            self.buf = self.buf[cut:]
            if piece.strip():
                self.q.put(piece.strip())

    def _run(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                break
            if SPEECH_EPOCH["v"] != self.epoch:
                continue
            if not self.started:
                self.started = True
                if self.on_start:
                    try:
                        self.on_start()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                self.speaker.say(item)
            except Exception as exc:  # noqa: BLE001
                self.error = exc

    def close(self) -> None:
        rest = self.buf.strip()
        self.buf = ""
        if rest and SPEECH_EPOCH["v"] == self.epoch:
            self.q.put(rest)
        self.q.put(None)
        self.thread.join()


_DSML_INVOKE_RE = re.compile(
    r"<\s*[｜|]?\s*DSML\s*[｜|]?\s*invoke\b([^>]*)>(.*?)</\s*[｜|]?\s*DSML\s*[｜|]?\s*invoke\s*>",
    re.S | re.I,
)
_DSML_PARAM_RE = re.compile(
    r"<\s*[｜|]?\s*DSML\s*[｜|]?\s*parameter\b([^>]*)>(.*?)</\s*[｜|]?\s*DSML\s*[｜|]?\s*parameter\s*>",
    re.S | re.I,
)
_DSML_TAG_RE = re.compile(r"<\s*/?\s*[｜|]?\s*DSML\s*[｜|]?\s*[^>]*>", re.I)
_DSML_CALLS_RE = re.compile(
    r"<\s*[｜|]?\s*DSML\s*[｜|]?\s*(?:calls|function_calls)\b[^>]*>.*?</\s*[｜|]?\s*DSML\s*[｜|]?\s*(?:calls|function_calls)\s*>",
    re.S | re.I,
)


def _dsml_attr(attrs: str, key: str) -> str:
    m = re.search(rf"{re.escape(key)}\s*=\s*(['\"])(.*?)\1", attrs or "", re.S)
    return m.group(2) if m else ""


def _has_pseudo_tool_marker(text: str) -> bool:
    t = text or ""
    if any(m in t for m in ("call_tool", "DSML", "<calls>", "<invoke")):
        return True
    # Some models emit a bare write_file argument object instead of a call.
    # Require JSON-like key syntax so ordinary prose keeps streaming.
    import re as _re
    return (_re.search(r'\{\s*"path"\s*:', t) is not None
            and _re.search(r'"content"\s*:', t) is not None)


def _strip_dsml_markup(text: str) -> str:
    if not text or "DSML" not in text:
        return text
    text = _DSML_CALLS_RE.sub("", text)
    text = _DSML_TAG_RE.sub("", text)
    return text.strip()


def _extract_dsml_tool_calls(text: str):
    """Parse DeepSeek-style DSML tool calls emitted as plain text."""
    if not text or "DSML" not in text:
        return []
    out = []
    for m in _DSML_INVOKE_RE.finditer(text):
        attrs, body = m.group(1), m.group(2)
        invoke_name = _dsml_attr(attrs, "name").strip()
        if not invoke_name:
            continue
        params = {}
        for pm in _DSML_PARAM_RE.finditer(body):
            pattrs, raw = pm.group(1), pm.group(2)
            pname = _dsml_attr(pattrs, "name").strip()
            if not pname:
                continue
            is_string = _dsml_attr(pattrs, "string").strip().lower() == "true"
            if is_string:
                params[pname] = raw.strip()
            else:
                try:
                    params[pname] = json.loads(raw.strip())
                except (ValueError, json.JSONDecodeError):
                    params[pname] = raw.strip()
        if invoke_name == "call_tool":
            tool_name = params.get("name", "")
            args = params.get("args", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (ValueError, json.JSONDecodeError):
                    args = {}
            if not isinstance(args, dict):
                args = {}
            if not tool_name:
                continue
            payload = {"name": tool_name, "args": args}
        else:
            payload = {"name": invoke_name, "args": params}
        out.append({
            "id": f"dsml_{len(out)}",
            "type": "function",
            "function": {
                "name": "call_tool",
                "arguments": json.dumps(payload, ensure_ascii=False),
            },
        })
    return out


def _extract_raw_json_tool_calls(text: str):
    """Extract tool calls that a model wrote as a raw JSON object.

    Some models answer with the arguments object instead of a function call,
    e.g. {"path": "...", "content": "...", "append": true} or
    {"name": "write_file", "args": {...}}. Treat those as pseudo calls so the
    tool actually runs instead of being spoken back to the user.
    """
    if not text:
        return []
    decoder = json.JSONDecoder()
    out = []
    i = 0
    n = len(text)
    while True:
        idx = text.find("{", i)
        if idx < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except (ValueError, json.JSONDecodeError):
            i = idx + 1
            continue
        if not isinstance(obj, dict):
            i = end
            continue
        payload = None
        if "name" in obj and ("args" in obj or "arguments" in obj):
            tool_name = str(obj.get("name") or "").strip()
            args = obj.get("args", obj.get("arguments", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (ValueError, json.JSONDecodeError):
                    args = {}
            if tool_name in TOOL_RUNNERS and isinstance(args, dict):
                payload = {"name": tool_name, "args": args}
        elif "path" in obj and "content" in obj:
            if not (isinstance(obj.get("path"), str)
                    and isinstance(obj.get("content"), str)):
                payload = None
            elif set(obj.keys()) - {"path", "content", "append", "confirm"}:
                payload = None
            else:
                args = {"path": obj.get("path"), "content": obj.get("content")}
                if "append" in obj:
                    args["append"] = bool(obj.get("append"))
                if "confirm" in obj:
                    args["confirm"] = obj.get("confirm")
                payload = {"name": "write_file", "args": args}
        if payload is not None:
            out.append({
                "id": f"rawjson_{len(out)}",
                "type": "function",
                "function": {
                    "name": "call_tool",
                    "arguments": json.dumps(payload, ensure_ascii=False),
                },
            })
        i = end
    return out


def _extract_pseudo_tool_calls(text: str):
    """Extract pseudo tool calls that a model wrote as text instead of function calls.

    Some cloud models occasionally ignore function-calling and emit text such as
    ``call_tool("web_search", {"query": "..."})`` or DeepSeek DSML tags.
    ``json.JSONDecoder.raw_decode`` handles nested braces and escaped strings
    without a hand-written scanner.
    """
    if not text:
        return []
    dsml = _extract_dsml_tool_calls(text)
    if dsml:
        return dsml
    if "call_tool" not in text:
        return _extract_raw_json_tool_calls(text)
    decoder = json.JSONDecoder()
    out = []
    i = 0
    n = len(text)
    while True:
        idx = text.find("call_tool", i)
        if idx < 0:
            break
        j = text.find("(", idx)
        if j < 0:
            break
        k = j + 1
        while k < n and text[k].isspace():
            k += 1
        if k >= n or text[k] not in "\"'":
            i = idx + 1
            continue
        quote = text[k]
        k += 1
        name_end = text.find(quote, k)
        if name_end < 0:
            i = idx + 1
            continue
        name = text[k:name_end]
        k = name_end + 1
        while k < n and text[k].isspace():
            k += 1
        if k >= n or text[k] != ",":
            i = idx + 1
            continue
        k += 1
        while k < n and text[k].isspace():
            k += 1
        if k >= n or text[k] != "{":
            i = idx + 1
            continue
        try:
            args, end = decoder.raw_decode(text, k)
        except (ValueError, json.JSONDecodeError):
            i = idx + 1
            continue
        if not name or not isinstance(args, dict):
            i = end
            continue
        if name == "call_tool" and isinstance(args, dict) and "name" in args:
            payload = args
        else:
            payload = {"name": name, "args": args}
        out.append({
            "id": f"pseudo_{len(out)}",
            "type": "function",
            "function": {
                "name": "call_tool",
                "arguments": json.dumps(payload, ensure_ascii=False),
            },
        })
        i = end
    if out:
        return out
    return _extract_raw_json_tool_calls(text)


def process_turn(brain, messages, user_text, speaker: Speaker | None = None,
                 tts=True, status_cb=None, reply_cb=None, tool_cb=None,
                 stream_cb=None) -> str:
    t_start = time.time()
    ensure_mcp_servers()   # 首次载回上次接的 MCP 工具（不连服务器）
    txt = str(user_text or "").strip()
    low = txt.lower()
    # 用户直接说“确认/取消”时，不走模型：避免模型把确认当成新 MCP 再问一遍
    if _PENDING_MCP is not None and (low in ("确认", "取消")
                                     or low.startswith("确认") or low.startswith("取消")):
        action = "cancel" if low.startswith("取消") else "confirm"
        result = t_mcp_confirm(action)
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": result})
        reply = result
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply
    # 语音快捷：技能卡审核与去重，不走模型
    _skill_shortcut = None
    for prefix, action in (
        ("批准候选技能", "approve_candidate"),
        ("批准技能卡", "approve_formal"),
        ("拒绝候选技能", "reject_candidate"),
        ("拒绝技能卡", "reject_formal"),
        ("技能卡去重", "dedupe"),
        ("合并技能卡", "dedupe"),
    ):
        if txt.startswith(prefix):
            _skill_shortcut = (action, txt[len(prefix):].strip())
            break
    if _skill_shortcut:
        action, rest = _skill_shortcut
        _actions = {
            "approve_candidate": lambda: t_assistant_skill_approve(rest),
            "approve_formal": lambda: t_assistant_skill_approve_formal(rest),
            "reject_candidate": lambda: t_assistant_skill_reject(rest),
            "reject_formal": lambda: t_assistant_skill_reject_formal(rest),
            "dedupe": lambda: t_assistant_skill_dedupe(),
        }
        result = _actions[action]()
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": result})
        reply = result
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply
    # 模式切换短语：不走模型，直接切换
    _mode_norm = re.sub(r"[\s，。！？、]", "", str(user_text or ""))
    _mode_map = {
        "在线模式": "online", "混合模式": "hybrid", "离线模式": "offline",
        "在线": "online", "混合": "hybrid", "离线": "offline",
        "退出离线模式": "online", "退出离线": "online",
    }
    if _mode_norm in _mode_map:
        _target = _mode_map[_mode_norm]
        reply = set_mode(_target, speaker=speaker, announce=True)
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": reply})
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply
    if _mode_norm in ("严格隐私模式", "开启严格隐私模式", "进入严格隐私模式"):
        reply = set_strict_privacy(True, speaker=speaker, announce=True)
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": reply})
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply
    if _mode_norm in ("退出严格隐私模式", "关闭严格隐私模式"):
        reply = set_strict_privacy(False, speaker=speaker, announce=True)
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": reply})
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply

    # 对话后端切换：agent（助手） <-> baidu
    _backend_map = {
        "百度模式": "baidu", "baidu模式": "baidu", "百度对话": "baidu",
        "文心模式": "baidu", "文心一言": "baidu",
        "网页对话": "baidu", "网页对话模式": "baidu",
        "助手模式": "agent", "退出百度模式": "agent", "退出百度对话": "agent",
        "退出文心模式": "agent", "回到助手": "agent", "切换助手": "agent",
    }
    _backend_target = _backend_map.get(_mode_norm.lower())
    if _backend_target:
        reply = set_chat_backend(_backend_target)
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": reply})
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply
    if CHAT_BACKEND["name"] == "baidu":
        _label = "百度"
        _exit_hint = "退出百度模式"
        if MODE["name"] == "offline":
            reply = (f"现在是离线模式，{_label}模式需要联网。"
                     f"请先说「在线模式」，或说「{_exit_hint}」。")
        elif _mode_norm.lower() in ("新对话", "清空对话", "重新开始", "换个话题", "新话题"):
            reset_baidu_chat()
            reply = f"好，{_label}对话重新开始。直接问下一个问题。"
        else:
            question = re.sub(r"^\[当前屏幕：[^\]]*\]\n", "", txt).strip() or txt
            if status_cb:
                status_cb("thinking")
            res = baidu_chat.ask(question, history=BAIDU_CHAT["history"])
            _history = BAIDU_CHAT["history"]
            reply = str(res.get("text") or "").strip() or f"{_label} 没有返回内容"
            if res.get("ok"):
                _history.append({"q": question, "a": reply})
                del _history[:-6]
        print(f"助手({_label}): {reply}", flush=True)
        log_event("reply", brain="baidu", text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
        if tts and speaker:
            if status_cb:
                status_cb("speaking")
            say_local(speaker, reply, tts=True)
        return reply

    has_tools = getattr(brain, "supports_tools", True)
    tools = [] if not has_tools else (
        TOOLS_OFFLINE if MODE["name"] == "offline" else TOOLS)
    if messages and messages[0].get("role") == "system":
        if not has_tools:
            base = SYSTEM_PLAIN
        elif MODE["name"] == "offline":
            base = SYSTEM_OFFLINE
        elif MODE["name"] == "hybrid":
            base = SYSTEM_HYBRID
        else:
            base = SYSTEM
        messages[0]["content"] = base + (
            memory_digest(tool_hint=False) if not has_tools
            else tool_inventory(tools) + memory_digest()) + conversation_digest() + _her_memory_nudge(txt)
    messages.append({"role": "user", "content": user_text})
    reply = ""
    tts_worker = None
    tts_t0 = [0.0]
    tts_muted = [False]
    reply_fed = [False]

    def on_tts_start() -> None:
        tts_t0[0] = time.time()
        if not tts_muted[0]:
            tts_muted[0] = True
            set_mic_muted(True)
        if status_cb:
            status_cb("speaking")

    if tts and speaker:
        tts_worker = SentenceSpeaker(speaker, on_start=on_tts_start)
    try:
        self_repair_used = False
        tool_repair_used = False
        tools_disabled = False
        for round_no in range(1, 21):
            t_llm = time.time()
            streamed = {"text": "", "emitted": False}

            def on_delta(delta: str, _round=round_no,
                         _streamed=streamed, _t_llm=t_llm) -> None:
                if not delta:
                    return
                if not _streamed["emitted"]:
                    _streamed["emitted"] = True
                    log_event("llm_first_delta", round=_round,
                              brain=BRAIN_NAME["name"],
                              elapsed_s=round(time.time() - _t_llm, 2))
                _streamed["text"] += delta
                if stream_cb and not _has_pseudo_tool_marker(_streamed["text"]):
                    stream_cb(_streamed["text"])
                # Avoid feeding a streamed pseudo tool call to TTS; the final
                # answer replaces it once the tool has run.
                if tts_worker is not None and not _has_pseudo_tool_marker(_streamed["text"]):
                    tts_worker.feed(delta)

            round_tools = [] if tools_disabled else tools
            try:
                stream_fn = getattr(brain, "stream_chat", None)
                if stream_fn is not None:
                    msg = stream_fn(messages, round_tools, on_delta=on_delta)
                else:
                    msg = brain.chat(messages, round_tools)
            except Exception as exc:  # noqa: BLE001
                reply = f"大脑连接失败：{type(exc).__name__}: {str(exc)[:160]}"
                log_event("brain_error", error=reply)
                # 补一条 assistant，避免历史里留下连续 user 消息或悬空的 tool 结果
                messages.append({"role": "assistant", "content": reply})
                if tts_worker is not None and not streamed["emitted"]:
                    tts_worker.feed(reply)
                    reply_fed[0] = True
                if stream_cb and not streamed["emitted"]:
                    stream_cb(reply)
                break
            log_event("llm_round", round=round_no,
                      brain=BRAIN_NAME["name"],
                      elapsed_s=round(time.time() - t_llm, 1),
                      tool_calls=len(msg.get("tool_calls") or []))
            calls = msg.get("tool_calls") or []
            if not calls:
                pseudo = _extract_pseudo_tool_calls(
                    (msg.get("content") or streamed["text"] or "").strip())
                if pseudo:
                    calls = pseudo
                    streamed["text"] = ""
                    msg = {"role": "assistant", "content": "", "tool_calls": calls}
                elif (not self_repair_used
                      and _has_pseudo_tool_marker((msg.get("content") or streamed["text"] or "").strip())):
                    self_repair_used = True
                    messages.append({"role": "assistant",
                                    "content": (msg.get("content") or streamed["text"] or "").strip()})
                    messages.append({"role": "user",
                                    "content": "检测到工具调用文本但未实际执行，请用函数调用形式重新调用工具，不要只输出 JSON 文本。"})
                    continue
                else:
                    reply = (_strip_dsml_markup(
                        (msg.get("content") or streamed["text"] or "").strip())
                            or "（我没有得到结果）")
                    if not streamed["emitted"]:
                        if stream_cb and reply:
                            stream_cb(reply)
                        if tts_worker is not None and reply:
                            tts_worker.feed(reply)
                    reply_fed[0] = True
                    messages.append({"role": "assistant", "content": reply})
                    break
            messages.append({"role": "assistant",
                             "content": msg.get("content") or "",
                             "tool_calls": calls})
            round_had_tool_failure = False
            for call in calls:
                fn = call.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                runner = TOOL_RUNNERS.get(name)
                if tool_cb:
                    tool_cb(name, args)
                _t0 = time.time()
                _log_tool = (args.get("name") if (name == "call_tool"
                             and isinstance(args, dict)) else name) or name
                log_event("tool_call", tool=_log_tool,
                          arg_keys=list((args or {}).keys()))
                if MODE["name"] == "offline" and name in CLOUD_TOOLS:
                    result = f"离线模式已开启，{name} 需要联网，已跳过"
                elif not runner:
                    result = f"未知工具: {name}"
                else:
                    try:
                        if not isinstance(args, dict):
                            args = {}
                        result = runner(**args)
                    except Exception as exc:  # noqa: BLE001
                        result = (f"工具 {name} 调用失败："
                                  f"{type(exc).__name__}: {str(exc)[:160]}")
                log_event("tool_result", tool=_log_tool,
                          ms=round((time.time() - _t0) * 1000),
                          ok=not str(result).startswith(("工具 ", "未知工具", "离线模式")))
                print(f"  [工具] {name}({json.dumps(args, ensure_ascii=False)[:120]})")
                if str(result).startswith(("工具 ", "未知工具")):
                    round_had_tool_failure = True
                _tool_text = str(result)
                if len(_tool_text) > 12000:
                    _tool_text = (_tool_text[:12000]
                                  + f"\n[工具输出已截断，共 {len(_tool_text)} 字符]")
                messages.append({"role": "tool",
                                "tool_call_id": call.get("id", ""),
                                "content": _tool_text})
            if round_had_tool_failure:
                if not tool_repair_used and round_no < 20:
                    tool_repair_used = True
                    messages.append({"role": "user",
                                    "content": "工具调用失败，请检查参数并重新调用工具；不要编造结果。"})
                    continue
                tools_disabled = True
            # 继续下一轮，让模型根据工具结果决定是否再调用工具或作答。
        if not reply:
            _fb_msgs = list(messages)
            _fb_msgs.append({"role": "user",
                            "content": "请根据以上工具结果，用中文直接回答用户。不要调用工具，不要输出 DSML 或 JSON。"})
            msg = brain.chat(_fb_msgs, [])
            _fb_text = (msg.get("content") or "").strip()
            if _has_pseudo_tool_marker(_fb_text) or "DSML" in _fb_text or "DSML" in _fb_text.upper():
                _fb_msgs.append({"role": "assistant", "content": _fb_text})
                _fb_msgs.append({"role": "user",
                                "content": "不要调用工具。请直接用中文总结以上工具结果。"})
                msg = brain.chat(_fb_msgs, [])
                _fb_text = (msg.get("content") or "").strip()
            reply = (_strip_dsml_markup(_fb_text) or "（我没有得到结果）")
            messages.append({"role": "assistant", "content": reply})
            if stream_cb:
                stream_cb(reply)
            if tts_worker is not None and not reply_fed[0]:
                tts_worker.feed(reply)
                reply_fed[0] = True
        print(f"助手: {reply}", flush=True)
        log_event("reply", brain=BRAIN_NAME["name"], text=reply,
                  total_s=round(time.time() - t_start, 1))
        if reply_cb:
            reply_cb(reply)
    finally:
        if tts_worker is not None:
            try:
                tts_worker.close()
            finally:
                if tts_muted[0]:
                    set_mic_muted(False)
                if tts_t0[0]:
                    log_event("tts_done",
                              elapsed_s=round(time.time() - tts_t0[0], 1))
    return reply


def trim_messages(messages, max_count=24) -> None:
    """按“整轮”裁剪历史：保留 system，从 user 消息处切断。

    直接 del messages[1:-6] 会把 assistant(tool_calls) 和 tool 结果拆开，
    Tesseracted 网关会因此 400，glm 之前只是容忍了这种畸形序列。
    """
    if len(messages) <= max_count:
        return
    cut = len(messages) - 12
    while cut < len(messages) and messages[cut].get("role") != "user":
        cut += 1
    if cut < len(messages):
        del messages[1:cut]


def _trim_log_file(path: str, max_bytes: int = 5 * 1024 * 1024,
                   keep_bytes: int = 1 * 1024 * 1024) -> None:
    try:
        if not os.path.isfile(path) or os.path.getsize(path) <= max_bytes:
            return
        with open(path, "rb") as fh:
            fh.seek(-keep_bytes, os.SEEK_END)
            data = fh.read()
        nl = data.find(b"\n")
        if nl >= 0:
            data = data[nl + 1:]
        with open(path, "wb") as fh:
            fh.write(data)
    except (OSError, ValueError):
        pass


def log_event(kind: str, **fields) -> None:
    """UTF-8 JSONL 事件日志：不受 PowerShell 重定向编码影响。

    “不留痕”模式下去掉正文类字段，只留计数与事件名。
    """
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        _trim_log_file(EVENT_LOG)
        row = {"ts": datetime.now().isoformat(timespec="seconds"),
               "event": kind, **fields}
        if PRIVATE["on"]:
            for key, value in list(row.items()):
                if key in ("event", "ts") or key in PRIVATE_LOG_SAFE:
                    continue
                if isinstance(value, (str, list, dict, tuple)):
                    row[key] = "[private]"
        with open(EVENT_LOG, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 对话界面（os1-her 风格）
UI_STATE = {"status": "idle", "history": [],
            "agent_line": "我在，点下面的“开始说话”，或按 Ctrl+Alt+V 开启连续对话",
            "user_line": ""}
_UI_ACTIVE = {"on": False}
UI_LOCK = threading.Lock()
TURN_LOCK = threading.Lock()
TEXT_DIALOG_LOCK = threading.Lock()
# 连续对话（免按热键的自动多轮）：一次热键开启，再按一次结束
HANDS_FREE = {"thread": None, "stop": threading.Event()}
# 实时语音子进程的开关与选项
REALTIME_PID_FILE = os.path.join(RUN_DIR, "realtime.pid")
REALTIME_OPTS = {"barge_in": False}
# 持续看屏（omni realtime）子进程
SCREEN_PID_FILE = os.path.join(RUN_DIR, "screen_watch.pid")
SCREEN_OPTS = {"fps": 1.0}
ACTIVE_HOTKEY = {"ptt": "ctrl+alt+v", "realtime": "ctrl+alt+r",
                 "screen": "ctrl+alt+s"}
OS1_DIST = os.path.join(os.path.dirname(HERE), "vendor", "os1-her", "apps", "web", "dist")
BUS_LOCK = threading.Lock()
ACTIVE_BRAIN = {"brain": None}
BRAIN_NAME = {"name": ""}
BUS = {"activeSurface": "conversation", "runs": [], "seq": 0,
       "voice": "zh-CN-XiaoxiaoNeural", "pendingAction": None, "canvas": None,
       "offline": False, "mode": "online", "full_access": False,
       "auto": False, "auto_mode": False, "cua_auto": False,
       "codePanel": None}
# 词表（从记忆台账学到的专名）与“不留痕”开关
VOCAB_FILE = os.path.join(RUN_DIR, "ui", "vocab.json")
VOCAB = {"terms": []}
PRIVATE = {"on": False}
# 完全访问授权：开启时跳过命令确认卡片，但保留破坏性黑名单和删除备份
FULL_ACCESS = {"on": False}
# GUI 全自动模式：开启后 computer_click / computer_type 直接执行，不再弹确认
# ts = 最近一次自动执行时间；闲置超过 CUA_AUTO_IDLE 秒自动失效（防止忘记关闭）
CUA_AUTO = {"on": False, "ts": 0.0}
CUA_AUTO_IDLE = 1800  # 30 分钟


def _cua_auto_active() -> bool:
    """全自动是否仍然有效；闲置过期则自动关闭并返回 False。"""
    if not CUA_AUTO["on"]:
        return False
    ts = float(CUA_AUTO.get("ts") or 0.0)
    if ts and time.time() - ts > CUA_AUTO_IDLE:
        set_auto_mode(False)
        return False
    CUA_AUTO["ts"] = time.time()
    return True
# 不留痕模式下允许保留的日志字段（其余字符串/列表/字典统一脱敏）
PRIVATE_LOG_SAFE = {"event", "ts", "mode", "source", "register", "hotkey",
                    "brain", "voice", "kind", "action_kind", "id", "pid",
                    "ok", "count", "chars", "ms", "elapsed_s", "round",
                    "tool_calls", "review_ok", "on", "timeout", "wall_s",
                    "audio_bytes", "cleaned", "focus_restored", "private",
                    "total_s", "target", "path", "fields",
                    "reason", "rewrite", "action", "mail_kind", "category"}
# 不留痕模式下不落盘的内容文件（设置/模式/日志仍保留）
PRIVATE_SKIP_WRITES = {"inbox.json", "canvas.json", "vocab.json"}
PENDING_MAIL: dict[str, dict] = {}
PENDING_CUA: dict[str, dict] = {}
PENDING_SHELL: dict[str, dict] = {}
CUA_DO_WORDS = ["确认", "执行", "可以执行", "点吧", "输入吧", "do it"]
CUA_CANCEL_WORDS = ["取消", "别动", "算了", "cancel"]
ACTIVE_SPEAKER = None
MAIL_SEND_WORDS = ["发送", "发吧", "发出去", "确认发送", "可以发", "send it", "send"]
MAIL_CANCEL_WORDS = ["取消", "别发", "不发", "算了", "cancel"]
_HEALTH_CACHE = {"ts": 0.0, "ok": False}
DATA_DIR = os.path.join(RUN_DIR, "ui")
VOICE_SETTING_FILE = os.path.join(DATA_DIR, "voice.json")
ASSISTANT_PROFILE_FILE = os.path.join(os.path.expanduser("~/.local/share/assistant"),
                                      "profile.md")
if not os.access(DATA_DIR, os.W_OK):
    DATA_DIR = os.path.join(RUN_DIR, "ui_user")
VOICE_SETTING_FILE = os.path.join(DATA_DIR, "voice.json")
os.makedirs(DATA_DIR, exist_ok=True)
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")
INBOX_FILE = os.path.join(DATA_DIR, "inbox.json")
CANVAS_FILE = os.path.join(DATA_DIR, "canvas.json")
CUA_DIR = os.path.join(DATA_DIR, "cua")
MEMORY_CATEGORIES = {"people", "places", "things_you_love",
                     "things_that_hurt", "promises", "projects"}
# 每类配额：超了就按「最久没用 + 最少用」淘汰，避免账本无限膨胀拖慢召回
MEMORY_QUOTA = {"people": 200, "places": 100, "things_you_love": 300,
                "things_that_hurt": 100, "promises": 100, "projects": 200}
CUA_STATE = {"connected": True, "status": "ready · bounded", "recent": [], "auto": False}
HER_DESKTOP_STATE = {"recent": [],
                     "cache": {"ts": 0.0, "online": False,
                               "resolution": "unknown"}}
HER_DESKTOP_LOCK = threading.Lock()
if os.name == "nt":
    CUA_ALLOWED = {"notepad": "notepad.exe", "calculator": "calc.exe",
                   "paint": "mspaint.exe", "explorer": "explorer.exe",
                   "browser": "msedge.exe"}
else:
    CUA_ALLOWED = {
        "notepad": (shutil.which("gedit") or shutil.which("mousepad")
                    or shutil.which("xed") or shutil.which("featherpad")
                    or ""),
        "calculator": (shutil.which("gnome-calculator")
                       or shutil.which("galculator")
                       or shutil.which("xcalc") or ""),
        "paint": shutil.which("gimp") or "",
        "explorer": shutil.which("xdg-open") or "",
        "browser": (_browser_exe() or shutil.which("xdg-open") or ""),
    }
if os.name == "nt":
    CUA_BLOCKED = ["powershell", "cmd", "regedit", "taskmgr", "mmc",
                   "control", "wscript", "cscript"]
else:
    CUA_BLOCKED = ["sudo", "su", "pkexec", "shutdown", "reboot",
                   "poweroff", "mkfs", "dd"]


def _env_or_reg(name: str) -> str:
    """先读进程环境变量，再回退到 HKCU\\Environment（WMI 启动时可能缺失）。"""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        import winreg  # noqa: PLC0415
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value).strip()
    except Exception:  # noqa: BLE001
        return ""


def _agentmail_get(url: str, key: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + key,
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.load(resp)


def _agentmail_request(method: str, path: str, body=None) -> dict:
    base = _env_or_reg("AGENTMAIL_BASE_URL").rstrip("/")
    key = _env_or_reg("AGENTMAIL_API_KEY")
    if not base or not key:
        raise RuntimeError("未配置 AGENTMAIL_API_KEY / AGENTMAIL_BASE_URL")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json",
                 "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw) if raw else {}


def agentmail_inbox_id() -> str:
    inbox = _env_or_reg("AGENTMAIL_INBOX")
    if inbox:
        return inbox
    base = _env_or_reg("AGENTMAIL_BASE_URL").rstrip("/")
    key = _env_or_reg("AGENTMAIL_API_KEY")
    if not base or not key:
        raise RuntimeError("未配置 AGENTMAIL_API_KEY / AGENTMAIL_BASE_URL")
    data = _agentmail_get(base, key)
    inboxes = data.get("inboxes") or []
    active = [i for i in inboxes if i.get("status", "active") == "active"]
    chosen = active or inboxes
    if not chosen:
        raise RuntimeError("AgentMail 没有可用收件箱")
    return str(chosen[0].get("inbox_id") or "")


def agentmail_send(to: list[str], subject: str, text: str) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    return _agentmail_request("POST", f"/{ib}/messages/send", {
        "to": to, "subject": subject, "text": text})


def agentmail_reply(message_id: str, text: str) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    mid = urllib.parse.quote(message_id, safe="")
    return _agentmail_request("POST", f"/{ib}/messages/{mid}/reply",
                              {"text": text})


def agentmail_label(message_id: str, add=None, remove=None) -> dict:
    inbox = agentmail_inbox_id()
    ib = urllib.parse.quote(inbox, safe="@")
    mid = urllib.parse.quote(message_id, safe="")
    body = {}
    if add:
        body["add_labels"] = list(add)
    if remove:
        body["remove_labels"] = list(remove)
    return _agentmail_request("PATCH", f"/{ib}/messages/{mid}", body)


ARCHIVED_FILE = os.path.join(DATA_DIR, "mail_archived.json")
CALDAV_FILE = os.path.join(DATA_DIR, "caldav.json")


def load_archived_mail() -> set:
    data = _load_json(ARCHIVED_FILE, [])
    return set(data) if isinstance(data, list) else set()


def save_archived_mail(ids: set) -> None:
    _save_json(ARCHIVED_FILE, sorted(ids))


def _sender_text(value) -> str:
    if isinstance(value, dict):
        name = str(value.get("name") or "").strip()
        email = str(value.get("email") or value.get("address") or "").strip()
        if name and email:
            return f"{name} <{email}>"
        return email or name or "未知发件人"
    return str(value or "未知发件人")


def fetch_agentmail(limit: int = 20) -> list:
    base = _env_or_reg("AGENTMAIL_BASE_URL").rstrip("/")
    key = _env_or_reg("AGENTMAIL_API_KEY")
    if not base or not key:
        raise RuntimeError("未配置 AGENTMAIL_API_KEY / AGENTMAIL_BASE_URL")
    inbox_id = agentmail_inbox_id()
    if not inbox_id:
        return []
    url = (f"{base}/{urllib.parse.quote(inbox_id, safe='@')}"
           f"/messages?limit={max(1, min(int(limit), 50))}")
    data = _agentmail_get(url, key)
    messages = data.get("messages") or []
    archived = load_archived_mail()
    items = []
    for idx, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        mid = str(m.get("message_id") or m.get("id") or "")
        if not mid:
            continue
        item_id = f"agentmail_{mid}"
        if item_id in archived:
            continue
        labels = [str(x).lower() for x in (m.get("labels") or [])]
        if "trash" in labels:
            continue
        body = str(m.get("preview") or m.get("text") or "")
        items.append({
            "id": item_id,
            "sender": _sender_text(m.get("from") or m.get("sender")),
            "subject": str(m.get("subject") or "(无主题)")[:120],
            "snippet": body[:400],
            "received_at": (str(m.get("timestamp") or m.get("received_at") or "")
                            [:19].replace("T", " ") or "刚刚"),
            "keeper_score": 0.8 if "unread" in labels else 0.6,
            "is_vip": "vip" in labels,
            "category": "mail",
            "status": "active",
            "source": "agentmail",
            "received_at_ts": time.time() - idx,
        })
    return items


def refresh_inbox_mail(limit: int = 20) -> int:
    if PRIVATE["on"]:
        log_event("mail_refresh_skipped", reason="private")
        return 0
    mails = fetch_agentmail(limit)
    items = _load_json(INBOX_FILE, [])
    if not isinstance(items, list):
        items = []
    keep = [m for m in items if m.get("source") != "agentmail"]
    _save_json(INBOX_FILE, keep + mails)
    return len(mails)


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def _save_json(path: str, data) -> None:
    if PRIVATE["on"] and os.path.basename(path) in PRIVATE_SKIP_WRITES:
        log_event("write_skipped", target=os.path.basename(path))
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _migrate_ui_user_to_ui() -> None:
    """启动时把 ui_user 中的数据合并/复制到 ui，避免权限回退造成数据分裂。"""
    import json as _json
    import shutil as _shutil
    ui_dir = os.path.join(RUN_DIR, "ui")
    user_dir = os.path.join(RUN_DIR, "ui_user")
    if not os.path.isdir(user_dir):
        return
    os.makedirs(ui_dir, exist_ok=True)
    # 合并记忆，避免覆盖
    ui_mem = os.path.join(ui_dir, "memory.json")
    user_mem = os.path.join(user_dir, "memory.json")
    if os.path.isfile(user_mem):
        try:
            ui_items = _json.load(open(ui_mem, encoding="utf-8")) if os.path.isfile(ui_mem) else []
            user_items = _json.load(open(user_mem, encoding="utf-8"))
            if not isinstance(ui_items, list):
                ui_items = []
            if not isinstance(user_items, list):
                user_items = []
            ids = {m.get("id") for m in ui_items}
            for m in user_items:
                if m.get("id") not in ids:
                    ui_items.append(m)
                    ids.add(m.get("id"))
            with open(ui_mem, "w", encoding="utf-8") as fh:
                _json.dump(ui_items, fh, ensure_ascii=False, indent=2)
            try:
                with open(user_mem, "w", encoding="utf-8") as fh:
                    _json.dump(ui_items, fh, ensure_ascii=False, indent=2)
            except Exception:
                pass
        except Exception:
            pass
    # 合并对话轮次，避免回退时丢失最近对话
    ui_turns = os.path.join(ui_dir, "conversation_turns.json")
    user_turns = os.path.join(user_dir, "conversation_turns.json")
    if os.path.isfile(user_turns):
        try:
            ui_items_turns = _json.load(open(ui_turns, encoding="utf-8")) if os.path.isfile(ui_turns) else []
            user_items_turns = _json.load(open(user_turns, encoding="utf-8"))
            if not isinstance(ui_items_turns, list):
                ui_items_turns = []
            if not isinstance(user_items_turns, list):
                user_items_turns = []
            seen = set()
            merged_turns = []
            for t in ui_items_turns + user_items_turns:
                if not isinstance(t, dict):
                    continue
                key = (t.get("role"), str(t.get("content", ""))[:200])
                if key in seen:
                    continue
                seen.add(key)
                merged_turns.append(t)
            merged_turns.sort(key=lambda x: float(x.get("ts") or 0))
            merged_turns = merged_turns[-80:]
            for path in (ui_turns, user_turns):
                with open(path, "w", encoding="utf-8") as fh:
                    _json.dump(merged_turns, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass
    # 复制其它文件（仅当目标缺失或源更新）
    for name in os.listdir(user_dir):
        src = os.path.join(user_dir, name)
        dst = os.path.join(ui_dir, name)
        if name in ("memory.json", "conversation_turns.json"):
            continue
        if os.path.isfile(src):
            if (not os.path.exists(dst)
                    or os.path.getmtime(src) > os.path.getmtime(dst)):
                try:
                    _shutil.copy2(src, dst)
                except Exception:
                    pass
        elif os.path.isdir(src) and not os.path.exists(dst):
            try:
                _shutil.copytree(src, dst)
            except Exception:
                pass


def load_memories() -> list:
    items = _load_json(MEMORY_FILE, [])
    return items if isinstance(items, list) else []


def _norm_memory_text(text: str) -> str:
    """去重比较用：小写、去空白与常见标点、路径分隔符统一。"""
    s = str(text or "").strip().lower().replace("\\", "/")
    return re.sub(r"[\s，。！？；：、,.!?;:'\"“”‘’()（）\[\]【】<>《》-]+", "", s)


def _memory_last_ts(m: dict) -> float:
    return float(m.get("last_used_at") or m.get("updated_at")
                 or m.get("created_at") or 0)


def _memory_recency_score(m: dict) -> float:
    ts = _memory_last_ts(m)
    if not ts:
        return 0.0
    days = max(0.0, (time.time() - ts) / 86400.0)
    return 3.0 / (1.0 + days)  # 越新越高，上限 3 分


def _memory_usage_score(m: dict) -> float:
    return min(3.0, 0.5 * float(m.get("use_count") or 0))


def _memory_importance(m: dict) -> float:
    return _memory_recency_score(m) + _memory_usage_score(m)


def _memory_terms(query: str) -> list[tuple[str, float]]:
    """把问句拆成检索词：整句最高、分词次之、中文二字切片兜底。"""
    q = str(query or "").strip().lower()
    if not q:
        return []
    out: list[tuple[str, float]] = [(q, 5.0)]
    for part in re.split(r"[\s,，。；;、]+", q):
        if part and part != q:
            out.append((part, 4.0))
    if len(q) >= 4 and re.search(r"[\u4e00-\u9fff]", q):
        for i in range(len(q) - 1):
            pair = q[i:i + 2]
            if re.fullmatch(r"[\u4e00-\u9fff]{2}", pair):
                out.append((pair, 1.2))
    best: dict[str, float] = {}
    for term, weight in out:
        best[term] = max(best.get(term, 0.0), weight)
    return sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:24]


def _memory_score(m: dict, terms: list[tuple[str, float]]) -> float:
    if terms:
        summary = str(m.get("summary", "")).lower()
        detail = str(m.get("detail", "")).lower()
        score = 0.0
        for term, weight in terms:
            if term in summary:
                score += weight
            if term in detail:
                score += weight * 0.4
        if score <= 0:
            return 0.0
    else:
        score = 1.0
    return score + _memory_importance(m)


def touch_memories(ids) -> None:
    """记录命中：use_count +1、last_used_at 更新，供 Top-K 排序用。"""
    wanted = {str(i) for i in (ids or []) if i}
    if not wanted:
        return
    items = load_memories()
    now = time.time()
    changed = False
    for m in items:
        if str(m.get("id", "")) in wanted:
            m["last_used_at"] = now
            m["use_count"] = int(m.get("use_count") or 0) + 1
            changed = True
    if changed:
        _save_json(MEMORY_FILE, items)


def _is_tool_list_memory(m: dict) -> bool:
    """认一眼“工具清单”类记忆：无工具的大脑看到它就会照念不存在的工具。"""
    blob = f"{m.get('summary', '')} {m.get('detail', '')}"
    if "工具清单" in blob:
        return True
    return sum(1 for t in TOOLS if t["function"]["name"] in blob) >= 5


def _her_memory_nudge(text: str, limit: int = 3,
                      max_chars: int = 400) -> str:
    """根据当前输入挑出相关记忆，作为会话召回提示。"""
    items = load_memories()
    if not items or not str(text or "").strip():
        return ""
    terms = _memory_terms(str(text))
    scored = [(m, _memory_score(m, terms)) for m in items]
    scored = [(m, s) for m, s in scored if s > 0]
    scored.sort(key=lambda p: p[1], reverse=True)
    top = [m for m, _ in scored[:limit]]
    if not top:
        return ""
    lines, used = [], 0
    for m in top:
        label = MEMORY_CATEGORY_NAMES.get(m.get("category", ""), "")
        line = f"- {label}：{m.get('summary', '')}"
        if m.get("detail"):
            line += f"（{m['detail']}）"
        line = line[:160]
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
    if not lines:
        lines = []
    # 主动召回相关历史对话（改进：search_conversation 主动化）
    try:
        turns = load_conversation_turns()
        hits = []
        for t in turns:
            content = str(t.get("content", ""))
            if content and any(str(term[0] if isinstance(term, tuple) else term)
                             in content.lower() for term in terms):
                hits.append(t)
        hits = hits[-2:]
        for t in hits:
            role = "用户" if t.get("role") == "user" else "助手"
            snippet = str(t.get("content", ""))[:120]
            line = f"- 历史{role}：{snippet}"
            if used + len(line) <= max_chars:
                lines.append(line)
                used += len(line)
    except Exception:  # noqa: BLE001
        pass
    profile = load_assistant_profile()
    if profile:
        snippet = profile[:200].replace("\n", "；")
        line = f"- 用户画像：{snippet}"
        if used + len(line) <= max_chars:
            lines.append(line)
    if not lines:
        return ""
    return ("\n\n相关记忆提示（回答时可参考）：\n"
            + "\n".join(lines))


def memory_digest(limit: int = 12, max_chars: int = 1200, tool_hint: bool = True) -> str:
    """把记住的信息压成一小段拼进系统提示，避免模型回答“没有记忆”。"""
    items = load_memories()
    if not items:
        return ""
    if not tool_hint:
        items = [m for m in items if not _is_tool_list_memory(m)]
    items = sorted(items, key=_memory_importance, reverse=True)[:limit]
    lines, used = [], 0
    for m in items:
        label = MEMORY_CATEGORY_NAMES.get(m.get("category", ""), "")
        line = f"- {label}：{m.get('summary', '')}"
        if m.get("detail"):
            line += f"（{m['detail']}）"
        line = line[:180]
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    head = ("\n\n你记住的信息（可直接拿来回答；要看全部或按关键词搜索用 recall_memory）：\n"
            if tool_hint else
            "\n\n你记住的信息（可直接拿来回答）：\n")
    return head + "\n".join(lines)


CONVERSATION_TURNS_FILE = os.path.join(DATA_DIR, "conversation_turns.json")
CONVERSATION_SUMMARY_FILE = os.path.join(DATA_DIR, "conversation_summary.txt")


def load_conversation_turns() -> list:
    data = _load_json(CONVERSATION_TURNS_FILE, [])
    return data if isinstance(data, list) else []


def save_conversation_turns(turns: list) -> None:
    _save_json(CONVERSATION_TURNS_FILE, turns[-80:])


def append_conversation_turn(user_text: str, assistant_reply: str) -> None:
    user_text = str(user_text or "").strip()
    assistant_reply = str(assistant_reply or "").strip()
    if not user_text and not assistant_reply:
        return
    turns = load_conversation_turns()
    now = time.time()
    if user_text:
        if not (turns and turns[-1].get("role") == "user"
                and turns[-1].get("content") == user_text[:2000]):
            turns.append({"role": "user", "content": user_text[:2000], "ts": now})
    if assistant_reply:
        if not (turns and turns[-1].get("role") == "assistant"
                and turns[-1].get("content") == assistant_reply[:2000]):
            turns.append({"role": "assistant", "content": assistant_reply[:2000],
                          "ts": now})
    save_conversation_turns(turns)


def load_conversation_summary() -> str:
    try:
        if os.path.isfile(CONVERSATION_SUMMARY_FILE):
            with open(CONVERSATION_SUMMARY_FILE, "r", encoding="utf-8") as fh:
                return fh.read().strip()
    except (OSError, UnicodeError):
        pass
    return ""


def save_conversation_summary(text: str) -> None:
    text = str(text or "").strip()[:4000]
    try:
        os.makedirs(os.path.dirname(CONVERSATION_SUMMARY_FILE), exist_ok=True)
        with open(CONVERSATION_SUMMARY_FILE, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


def conversation_digest(max_chars: int = 1800) -> str:
    summary = load_conversation_summary()
    if not summary:
        return ""
    return "\n\n历史对话摘要（可直接拿来回答；提到过去项目/决定时优先参考）：\n" + summary[:max_chars]


def _compress_text_for_summary(messages_slice: list) -> str:
    lines = []
    for m in messages_slice:
        role = m.get("role", "")
        content = m.get("content") or ""
        if role == "tool":
            lines.append(f"工具结果: {str(content)[:500]}")
        elif role in ("user", "assistant"):
            text = str(content).strip()
            if text:
                lines.append(f"{role}: {text[:1000]}")
        if m.get("tool_calls"):
            names = [str(tc.get("function", {}).get("name", ""))
                     for tc in m["tool_calls"]]
            lines.append(f"assistant tool_calls: {', '.join(names)}")
    return "\n".join(lines)


def compress_conversation(messages: list, brain, keep_recent: int = 12) -> None:
    """把过旧的历史压成摘要，避免上下文无限增长并保留跨会话记忆。"""
    if len(messages) <= keep_recent + 1:
        return
    cut = len(messages) - keep_recent
    while cut < len(messages) and messages[cut].get("role") != "user":
        cut += 1
    if cut >= len(messages) - 1:
        return
    dropped = messages[1:cut]
    transcript = _compress_text_for_summary(dropped)
    if transcript.strip():
        try:
            tmp = [{"role": "system",
                    "content": "你是对话摘要助手。请用中文输出简洁摘要。"},
                   {"role": "user",
                    "content": ("请把以下对话压缩成简洁摘要，保留项目名、文件路径、"
                                "决定、承诺、未完成事项、用户偏好和关键事实；不要编造。只输出摘要。\n\n"
                                + transcript[-12000:])}]
            msg = brain.chat(tmp, [])
            new_summary = str(msg.get("content") or "").strip()
        except Exception:  # noqa: BLE001
            new_summary = ""
        if not new_summary:
            new_summary = transcript[:800]
        old = load_conversation_summary().strip()
        if new_summary and new_summary in old:
            new_summary = ""
        if old and new_summary:
            combined = old + "\n" + new_summary
            if len(combined) > 3000:
                try:
                    tmp2 = [{"role": "system",
                             "content": "你是对话摘要助手。"},
                            {"role": "user",
                             "content": ("请把以下摘要合并压缩，保留关键事实。\n\n"
                                        + combined)}]
                    msg2 = brain.chat(tmp2, [])
                    combined = str(msg2.get("content") or combined[:3000]).strip()
                except Exception:  # noqa: BLE001
                    combined = combined[-3000:]
            save_conversation_summary(combined)
        elif new_summary:
            save_conversation_summary(new_summary)
    del messages[1:cut]


def _dedupe_identifier_list(text: str) -> str:
    """模型偶尔把工具名清单写两遍；这类“标识符列表”存之前先去重。"""
    parts = [p.strip() for p in re.split(r"[,，、;；\n]+", str(text or ""))]
    parts = [p for p in parts if p]
    if len(parts) < 6:
        return text
    ident = sum(1 for p in parts if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p))
    if ident < len(parts) * 0.5:
        return text
    seen = set()
    out = []
    for p in parts:
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return "，".join(out)


def add_memory(category: str, summary: str, detail: str = "",
               source: str = "voice") -> dict:
    """新增或更新一条记忆：同事实去重，超配额时淘汰最冷条目。"""
    summary = (summary or "").strip()[:300]
    if not summary:
        raise ValueError("记忆内容为空")
    if category not in MEMORY_CATEGORIES:
        category = "things_you_love"
    detail = (detail or "").strip()[:600]
    detail = _dedupe_identifier_list(detail)[:600]
    if PRIVATE["on"]:
        # 不留痕：这一轮不写台账，也不写 Hermes，只回一个临时对象给调用方
        log_event("memory_skipped", reason="private_mode")
        return {"id": "", "category": category, "summary": summary,
                "detail": detail, "source": source,
                "created_at": time.time(), "skipped": True}
    items = load_memories()
    now = time.time()
    norm_summary = _norm_memory_text(summary)
    norm_detail = _norm_memory_text(detail)
    item = None
    updated = False
    for existing in items:
        if existing.get("category") != category:
            continue
        if (_norm_memory_text(existing.get("summary", "")) == norm_summary
                or (norm_detail
                    and _norm_memory_text(existing.get("detail", "")) == norm_detail)):
            existing["summary"] = summary
            if detail:
                existing["detail"] = detail
            existing["source"] = source
            existing["updated_at"] = now
            existing.setdefault("use_count", 0)
            item = existing  # 同一条事实：就地更新，不新增
            updated = True
            break
    if item is None:
        item = {"id": f"mem_{int(now * 1000)}", "category": category,
                "summary": summary, "detail": detail, "source": source,
                "created_at": now, "use_count": 0}
        items.append(item)
    # 配额淘汰：同类里按「用得少 + 最久没动」先删
    quota = MEMORY_QUOTA.get(category, 200)
    same = [m for m in items if m.get("category") == category]
    if len(same) > quota:
        same.sort(key=lambda m: (_memory_usage_score(m),
                                 _memory_recency_score(m)))
        drop = {m.get("id") for m in same[:len(same) - quota]}
        items = [m for m in items if m.get("id") not in drop]
        log_event("memory_evicted", category=category, count=len(drop))
    _save_json(MEMORY_FILE, items)
    try:  # 新记忆里出现的人名/产品名立即并入转写词表，不必等重启
        refresh_vocab([item])
    except Exception:  # noqa: BLE001
        pass
    with BUS_LOCK:
        BUS["rememberedShimmer"] = {"id": item["id"], "category": category,
                                    "summary": summary, "at": now}
    return {**item, "updated": updated}


def delete_memory(memory_id: str) -> bool:
    items = load_memories()
    remain = [m for m in items if m.get("id") != memory_id]
    if len(remain) == len(items):
        return False
    _save_json(MEMORY_FILE, remain)
    return True


# ------------------------------------------------ VoiceOS 六项增强的粘合层
def vocab_terms() -> list[str]:
    """当前词表（懒加载一次，之后只读内存；学习后立即落盘）。"""
    if not VOCAB["terms"]:
        data = _load_json(VOCAB_FILE, [])
        if isinstance(data, list):
            VOCAB["terms"] = [str(t) for t in data if str(t).strip()]
    return list(VOCAB["terms"])


def refresh_vocab(new_items: list[dict] | None = None) -> list[str]:
    """统一词表刷新：启动全量、add_memory 增量；只在这里落盘和导出。"""
    source = load_memories() if new_items is None else new_items
    terms = VX.merge_terms(vocab_terms(), VX.learn_terms(source))
    if terms != VOCAB["terms"]:
        VOCAB["terms"] = terms
        _save_json(VOCAB_FILE, terms)
        log_event("vocab_learned", count=len(terms))
    export_ime_terms(terms)  # 同步给灵犀听写纠错
    return terms


def learn_vocab_from_memories() -> list[str]:
    """把记忆台账里的人名/产品名变成转写词表（功能 2）。"""
    return refresh_vocab()


def ime_terms_file() -> str:
    """灵犀听写纠错读取的共享词表路径（与 professional_corrector 保持一致）。"""
    override = os.environ.get("VOICE_HER_TERMS_FILE", "").strip()
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PrisirIME", "her_terms.json")


def export_ime_terms(terms: list[str] | None = None) -> str:
    """把 HER 记忆词表写成共享 JSON，灵犀听写纠错按 mtime 热加载。"""
    items = [str(t).strip() for t in
             (terms if terms is not None else vocab_terms()) if str(t).strip()][:200]
    path = ime_terms_file()
    if PRIVATE["on"]:
        log_event("vocab_export_skipped", reason="private")
        return path
    sig = json.dumps(items, ensure_ascii=False)
    if VOCAB.get("export_sig") == sig and os.path.exists(path):
        return path
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"updated_at": datetime.now().isoformat(timespec="seconds"),
                       "source": "her-memory", "terms": items},
                      fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        VOCAB["export_sig"] = sig
        log_event("vocab_export", count=len(items), path=path)
    except Exception as exc:  # noqa: BLE001
        log_event("vocab_export_failed", error=str(exc)[:120])
    return path


def set_private(on: bool) -> str:
    """不留痕开关（功能 6）：开时不写台账、不写 Hermes、日志去正文。"""
    PRIVATE["on"] = bool(on)
    if PRIVATE["on"]:
        VOCAB["terms"] = VOCAB["terms"] or vocab_terms()
    with BUS_LOCK:
        BUS["private"] = PRIVATE["on"]
    log_event("private_mode", on=PRIVATE["on"])
    return ("好，这一段不留痕：不写记忆、收件箱、画布，也不写日志正文。" if PRIVATE["on"]
            else "好，恢复记录。")


def set_full_access(on: bool) -> str:
    """完全访问授权：开启后跳过命令确认卡片，但保留破坏性黑名单和删除备份。"""
    FULL_ACCESS["on"] = bool(on)
    with BUS_LOCK:
        BUS["full_access"] = FULL_ACCESS["on"]
    _save_access_state()
    log_event("full_access", on=FULL_ACCESS["on"])
    return ("已开启完全访问：命令确认卡片将跳过，仍保留破坏性命令拦截与删除备份。"
            if FULL_ACCESS["on"] else "已关闭完全访问，写操作/风险命令将恢复确认。")


def set_auto_mode(on: bool) -> str:
    """GUI 全自动模式：开启后 computer_click/type 直接执行，her 任务敏感命令跳过确认。"""
    on = bool(on)
    CUA_AUTO["on"] = on
    CUA_AUTO["ts"] = time.time() if on else 0.0
    CUA_STATE["auto"] = on
    with BUS_LOCK:
        BUS["auto"] = on
        BUS["auto_mode"] = on
        BUS["cua_auto"] = on
    _save_access_state()
    try:
        log_event("auto_mode", on=on)
    except Exception:  # noqa: BLE001
        pass
    return ("已开启全自动模式：点击/输入直接执行，her 任务敏感命令不再弹确认。"
            if on else "已关闭全自动模式：点击/输入与 her 任务敏感命令恢复确认。")


_AUTO_ROUTE_ALIASES = frozenset({
    "/os1/auto", "/os1/auto_mode", "/os1/cua_auto", "/os1/automatic",
})


def _is_auto_route(path: str) -> bool:
    return path.rstrip("/") in _AUTO_ROUTE_ALIASES


def _auto_payload() -> dict:
    on = bool(CUA_AUTO["on"])
    return {"auto": on, "auto_mode": on, "cua_auto": on}


STRICT_PRIVACY = {"on": False, "prev_mode": "online"}


def _mode_state_path() -> str:
    for key in ("_MODE_STATE_FILE", "MODE_STATE_FILE"):
        val = globals().get(key)
        if val:
            return str(val)
    d = globals().get("_HER_MEMORY_DIR", RUN_DIR)
    return os.path.join(str(d), "mode_state.json")


def _load_mode_state():
    data = _load_json(_mode_state_path(), None)
    if isinstance(data, dict):
        return data.get("mode") or data.get("name")
    if isinstance(data, str):
        return data
    return None


def _save_mode_state(mode) -> None:
    _save_json(_mode_state_path(), {"mode": str(mode)})


def set_mode(mode, speaker=None, announce: bool = True) -> str:
    """切换在线/混合/离线模式。"""
    mode = str(mode or "").strip().lower()
    aliases = {"online": "online", "hybrid": "hybrid", "offline": "offline",
               "在线": "online", "混合": "hybrid", "离线": "offline",
               "在线模式": "online", "混合模式": "hybrid", "离线模式": "offline"}
    mode = aliases.get(mode, mode)
    if mode not in MODE_LABEL:
        return f"未知模式：{mode}"
    MODE["name"] = mode
    if speaker is not None:
        try:
            if mode == "online":
                restore_saved_voice(speaker)
            elif mode in ("hybrid", "offline"):
                speaker.set_voice("huihui")
        except Exception:  # noqa: BLE001
            pass
    _save_mode_state(mode)
    try:
        log_event("mode_switch", mode=mode)
    except Exception:  # noqa: BLE001
        pass
    if announce and speaker is not None:
        try:
            say_local(speaker, f"已切换到{MODE_LABEL[mode]}", tts=True)
        except Exception:  # noqa: BLE001
            pass
    return f"已切换到{MODE_LABEL[mode]}"


# 对话后端：agent=助手（本地工具/大脑）；
# baidu=百度文心助手（真实 Firefox 驱动 chat.baidu.com）
CHAT_BACKEND = {"name": "agent"}
CHAT_BACKEND_LABEL = {"agent": "助手模式", "baidu": "百度模式"}
BAIDU_CHAT = {"history": []}


def reset_baidu_chat() -> None:
    BAIDU_CHAT["history"].clear()
    try:
        baidu_chat.reset_conversation()
    except Exception:  # noqa: BLE001
        pass


def set_chat_backend(name) -> str:
    """切换对话后端：agent（助手）或 baidu（百度文心助手）。"""
    mode = str(name or "").strip().lower()
    if mode not in CHAT_BACKEND_LABEL:
        return f"未知对话后端：{mode}"
    prev = CHAT_BACKEND["name"]
    CHAT_BACKEND["name"] = mode
    if prev == "baidu" and mode != "baidu":
        try:
            baidu_chat.close_session()
        except Exception:  # noqa: BLE001
            pass
        BAIDU_CHAT["history"].clear()
    elif mode == "baidu":
        reset_baidu_chat()
    else:
        BAIDU_CHAT["history"].clear()
    try:
        log_event("chat_backend", backend=mode)
    except Exception:  # noqa: BLE001
        pass
    if mode == "baidu":
        return ("已切换到百度模式：用真实 Firefox 打开百度文心助手回答，支持连续追问；"
                "说「退出百度模式」回到助手。")
    if prev == "baidu":
        return "已退出百度模式，回到助手。"
    return "已回到助手模式。"


def restore_mode_state(speaker=None):
    """启动时恢复上次保存的模式。"""
    saved = _load_mode_state()
    saved = str(saved or "").strip().lower()
    if saved in MODE_LABEL and saved != MODE["name"]:
        set_mode(saved, speaker=speaker, announce=False)
    return MODE["name"]


def _access_state_path() -> str:
    return os.path.join(RUN_DIR, "access_state.json")


def _load_access_state() -> dict:
    data = _load_json(_access_state_path(), {})
    if isinstance(data, dict):
        return data
    return {}


def _save_access_state() -> None:
    try:
        _save_json(_access_state_path(),
                   {"cua_auto": bool(CUA_AUTO.get("on")),
                    "full_access": bool(FULL_ACCESS.get("on"))})
    except Exception:  # noqa: BLE001
        pass


def restore_access_state() -> None:
    """启动时恢复访问状态。

    信任边界：全自动模式（免确认直接操作 GUI）不跨重启恢复——
    每次会话都从「有界模式」开始，需要时用户重新说「开启全自动」。
    """
    data = _load_access_state()
    if data.get("cua_auto"):
        # 只落事件不落状态：让用户知道上次开过全自动，但本会话不再免确认
        try:
            log_event("auto_mode", on=False, note="restart_reset")
        except Exception:  # noqa: BLE001
            pass
    if data.get("full_access"):
        FULL_ACCESS["on"] = True
        with BUS_LOCK:
            BUS["full_access"] = True



def set_strict_privacy(on: bool, speaker=None, announce: bool = True) -> str:
    """严格隐私模式：离线模型 + 本地 TTS + 私密模式 + 云工具阻断。"""
    on = bool(on)
    STRICT_PRIVACY["on"] = on
    if on:
        STRICT_PRIVACY["prev_mode"] = MODE["name"]
        set_mode("offline", speaker=speaker, announce=False)
        if speaker is not None:
            try:
                speaker.set_voice("local")
            except Exception:  # noqa: BLE001
                pass
        set_private(True)
    else:
        set_private(False)
        prev = str(STRICT_PRIVACY.get("prev_mode") or "online").strip().lower()
        if prev in MODE_LABEL and prev != "offline":
            set_mode(prev, speaker=speaker, announce=False)
    with BUS_LOCK:
        BUS["strict_privacy"] = STRICT_PRIVACY["on"]
    try:
        log_event("strict_privacy", on=STRICT_PRIVACY["on"])
    except Exception:  # noqa: BLE001
        pass
    msg = ("已开启严格隐私模式：本地模型、本地语音、不留痕，云端工具已阻断。"
           if on else "已关闭严格隐私模式。")
    if announce and speaker is not None:
        try:
            say_local(speaker, msg, tts=True)
        except Exception:  # noqa: BLE001
            pass
    return msg


def _local_tts_available() -> bool:
    if shutil.which("espeak-ng"):
        return True
    if shutil.which("piper") and os.environ.get("PIPER_MODEL", "").strip():
        return True
    return False


def local_tts_available() -> bool:
    return _local_tts_available()


def _allowed_recipients() -> list[str]:
    raw = os.environ.get("OS1_ALLOWED_RECIPIENTS", "")
    return [x.strip() for x in raw.split(",") if x.strip()]


def apply_mail_edits(action_id: str, edits: dict) -> str:
    """确认卡可改（功能 4）：改字段 -> 规则校验 -> 重跑双脑复核 -> 刷新卡片。"""
    draft = PENDING_MAIL.get(action_id)
    if not draft:
        return "这张草稿已经不在了。"
    if not edits:
        return "没说要改哪里。"
    updated = VX.apply_edits(draft, edits)
    check = VX.validate_outbound(updated, _allowed_recipients())
    if not check["ok"]:
        log_event("mail_edit_rejected", id=action_id,
                  errors=check["errors"][:3])
        return "改不了：" + "；".join(check["errors"])
    kind = "mail_reply" if updated.get("kind") == "reply" else "mail_send"
    review = review_action(kind, VX.draft_summary(updated), {
        "to": updated.get("to") or [],
        "subject": updated.get("subject") or "",
        "text": updated.get("text") or "",
    })
    PENDING_MAIL[action_id] = updated
    with BUS_LOCK:
        pending = BUS.get("pendingAction")
        if pending and str(pending.get("id")) == action_id:
            pending["summaryLines"] = (
                VX.draft_summary(updated)
                + [_review_line(review),
                   f"已修改：{'、'.join(edits.keys())}"])
            pending["editable"] = VX.draft_editable_values(updated)
            pending["review"] = review
    log_event("mail_edited", id=action_id, fields=list(edits.keys()),
              review_ok=review["ok"])
    return "改好了。确认发送吗？"


def handle_extension_command(text: str) -> str | None:
    """私密模式、听写提示与常见命令短路（功能 5/6）；命中就不进模型。"""
    priv = VX.private_command(text)
    if priv:
        return set_private(priv == "on")
    intent = VX.match_intent(text)
    if not intent:
        return None
    action = intent["action"]
    direct = VX.intent_reply(action)
    if direct:
        return direct
    if action == "undo":
        return "现在没有可撤销的刚做完的操作。"
    if action.startswith("surface:"):
        surface = action.split(":", 1)[1]
        with BUS_LOCK:
            BUS["activeSurface"] = surface
        labels = {"memory": "记忆账本", "inbox": "收件箱", "connectors": "连接器"}
        return f"已打开{labels.get(surface, surface)}。"
    if action == "dictation":
        return "听写默认用灵犀右 Alt；HER 听写已不占全局热键，接口仍然可用。"
    return None


DICTATION_STYLES = {
    "email": "写成可直接发送的邮件正文，语气自然，2-3 句；不要写称呼和落款。",
    "message": "写成一条适合微信/IM 发送的短消息，简洁口语，不要分点。",
    "notes": "写成适合记在笔记里的条目，保留要点，可有一行短标题，不要 Markdown 符号。",
    "plain": "写成干净的一段话，去掉口头语和重复。",
}
DICTATION_REWRITE_PROMPT = (
    "把下面这段语音转写整理成{kind}。只输出整理后的正文，不要解释、不要引号、不要加标题；"
    "保留原意、数字、时间、人名，不补充新信息；{style}\n原文：{text}")


def _brain_text(brain, prompt: str, timeout: float) -> dict:
    """在后台线程里问一次模型，超时就放弃（不让听写卡住）。"""
    box: dict = {}

    def work() -> None:
        try:
            box["msg"] = brain.chat([{"role": "user", "content": prompt}], [], 360)
        except Exception as exc:  # noqa: BLE001
            box["err"] = exc

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(max(0.1, timeout))
    if th.is_alive():
        box["timeout"] = True
    return box


def rewrite_dictation(text: str, register: str, brain=None) -> tuple[str, str]:
    """按场景改写（功能 3）：模型改写，失败/超时/不留痕时退回规则整理。"""
    rules = VX.format_dictation(text, register)
    base = rules["text"]
    if not base:
        return "", "empty"
    disabled = os.environ.get("OS1_DICTATION_REWRITE", "0").lower() not in (
        "1", "on", "true", "yes")
    if PRIVATE["on"] or disabled:
        return base, "rules"
    brain = brain or ACTIVE_BRAIN.get("brain")
    if brain is None or len(base) < 6:
        return base, "rules"
    prompt = DICTATION_REWRITE_PROMPT.format(
        kind={"email": "邮件", "message": "即时消息",
              "notes": "笔记", "plain": "一段话"}.get(register, "一段话"),
        style=DICTATION_STYLES.get(register, DICTATION_STYLES["plain"]),
        text=base)
    t0 = time.time()
    box = _brain_text(brain, prompt,
                      float(os.environ.get("OS1_DICTATION_REWRITE_TIMEOUT", "12")))
    out = str((box.get("msg") or {}).get("content") or "").strip()
    out = re.sub(r"^```[A-Za-z]*\s*|\s*```$", "", out).strip()
    out = re.sub(r"^(整理后|改写后|结果|正文)[:：]\s*", "", out).strip()
    out = out.strip("“”\"'` \n")
    if not out or len(out) < 2 or len(out) > max(300, len(base) * 3):
        if box.get("err") or box.get("timeout"):
            log_event("dictation_rewrite_failed", register=register,
                      timeout=bool(box.get("timeout")),
                      error=str(box.get("err"))[:120])
        return base, "rules"
    log_event("dictation_rewrite", register=register, mode="model",
              wall_s=round(time.time() - t0, 1), chars=len(out))
    return out, "model"


def dictation_turn(a, speaker=None) -> dict:
    """全局听写（功能 1+3）：录音 -> 转写 -> 按场景改写 -> 打进开始时的窗口。"""
    if not TURN_LOCK.acquire(blocking=False):
        return {"ok": False, "reason": "busy"}
    try:
        ui_set("listening")
        bus_run_start("听写…")
        target = VX.foreground_window()  # 先记住用户按热键时所在的窗口
        title = VX.foreground_title()
        register = VX.detect_register(title)
        try:
            heard = record_and_transcribe(
                input_device=getattr(a, "input_device", None))
        except Exception as exc:  # noqa: BLE001
            bus_run_done("听写出错")
            log_event("dictation_error", error=str(exc)[:200])
            return {"ok": False, "error": str(exc)[:200]}
        if not heard:
            bus_run_done("没听清")
            return {"ok": False, "reason": "empty"}
        text, source = rewrite_dictation(heard, register)
        focused = VX.focus_window(target)
        injected = VX.inject_text(text)
        ok = bool(injected.get("ok"))
        where = title[:24] or "当前窗口"
        bus_run_done(f"听写 -> {register} ({source})")
        ui_set(add={"role": "assistant",
                    "text": (f"已输入到「{where}」：{text[:50]}" if ok else
                             f"没能打进光标（{injected.get('reason') or '未知原因'}），"
                             f"目标窗口：{where}")})
        log_event("dictation", register=register, chars=len(text),
                  app=title[:60], ok=ok, cleaned=len(VX.format_dictation(heard, register)["removed"]),
                  rewrite=source, focus_restored=focused,
                  reason=injected.get("reason"))
        if speaker is not None and getattr(a, "dictation_say", False):
            say_local(speaker, "好了" if ok else "没打进去", tts=True)
        return {"ok": ok, "text": text, "register": register,
                "rewrite": source, "chars": len(text), "app": title,
                "focus_restored": focused, "mode": injected.get("mode"),
                "reason": injected.get("reason")}
    finally:
        _release_turn()


def load_inbox() -> list:
    items = _load_json(INBOX_FILE, [])
    if not isinstance(items, list):
        return []
    active = [m for m in items
              if m.get("status", "active") not in ("archived", "trashed")]
    active.sort(key=lambda m: m.get("received_at_ts", 0), reverse=True)
    for idx, item in enumerate(active, 1):
        item["number"] = idx
    return active


def add_inbox(sender: str, subject: str, snippet: str = "",
              category: str = "note", vip: bool = False,
              keeper_score: float = 0.6) -> dict:
    items = _load_json(INBOX_FILE, [])
    if not isinstance(items, list):
        items = []
    item = {"id": f"msg_{int(time.time() * 1000)}",
            "number": 0,
            "sender": (sender or "本地提醒").strip()[:60],
            "subject": (subject or "").strip()[:120],
            "snippet": (snippet or "").strip()[:400],
            "received_at": "刚刚", "received_at_ts": time.time(),
            "keeper_score": max(0.0, min(1.0, float(keeper_score))),
            "is_vip": bool(vip), "category": (category or "note")[:20],
            "status": "active"}
    if PRIVATE["on"]:
        log_event("inbox_write_skipped", reason="private")
        return {**item, "status": "skipped", "skipped": True}
    items.append(item)
    _save_json(INBOX_FILE, items)
    return item


def _sync_mail_status(item: dict, action: str) -> None:
    item_id = str(item.get("id") or "")
    if not item_id.startswith("agentmail_"):
        return
    mid = item_id[len("agentmail_"):]
    try:
        if action == "trash":
            agentmail_label(mid, add=["trash"])
        elif action == "archive":
            agentmail_label(mid, add=["archive"])
            archived = load_archived_mail()
            archived.add(item_id)
            save_archived_mail(archived)
        elif action == "open":
            agentmail_label(mid, add=["read"], remove=["unread"])
    except Exception as exc:  # noqa: BLE001
        print(f"[AgentMail] {action} 同步失败: {str(exc)[:160]}", flush=True)


def inbox_action(action: str, payload: dict | None = None) -> None:
    payload = payload or {}
    if PRIVATE["on"]:
        log_event("inbox_action_skipped", action=action)
        return
    if action == "refresh":
        try:
            refresh_inbox_mail()
        except Exception as exc:  # noqa: BLE001
            print(f"[AgentMail] 刷新失败: {str(exc)[:200]}", flush=True)
        return
    items = _load_json(INBOX_FILE, [])
    if not isinstance(items, list):
        return
    active = load_inbox()
    if action == "trash_newsletters":
        for m in items:
            if m.get("category") == "newsletter" or m.get("keeper_score", 1) < 0.35:
                m["status"] = "trashed"
                _sync_mail_status(m, "trash")
    elif action in ("archive", "trash", "open"):
        try:
            number = int(payload.get("number", 0))
        except (TypeError, ValueError):
            number = 0
        target = next((m for m in active if m.get("number") == number), None)
        if target:
            _sync_mail_status(target, action)
            for m in items:
                if m.get("id") == target.get("id"):
                    m["status"] = {"archive": "archived", "trash": "trashed",
                                   "open": "opened"}[action]
    _save_json(INBOX_FILE, items)


def set_canvas(title: str, subtitle: str, items: list) -> dict:
    options = []
    for it in (items or [])[:4]:
        if isinstance(it, str):
            it = {"title": it, "subtitle": ""}
        if not isinstance(it, dict):
            continue
        t = str(it.get("title") or "").strip()[:80]
        if not t:
            continue
        options.append({"title": t,
                        "subtitle": str(it.get("subtitle") or "")[:200],
                        "speakablePhrase": t})
    cards = []
    if options:
        cards.append({"kind": "ComparisonCard",
                      "id": f"cmp_{int(time.time())}",
                      "title": (title or "对比")[:80],
                      "subtitle": (subtitle or "")[:160],
                      "options": options})
    canvas = {"title": (title or "刚刚创建")[:80],
              "subtitle": (subtitle or "")[:160],
              "cards": cards, "createdAt": time.time()}
    with BUS_LOCK:
        BUS["canvas"] = canvas
    if PRIVATE["on"]:
        log_event("canvas_private", cards=len(cards))
        return canvas
    _save_json(CANVAS_FILE, canvas)
    return canvas


def cua_activity(title: str, detail: str, status: str = "done") -> None:
    with BUS_LOCK:
        CUA_STATE["recent"].append({
            "id": f"cua_{int(time.time() * 1000)}", "source": "your_computer",
            "title": title, "detail": detail, "status": status,
            "created_at": time.time()})
        del CUA_STATE["recent"][:-10]


def _asr_online() -> bool:
    now = time.time()
    if now - _HEALTH_CACHE["ts"] > 5:
        _HEALTH_CACHE["ok"] = bool(http_health(timeout=0.6))
        _HEALTH_CACHE["ts"] = now
    return _HEALTH_CACHE["ok"]


def _resolution() -> str:
    if os.name != "nt":
        for cmd in ("xrandr", "xdpyinfo"):
            path = shutil.which(cmd)
            if not path:
                continue
            try:
                out = subprocess.run([path], capture_output=True, text=True,
                                     timeout=5, env=_gui_env())
            except Exception:  # noqa: BLE001
                continue
            text = (out.stdout or "") + (out.stderr or "")
            m = re.search(r"(\d+)x(\d+)", text)
            if m:
                return f"{m.group(1)}x{m.group(2)}"
        return "unknown"
    try:
        import ctypes  # noqa: PLC0415
        u = ctypes.windll.user32
        return f"{u.GetSystemMetrics(0)}x{u.GetSystemMetrics(1)}"
    except Exception:  # noqa: BLE001
        return "unknown"


def bus_run_start(label: str) -> str:
    with BUS_LOCK:
        BUS["seq"] += 1
        BUS["runs"].append({"id": f"run_{BUS['seq']}", "label": label,
                            "status": "running", "created_at": time.time()})
        del BUS["runs"][:-12]
        return BUS["runs"][-1]["id"]


def bus_run_update(label: str) -> None:
    with BUS_LOCK:
        if BUS["runs"]:
            BUS["runs"][-1]["label"] = label


def bus_run_done(label: str | None = None) -> None:
    with BUS_LOCK:
        if BUS["runs"]:
            if label:
                BUS["runs"][-1]["label"] = label
            BUS["runs"][-1]["status"] = "done"


def _bus_bg_runs() -> list[dict]:
    """后台桌面任务和后台进程作为 running work，驱动界面 working 状态。"""
    extra: list[dict] = []
    try:
        with _HER_BG_TASK_LOCK:
            jobs = list(_HER_BG_TASKS.values())
        for job in jobs:
            if job.get("status") in ("running", "cancelling"):
                extra.append({
                    "id": f"desk_{job.get('id', '')}",
                    "label": f"桌面任务：{str(job.get('goal') or '')[:48]}",
                    "status": "running",
                    "created_at": float(job.get("started_ts") or time.time()),
                })
    except Exception:  # noqa: BLE001
        pass
    try:
        with _BG_LOCK:
            items = list(_BG_PROCS.items())
        for key, info in items:
            proc = info.get("proc")
            if proc is None:
                alive = _pid_running(info.get("pid"))
            else:
                try:
                    alive = proc.poll() is None
                except Exception:  # noqa: BLE001
                    alive = False
            if alive:
                extra.append({
                    "id": f"bgproc_{key}",
                    "label": f"后台进程 {key}：{str(info.get('command') or '')[:48]}",
                    "status": "running",
                    "created_at": float(info.get("started") or time.time()),
                })
    except Exception:  # noqa: BLE001
        pass
    return extra


def bus_snapshot() -> dict:
    """os1-her 数据总线快照：真实填充 runs / connectors / herComputer。"""
    bg_runs = _bus_bg_runs()
    with BUS_LOCK:
        runs = ([dict(r) for r in BUS["runs"][-8:]] + bg_runs)[-12:]
        surface = BUS["activeSurface"]
        voice_key = _voice_key_for_id(str(BUS["voice"] or ""))
        voice_speed = float(VOICE_UI.get("speed") or 1.0)
        voice_temp = float(VOICE_UI.get("temperature") or 0.7)
        pending = BUS.get("pendingAction")
        canvas = BUS.get("canvas")
        code_panel = BUS.get("codePanel")
        shimmer = BUS.get("rememberedShimmer")
        if shimmer and time.time() - shimmer.get("at", 0) > 4:
            BUS["rememberedShimmer"] = None
            shimmer = None
        cua_connected = CUA_STATE["connected"]
        cua_status = CUA_STATE["status"]
        cua_recent = [dict(x) for x in CUA_STATE["recent"][-8:]]
    memories = load_memories()
    inbox = load_inbox()
    if not isinstance(canvas, dict):
        canvas = _load_json(CANVAS_FILE, None)
    if not isinstance(canvas, dict):
        canvas = None
    asr_ok = _asr_online()
    edge_ok = _edge_tts_available()
    try:
        from web_ui_patch import web_patch_status as _wps
        _web_patch = _wps(OS1_DIST)
    except Exception:  # noqa: BLE001
        _web_patch = {"missing": [], "checked": False}
    tesseract_ok = bool(os.environ.get("TESSERACTED_API_KEY"))
    connectors = [
        {"slug": "files", "label": "本机文件", "policy": "read_only",
         "connected": True, "account_label": "用户主目录",
         "spoken_status": "本机文件 · 只读"},
        {"slug": "asr", "label": "ASR 服务", "policy": "read_only",
         "connected": asr_ok, "account_label": "127.0.0.1:8731",
         "spoken_status": "ASR · 本地常驻"},
        {"slug": "tesseracted", "label": "Kolibri 大脑", "policy": "read_only",
         "connected": tesseract_ok, "account_label": "api.tesseracted.com",
         "spoken_status": "Kolibri-1.1 · 只读"},
        {"slug": "edge-tts", "label": "Edge 神经语音", "policy": "read_only",
         "connected": edge_ok, "account_label": voice_key,
         "spoken_status": "Edge 神经语音 · 在线"},
        {"slug": "agentmail", "label": "AgentMail", "policy": "read_only",
         "connected": bool(_env_or_reg("AGENTMAIL_API_KEY")),
         "account_label": _env_or_reg("AGENTMAIL_INBOX") or "yiwei@agentmail.to",
         "spoken_status": "AgentMail · 只读"},
    ]
    activity = [{"id": r["id"], "source": "her_computer", "title": r["label"],
                 "detail": "语音会话", "status": r["status"],
                 "created_at": r.get("created_at") or time.time()}
                for r in runs[-4:]]
    her_health = _her_desktop_health()
    with HER_DESKTOP_LOCK:
        her_recent = [dict(x) for x in HER_DESKTOP_STATE["recent"][-8:]]
    her_activity = (her_recent + activity)[:8]
    return {
        "connected": True,
        "pid": os.getpid(),
        "activeSurface": surface,
        "mood": {"warmth": 0.5, "pace": 0.55, "overwhelm": 0.12,
                 "compactMode": False},
        "runs": runs,
        "canvas": canvas,
        "codePanel": code_panel,
        "pendingAction": pending,
        "undoToast": None,
        "rememberedShimmer": shimmer,
        "memories": memories,
        "connectors": connectors,
        "inbox": inbox,
        "voice": {"voiceKey": voice_key, "speed": round(voice_speed, 2),
                  "temperature": voice_temp, "styleNote": ""},
        "cua": {"connected": cua_connected, "status": cua_status,
                "manifest": {"version": "3", "mode": "bounded",
                             "allowedApps": [k for k, v in CUA_ALLOWED.items() if v],
                             "allowedPaths": [CUA_DIR],
                             "blockedApps": CUA_BLOCKED,
                             "telemetryEnabled": False},
                "recentActivity": cua_recent},
        "herComputer": {"online": her_health["online"],
                        "resolution": her_health["resolution"],
                        "recentActivity": her_activity},
        "visiblePhrases": [],
        "private": PRIVATE["on"],
        "full_access": FULL_ACCESS["on"],
        "auto": CUA_AUTO["on"],
        "auto_mode": CUA_AUTO["on"],
        "cua_auto": CUA_AUTO["on"],
        "strict_privacy": STRICT_PRIVACY["on"],
        "web_patch": _web_patch,
        "vocabulary": {"count": len(vocab_terms()),
                        "terms": vocab_terms()[:20]},
    }
def _her_code_panel_set(path: str = "", content: str = "",
                        diff: object = None, mode: str = "") -> None:
    """记录最近一次代码面板数据，供 os1-her 前端渲染（只读总线）。"""
    try:
        with BUS_LOCK:
            BUS["codePanel"] = {
                "path": str(path or ""),
                "content": str(content or "")[:20000],
                "diff": diff,
                "mode": str(mode or ""),
                "at": time.time(),
            }
    except Exception:  # noqa: BLE001
        pass


def _her_code_panel_get() -> object:
    try:
        with BUS_LOCK:
            return BUS.get("codePanel")
    except Exception:  # noqa: BLE001
        return None


UI_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>灵犀 · 语音助手</title>
<style>
:root{--ink:#3b2b25;--muted:#8c7568}
*{box-sizing:border-box}
body{margin:0;height:100vh;font-family:"Segoe UI","Microsoft YaHei",sans-serif;
 background:radial-gradient(120% 90% at 50% 0%,#fdf3ea 0%,#f0d8c8 45%,#e4bda8 100%);
 color:var(--ink);display:flex;flex-direction:column;align-items:center;overflow:hidden}
header{padding:26px 0 0;text-align:center}
h1{font-size:18px;font-weight:600;letter-spacing:.32em;margin:0;opacity:.72}
#status{margin-top:8px;font-size:13px;color:var(--muted);letter-spacing:.08em}
#orb-wrap{position:relative;width:min(40vh,260px);height:min(40vh,260px);margin:2vh 0 1vh;
 display:grid;place-items:center;flex:0 0 auto}
.ring{position:absolute;border-radius:50%;border:1px solid rgba(201,111,90,.25);
 width:100%;height:100%;animation:breathe 5s ease-in-out infinite}
.ring:nth-child(2){width:78%;height:78%;animation-delay:.6s}
.ring:nth-child(3){width:56%;height:56%;animation-delay:1.2s}
#orb{width:34%;height:34%;border-radius:50%;
 background:radial-gradient(circle at 35% 30%,#ffd9c4,#d97f66 60%,#a9543f);
 box-shadow:0 18px 60px rgba(169,84,63,.35),inset 0 -8px 24px rgba(120,40,25,.35);
 transition:transform .3s ease,box-shadow .3s ease;animation:breathe 3.2s ease-in-out infinite}
@keyframes breathe{0%,100%{transform:scale(1)}50%{transform:scale(1.04)}}
body.listening #orb{box-shadow:0 0 0 14px rgba(201,111,90,.16),0 18px 70px rgba(169,84,63,.5);animation-duration:1.1s}
body.thinking #orb{background:radial-gradient(circle at 35% 30%,#ffe9c9,#d9a066 60%,#a9703f);animation-duration:1.8s}
body.speaking #orb{background:radial-gradient(circle at 35% 30%,#d9eef5,#7fb6c9 60%,#4f8ba0);animation-duration:1.3s}
#chat{width:min(560px,92vw);flex:1 1 0;min-height:0;overflow-y:auto;padding:8px 4px 12px;display:flex;
 flex-direction:column;gap:10px;scrollbar-width:thin}
.msg{max-width:82%;padding:10px 14px;border-radius:16px;font-size:14px;line-height:1.55;
 white-space:pre-wrap;word-break:break-word}
.msg.user{align-self:flex-end;background:#c96f5a;color:#fff;border-bottom-right-radius:4px}
.msg.assistant{align-self:flex-start;background:rgba(255,255,255,.72);
 border:1px solid rgba(201,111,90,.16);border-bottom-left-radius:4px}
.msg.sys{align-self:center;background:transparent;color:var(--muted);font-size:12px}
#talk{width:74px;height:74px;border-radius:50%;border:none;margin:14px 0 26px;cursor:pointer;
 background:#3b2b25;color:#fff;font-size:13px;letter-spacing:.12em;
 box-shadow:0 14px 30px rgba(59,43,37,.28);transition:transform .15s}
#talk:active{transform:scale(.94)}
#talk:disabled{opacity:.4;cursor:default}
#hint{margin:-16px 0 18px;font-size:11px;color:var(--muted)}
</style>
</head>
<body>
<header><h1>灵 犀</h1><div id="status">待命</div></header>
<div id="orb-wrap"><div class="ring"></div><div class="ring"></div><div class="ring"></div><div id="orb"></div></div>
<div id="chat"></div>
<button id="talk">说话</button>
<div id="hint">也可以按 Ctrl+Alt+V 开启连续对话（再按一次结束）</div>
<script>
const labels={idle:'待命 · 点击下方按钮或按 Ctrl+Alt+V',listening:'正在聆听…',thinking:'思考中…',speaking:'正在回答…'};
let lastHistory='';
function escapeHtml(t){return (t||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
async function poll(){
 try{
  const s=await (await fetch('/api/state')).json();
  document.body.className=s.status;
  document.getElementById('status').textContent=labels[s.status]||s.status;
  document.getElementById('talk').disabled=(s.status!=='idle');
  const h=JSON.stringify(s.history||[]);
  if(h!==lastHistory){
   lastHistory=h;
   const box=document.getElementById('chat');
   box.innerHTML=(s.history||[]).map(m=>'<div class="msg '+m.role+'">'+escapeHtml(m.text)+'</div>').join('');
   box.scrollTop=box.scrollHeight;
  }
 }catch(e){document.getElementById('status').textContent='连接中断，请重启助手';}
}
document.getElementById('talk').onclick=()=>fetch('/api/talk',{method:'POST'});
setInterval(poll,600); poll();
</script>
</body></html>
"""


def ui_set(status: str | None = None, add: dict | None = None) -> None:
    with UI_LOCK:
        if status:
            UI_STATE["status"] = status
            if status == "listening":
                UI_STATE["user_line"] = ""
                UI_STATE["agent_line"] = "我在听…"
            elif status == "thinking":
                UI_STATE["agent_line"] = "我想一想…"
        if add:
            item = dict(add)
            hist = UI_STATE["history"]
            if item.get("stream"):
                hist = UI_STATE["history"]
                if (hist and hist[-1].get("role") == "assistant"
                        and hist[-1].get("stream")):
                    hist[-1] = item
                else:
                    hist.append(item)
                    del hist[:-40]
            elif item.get("final"):
                clean = {"role": item.get("role", "assistant"),
                         "text": item.get("text", "")}
                hist = UI_STATE["history"]
                if (hist and hist[-1].get("role") == clean["role"]
                        and hist[-1].get("stream")):
                    hist[-1] = clean
                else:
                    hist.append(clean)
                    del hist[:-40]
            else:
                UI_STATE["history"].append(item)
                del UI_STATE["history"][:-40]
            if item.get("role") == "user":
                UI_STATE["user_line"] = item.get("text", "")
            elif item.get("role") == "assistant":
                UI_STATE["agent_line"] = item.get("text", "")


def local_state_payload() -> dict:
    """本机状态桥：保留 idle，前端据此区分聆听圆环与后台 working。"""
    with UI_LOCK:
        st = str(UI_STATE.get("status") or "idle")
        if st not in ("idle", "listening", "thinking", "speaking"):
            st = "idle"
        try:
            from web_ui_patch import web_patch_status as _wps
            _wp = _wps(OS1_DIST)
        except Exception:  # noqa: BLE001
            _wp = {"missing": [], "checked": False}
        return {
            "agent_state": st,
            "agent_line": UI_STATE.get("agent_line", ""),
            "user_line": UI_STATE.get("user_line", ""),
            "chips": ["开始说话"],
            "web_patch": _wp,
        }


def ui_stream_assistant(text: str) -> None:
    """流式回答的中间文字：更新同一条气泡，不刷屏。"""
    ui_set(add={"role": "assistant", "text": text, "stream": True})


def ui_finish_assistant(text: str) -> None:
    """流式回答定稿：把临时气泡变成最终消息。"""
    ui_set(add={"role": "assistant", "text": text, "final": True})


def load_ui_token(explicit: str = "") -> str:
    """界面访问令牌：命令行 > 环境变量 > runs/voice/ui_token.txt（首次自动生成）。"""
    if explicit.strip():
        return explicit.strip()
    env = os.environ.get("VOICE_UI_TOKEN", "").strip()
    if env:
        return env
    path = os.path.join(RUN_DIR, "ui_token.txt")
    os.makedirs(RUN_DIR, exist_ok=True)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    import secrets  # noqa: PLC0415
    token = secrets.token_urlsafe(24)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def prepare_mail_send(to: list[str], subject: str, text: str) -> str:
    action_id = f"mail_{int(time.time() * 1000)}"
    review = review_action("mail_send",
                           [f"收件人：{', '.join(to)}", f"主题：{subject}",
                            f"正文：{text[:200]}"],
                           {"to": to, "subject": subject, "text": text})
    PENDING_MAIL[action_id] = {"kind": "send", "to": to,
                               "subject": subject, "text": text}
    with BUS_LOCK:
        BUS["pendingAction"] = {
            "id": action_id, "source": "mail",
            "title": "发送这封邮件？",
            "summaryLines": [f"收件人：{', '.join(to)}",
                             f"主题：{subject}",
                             f"正文：{text[:200]}",
                             _review_line(review)],
            "stakes": "shared",
            "review": review,
            "editable": VX.draft_editable_values(PENDING_MAIL[action_id]),
            "options": [{"phrase": "Send it", "choice": "send"},
                        {"phrase": "Cancel", "choice": "cancel"}],
        }
    log_event("mail_pending", id=action_id, pid=os.getpid(),
              review_ok=review["ok"])
    if review["ok"]:
        return "已生成待发送草稿，等待用户确认。请让用户确认发送，不要说已经发送。"
    return (f"已生成待发送草稿，但复核发现问题（{_review_line(review)}）。"
            "请先把问题告诉用户，让用户决定是否仍要发送。")


def prepare_mail_reply(target: dict, text: str) -> str:
    action_id = f"mail_{int(time.time() * 1000)}"
    PENDING_MAIL[action_id] = {
        "kind": "reply",
        "message_id": str(target["id"])[len("agentmail_"):],
        "number": target.get("number"),
        "subject": str(target.get("subject") or ""),
        "text": text,
    }
    review = review_action("mail_reply",  # 回复没有独立收件人，复核时跳过收件人检查
                           [f"回复第 {target.get('number')} 封：{target.get('subject', '')}",
                            f"正文：{text[:200]}"],
                           {"subject": target.get("subject") or "回复",
                            "text": text})
    with BUS_LOCK:
        BUS["pendingAction"] = {
            "id": action_id, "source": "mail",
            "title": "回复这封邮件？",
            "summaryLines": [
                f"第 {target.get('number')} 封：{target.get('subject', '')}",
                f"正文：{text[:200]}",
                _review_line(review)],
            "stakes": "shared",
            "review": review,
            "editable": VX.draft_editable_values(PENDING_MAIL[action_id]),
            "options": [{"phrase": "Send it", "choice": "send"},
                        {"phrase": "Cancel", "choice": "cancel"}],
        }
    log_event("mail_pending", id=action_id, kind="reply", pid=os.getpid(),
              review_ok=review["ok"])
    if review["ok"]:
        return "已生成回复草稿，等待用户确认。请让用户确认发送，不要说已经发送。"
    return (f"已生成回复草稿，但复核发现问题（{_review_line(review)}）。"
            "请先把问题告诉用户，再让用户决定。")


def execute_mail_draft(draft: dict) -> str:
    if draft.get("kind") == "reply":
        agentmail_reply(draft["message_id"], draft["text"])
        label = f"已回复「{draft.get('subject', '')}」"
    else:
        agentmail_send(draft["to"], draft["subject"], draft["text"])
        label = f"已发送给 {', '.join(draft['to'])}"
    log_event("mail_sent", mail_kind=draft.get("kind"), detail=label,
              pid=os.getpid())
    ui_set(add={"role": "assistant", "text": label})
    return label


def handle_cua_pending(text: str) -> str | None:
    """处理界面文字回复对本地 GUI 待确认动作的确认/取消。"""
    with BUS_LOCK:
        pending = BUS.get("pendingAction")
        if not pending or pending.get("source") != "cua":
            return None
        action_id = str(pending.get("id"))
    draft = PENDING_CUA.get(action_id)
    if not draft:
        with BUS_LOCK:
            cur = BUS.get("pendingAction")
            if cur and str(cur.get("id")) == action_id:
                BUS["pendingAction"] = None
        return None
    compact = str(text or "").replace(" ", "").lower()
    confirm_words = ("确认", "确定", "执行", "doit", "do", "yes", "可以", "好吧", "点吧", "按吧")
    cancel_words = ("取消", "算了", "不要", "别动", "cancel", "no")
    if any(w in compact for w in cancel_words):
        with BUS_LOCK:
            cur = BUS.get("pendingAction")
            if cur and str(cur.get("id")) == action_id:
                BUS["pendingAction"] = None
        PENDING_CUA.pop(action_id, None)
        log_event("cua_cancel", id=action_id)
        return "已取消电脑操作"
    if any(w in compact for w in confirm_words):
        with BUS_LOCK:
            cur = BUS.get("pendingAction")
            if cur and str(cur.get("id")) == action_id:
                BUS["pendingAction"] = None
        PENDING_CUA.pop(action_id, None)
        try:
            reply = execute_cua_draft(draft)
        except Exception as exc:  # noqa: BLE001
            reply = f"电脑操作失败：{str(exc)[:160]}"
        log_event("cua_confirm", id=action_id, ok=not reply.startswith("电脑操作失败"))
        return reply
    return None


def handle_mail_pending(text: str) -> str | None:
    with BUS_LOCK:
        pending = BUS.get("pendingAction")
        if not pending or pending.get("source") != "mail":
            return None
        draft = PENDING_MAIL.get(str(pending.get("id")))
        if not draft:
            BUS["pendingAction"] = None
            return None
    compact = text.replace(" ", "").lower()
    log_event("mail_handle", id=str(pending.get("id")), text=text[:40],
              pid=os.getpid())
    edits = VX.parse_mail_edit(text)
    if edits:  # “收件人改成…/主题改成…/正文改成…”：改完再过一遍复核
        return apply_mail_edits(str(pending.get("id")), edits)
    if any(w in compact for w in MAIL_SEND_WORDS):
        try:
            reply = execute_mail_draft(draft)
        except Exception as exc:  # noqa: BLE001
            reply = f"发送失败：{str(exc)[:120]}"
        with BUS_LOCK:
            BUS["pendingAction"] = None
        PENDING_MAIL.pop(str(pending.get("id")), None)
        return reply
    if any(w in compact for w in MAIL_CANCEL_WORDS):
        with BUS_LOCK:
            BUS["pendingAction"] = None
        PENDING_MAIL.pop(str(pending.get("id")), None)
        return "已取消发送"
    return None


def apply_voice_patch(patch: dict) -> dict:
    """原版 Voice 页的预设/滑杆 -> 当前 Edge 神经语音与语速。"""
    global ACTIVE_SPEAKER
    speaker = ACTIVE_SPEAKER
    key = str(patch.get("voiceKey") or "").strip()
    preset = VOICE_PRESETS.get(key)
    if preset:
        voice_id = preset["voiceId"]
        rate = preset["rate"]
    elif key:
        voice_id = key
        rate = None
    else:
        voice_id = speaker.voice_id if speaker is not None else str(BUS["voice"] or "")
        rate = None
    speed = patch.get("speed")
    if isinstance(speed, (int, float)) and float(speed) > 0:
        rate = f"{int(round((float(speed) - 1.0) * 100)):+d}%"
        VOICE_UI["speed"] = round(float(speed), 2)
    temp = patch.get("temperature")
    if isinstance(temp, (int, float)):
        VOICE_UI["temperature"] = round(max(0.0, min(1.0, float(temp))), 2)
    if speaker is not None and voice_id:
        speaker.set_voice(voice_id)
        if rate:
            speaker.rate = rate
    if voice_id:
        with BUS_LOCK:
            BUS["voice"] = voice_id
        saved_key = key or _voice_key_for_id(voice_id)
        _save_json(VOICE_SETTING_FILE, {
            "voiceKey": saved_key, "voiceId": voice_id,
            "rate": rate or (speaker.rate if speaker else "+0%"),
            "speed": VOICE_UI["speed"],
            "temperature": VOICE_UI["temperature"]})
    print(f"[Voice] {key or '-'} -> {voice_id or '-'} "
          f"rate={speaker.rate if speaker else rate or '-'}", flush=True)
    return {"voiceKey": key or _voice_key_for_id(voice_id),
            "voiceId": voice_id,
            "rate": speaker.rate if speaker else (rate or ""),
            "speed": VOICE_UI["speed"],
            "temperature": VOICE_UI["temperature"]}


def restore_saved_voice(speaker) -> None:
    saved = _load_json(VOICE_SETTING_FILE, None)
    if not isinstance(saved, dict):
        saved = _load_json(LEGACY_VOICE_SETTING_FILE, None)
    if not isinstance(saved, dict):
        return
    key = str(saved.get("voiceKey") or "").strip()
    preset = VOICE_PRESETS.get(key)
    voice_id = preset["voiceId"] if preset else str(saved.get("voiceId") or "")
    rate = preset["rate"] if preset else saved.get("rate")
    if not voice_id:
        return
    speaker.set_voice(voice_id)
    if rate:
        speaker.rate = str(rate)
    if isinstance(saved.get("speed"), (int, float)):
        VOICE_UI["speed"] = round(float(saved["speed"]), 2)
    elif rate:
        try:
            VOICE_UI["speed"] = round(
                1.0 + float(str(rate).replace("%", "")) / 100.0, 2)
        except ValueError:
            pass
    if isinstance(saved.get("temperature"), (int, float)):
        VOICE_UI["temperature"] = round(float(saved["temperature"]), 2)
    with BUS_LOCK:
        BUS["voice"] = speaker.voice_id
    saved_key = key if key in VOICE_PRESETS else _voice_key_for_id(speaker.voice_id)
    _save_json(VOICE_SETTING_FILE, {
        "voiceKey": saved_key, "voiceId": speaker.voice_id,
        "rate": speaker.rate, "speed": VOICE_UI["speed"],
        "temperature": VOICE_UI["temperature"]})
    print(f"[Voice] 恢复上次音色 {speaker.voice_id} "
          f"rate={speaker.rate}", flush=True)


def start_ui(port: int, on_talk, token: str = "", on_voice=None,
             on_text=None, on_ptt=None, on_dictation=None) -> None:
    """托管 os1-her 原版界面（构建产物），并暴露本机语音接口（需令牌）。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse
    try:
        from web_ui_patch import ensure_web_ui_patched
        _patched = ensure_web_ui_patched(OS1_DIST)
        if _patched:
            print(f"[UI] 已应用前端语音打断补丁: {_patched}", flush=True)
        try:
            from code_panel_ui_patch import patch_index as _patch_code_panel
            if _patch_code_panel(os.path.join(OS1_DIST, "index.html")):
                print("[UI] 已应用代码面板补丁", flush=True)
        except Exception as _exc:  # noqa: BLE001
            print(f"[UI] 代码面板补丁失败: {_exc}", flush=True)
        try:
            from web_ui_patch import WEB_PATCH_MISSING
            if WEB_PATCH_MISSING:
                print(f"[UI] 页面补丁未命中: {WEB_PATCH_MISSING}", flush=True)
        except Exception:  # noqa: BLE001
            pass
    except Exception as _exc:  # noqa: BLE001
        print(f"[UI] 前端补丁失败: {_exc}", flush=True)

    auth_token = load_ui_token(token)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _set_cookie = False

        def log_message(self, *args):  # noqa: D102
            pass

        def _send(self, code: int, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Referrer-Policy", "no-referrer")
            if self._set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"os1_auth={auth_token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000")
            self.end_headers()
            self.wfile.write(data)

        def _cookies(self) -> dict:
            raw = self.headers.get("Cookie") or ""
            out = {}
            for part in raw.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    out[k] = v
            return out

        def _authorized(self) -> bool:
            q = parse_qs(urlparse(self.path).query)
            if q.get("token", [""])[0] == auth_token:
                self._set_cookie = True
                return True
            return self._cookies().get("os1_auth") == auth_token

        def _deny(self):
            if self.path.startswith(("/api/", "/os1/")):
                self._send(401, '{"error":"unauthorized"}')
            else:
                self._send(401,
                           "<meta charset=utf-8><h3>需要访问令牌</h3>"
                           "<p>请使用带 ?token=... 的完整地址打开。</p>",
                           "text/html; charset=utf-8")

        def _read_json(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}")
            except Exception:  # noqa: BLE001
                return {}

        def _read_json_object(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            if not raw:
                return {}
            try:
                value = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError("invalid JSON body") from exc
            if not isinstance(value, dict):
                raise ValueError("body must be a JSON object")
            return value

        def _read_body_or_400(self):
            try:
                return self._read_json_object()
            except ValueError as exc:
                self._send(400, json.dumps(
                    {"error": str(exc)}, ensure_ascii=False))
                return None

        def _call_and_send(self, fn):
            try:
                result = fn()
                self._send(200, json.dumps(
                    {"ok": True, "result": result}, ensure_ascii=False))
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps(
                    {"error": str(exc)[:200]}, ensure_ascii=False))

        def _validate_task_body(self, body):
            goal = str(body.get("goal") or "").strip()
            if not goal:
                return None, None, "需要任务目标 goal"
            try:
                max_steps = int(body.get("max_steps", 8))
            except (TypeError, ValueError):
                return None, None, "max_steps 必须是 1-20 的整数"
            if max_steps < 1 or max_steps > 20:
                return None, None, "max_steps 必须是 1-20 的整数"
            return goal, max_steps, None

        def _serve_ws(self):
            key = self.headers.get("Sec-WebSocket-Key", "")
            guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            accept = base64.b64encode(
                hashlib.sha1((key + guid).encode()).digest()).decode()
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            self.wfile.flush()
            last = ""
            try:
                while True:
                    snap = bus_snapshot()
                    payload = json.dumps({"type": "snapshot", **snap},
                                         ensure_ascii=False)
                    if payload != last:
                        data = payload.encode()
                        head = bytearray([0x81])
                        n = len(data)
                        if n < 126:
                            head.append(n)
                        elif n < 65536:
                            head.append(126)
                            head += n.to_bytes(2, "big")
                        else:
                            head.append(127)
                            head += n.to_bytes(8, "big")
                        self.wfile.write(bytes(head) + data)
                        self.wfile.flush()
                        last = payload
                    time.sleep(0.8)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.close_connection = True

        def _ws_send(self, opcode: int, payload: bytes, lock):
            head = bytearray([0x80 | opcode])
            n = len(payload)
            if n < 126:
                head.append(n)
            elif n < 65536:
                head.append(126)
                head += n.to_bytes(2, "big")
            else:
                head.append(127)
                head += n.to_bytes(8, "big")
            # 锁和写入都带超时，避免客户端卡住时发送线程永久阻塞。
            if not lock.acquire(timeout=5.0):
                raise TimeoutError("websocket send lock timeout")
            try:
                self.connection.sendall(bytes(head) + payload)
            finally:
                lock.release()

        def _serve_vnc_ws(self):
            """把 noVNC 的 WebSocket 字节流经 SSH 转发到远端 x11vnc。"""
            key = self.headers.get("Sec-WebSocket-Key", "")
            guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            accept = base64.b64encode(
                hashlib.sha1((key + guid).encode()).digest()).decode()
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            self.wfile.flush()
            sock = self.connection
            # 写超时：客户端不读取时 sendall 最多阻塞这么久。
            sock.settimeout(20.0)
            wlock = threading.Lock()
            close_lock = threading.Lock()
            close_sent = threading.Event()

            def send_close():
                with close_lock:
                    if close_sent.is_set():
                        return
                    close_sent.set()
                try:
                    self._ws_send(0x8, b"", wlock)
                except Exception:  # noqa: BLE001
                    pass

            ssh = shutil.which("ssh") or "ssh"
            try:
                proc = subprocess.Popen(
                    [ssh, "-T", "-o", "BatchMode=yes",
                     "-o", "ConnectTimeout=10",
                     "-o", "StrictHostKeyChecking=accept-new",
                     "-p", str(HER_VNC_SSH_PORT),
                     "-W", f"127.0.0.1:{HER_VNC_RFB_PORT}",
                     f"root@{HER_VNC_HOST}"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0)
            except Exception:  # noqa: BLE001
                send_close()
                self.close_connection = True
                return
            stop = threading.Event()
            in_fd = proc.stdin.fileno()
            out_fd = proc.stdout.fileno()
            try:
                os.set_blocking(in_fd, False)
                os.set_blocking(out_fd, False)
            except OSError:
                pass

            # 保留 handshake 后 rfile 中可能已缓冲的字节，后续直接读 socket。
            buf = bytearray()
            try:
                sock.setblocking(False)
                while True:
                    try:
                        part = self.rfile.read1(65536)
                    except (BlockingIOError, InterruptedError, TimeoutError):
                        break
                    if not part:
                        break
                    buf.extend(part)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    sock.settimeout(20.0)
                except OSError:
                    pass

            def read_exact(n: int):
                while len(buf) < n:
                    if stop.is_set() or proc.poll() is not None:
                        return None
                    try:
                        ready, _, _ = select.select([sock], [], [], 0.5)
                    except (OSError, ValueError):
                        return None
                    if not ready:
                        continue
                    try:
                        chunk = sock.recv(min(65536, max(4096, n - len(buf))))
                    except (socket.timeout, TimeoutError, InterruptedError):
                        continue
                    except OSError:
                        return None
                    if not chunk:
                        return None
                    buf.extend(chunk)
                data = bytes(buf[:n])
                del buf[:n]
                return data

            def write_remote(data: bytes) -> bool:
                view = memoryview(data)
                deadline = time.monotonic() + 20.0
                while view:
                    if stop.is_set() or proc.poll() is not None:
                        return False
                    try:
                        _, ready, _ = select.select([], [in_fd], [], 0.5)
                    except (OSError, ValueError):
                        return False
                    if not ready:
                        if time.monotonic() > deadline:
                            return False
                        continue
                    try:
                        written = os.write(in_fd, view)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        return False
                    if written <= 0:
                        return False
                    view = view[written:]
                    deadline = time.monotonic() + 20.0
                return True

            def pump_remote():
                try:
                    while not stop.is_set():
                        try:
                            ready, _, _ = select.select([out_fd], [], [], 0.5)
                        except (OSError, ValueError):
                            break
                        if not ready:
                            if proc.poll() is not None:
                                break
                            continue
                        try:
                            chunk = os.read(out_fd, 32768)
                        except (BlockingIOError, InterruptedError):
                            continue
                        except OSError:
                            break
                        if not chunk:
                            break
                        try:
                            self._ws_send(0x2, chunk, wlock)
                        except Exception:  # noqa: BLE001
                            break
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    stop.set()
                    send_close()
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            pump = threading.Thread(target=pump_remote, daemon=True)
            pump.start()
            try:
                while not stop.is_set():
                    hdr = read_exact(2)
                    if not hdr:
                        break
                    b0, b1 = hdr[0], hdr[1]
                    opcode = b0 & 0x0F
                    masked = bool(b1 & 0x80)
                    length = b1 & 0x7F
                    if length == 126:
                        ext = read_exact(2)
                        if not ext:
                            break
                        length = int.from_bytes(ext, "big")
                    elif length == 127:
                        ext = read_exact(8)
                        if not ext:
                            break
                        length = int.from_bytes(ext, "big")
                    if length > 16 * 1024 * 1024:
                        break
                    mask = read_exact(4) if masked else b""
                    if mask is None or (masked and len(mask) < 4):
                        break
                    data = read_exact(length) if length else b""
                    if data is None:
                        break
                    if masked:
                        data = bytes(b ^ mask[i % 4]
                                     for i, b in enumerate(data))
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        try:
                            self._ws_send(0xA, data, wlock)
                        except Exception:  # noqa: BLE001
                            break
                        continue
                    if opcode == 0xA:
                        continue
                    if opcode in (0x0, 0x1, 0x2) and data:
                        if not write_remote(data):
                            break
            except Exception:  # noqa: BLE001
                pass
            finally:
                stop.set()
                try:
                    proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        pass
                pump.join(timeout=3)
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
                send_close()
                self.close_connection = True

        def _serve_static(self, path: str):
            root = os.path.normpath(OS1_DIST)
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            fp = os.path.normpath(os.path.join(root, rel))
            if not fp.startswith(root):
                self._send(404, '{"error":"forbidden"}')
                return
            if os.path.isdir(fp):
                fp = os.path.join(fp, "index.html")
            if not os.path.isfile(fp):
                fp = os.path.join(root, "index.html")  # SPA 回退
            ext = os.path.splitext(fp)[1].lower()
            mimes = {".html": "text/html; charset=utf-8",
                     ".js": "application/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8",
                     ".json": "application/json",
                     ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
                     ".svg": "image/svg+xml", ".png": "image/png",
                     ".jpg": "image/jpeg", ".ico": "image/x-icon"}
            with open(fp, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", mimes.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Referrer-Policy", "no-referrer")
            if self._set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"os1_auth={auth_token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if not self._authorized():
                self._deny()
                return
            path = self.path.split("?")[0]
            if path.startswith("/os1/events") and "websocket" in (
                    self.headers.get("Upgrade") or "").lower():
                self._serve_ws()
            elif path.startswith("/os1/her-computer/vnc-ws") and "websocket" in (
                    self.headers.get("Upgrade") or "").lower():
                self._serve_vnc_ws()
            elif path in ("/simple", "/simple/"):
                self._send(200, UI_HTML, "text/html; charset=utf-8")
            elif path.startswith("/api/state"):
                with UI_LOCK:
                    payload = json.dumps(UI_STATE, ensure_ascii=False)
                self._send(200, payload)
            elif path.startswith("/os1/local/state"):
                payload = json.dumps(local_state_payload(), ensure_ascii=False)
                self._send(200, payload)
            elif path.startswith("/os1/state"):
                self._send(200, json.dumps(bus_snapshot(), ensure_ascii=False))
            elif path.startswith("/os1/vocab"):
                self._send(200, json.dumps({"terms": vocab_terms()},
                                           ensure_ascii=False))
            elif path.startswith("/os1/private"):
                self._send(200, json.dumps({"private": PRIVATE["on"]},
                                           ensure_ascii=False))
            elif path.startswith("/os1/full_access"):
                self._send(200, json.dumps({"full_access": FULL_ACCESS["on"]},
                                           ensure_ascii=False))
            elif _is_auto_route(path):
                self._send(200, json.dumps(_auto_payload(), ensure_ascii=False))
            elif os.path.isdir(OS1_DIST):
                self._serve_static(path)
            elif path in ("/", "/index.html"):
                self._send(200, UI_HTML, "text/html; charset=utf-8")
            else:
                self._send(404, '{"error":"not found"}')

        def do_POST(self):  # noqa: N802
            if not self._authorized():
                self._deny()
                return
            path = self.path.split("?")[0]
            if path in ("/api/talk", "/os1/local/talk"):
                threading.Thread(target=on_talk, daemon=True).start()
                self._send(200, '{"ok":true}')
            elif path == "/os1/local/voice":
                if not on_voice:
                    self._send(503, '{"error":"voice not ready"}')
                else:
                    body = self._read_json()
                    try:
                        _b64 = str(body.get("audio_b64") or "")
                        print(f"[浏览器] 收到语音请求 b64={len(_b64)}", flush=True)
                        result = on_voice(_b64)
                        print(f"[浏览器] 返回 text={str(result.get('text', ''))[:30]!r} "
                              f"reply={str(result.get('reply', ''))[:40]!r}", flush=True)
                        self._send(200, json.dumps(result, ensure_ascii=False))
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, json.dumps(
                            {"error": str(exc)[:200]}, ensure_ascii=False))
            elif path == "/os1/local/text":
                if not on_text:
                    self._send(503, '{"error":"text not ready"}')
                else:
                    body = self._read_json()
                    try:
                        result = on_text(str(body.get("text") or ""))
                        self._send(200, json.dumps(result, ensure_ascii=False))
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, json.dumps(
                            {"error": str(exc)[:200]}, ensure_ascii=False))
            elif path == "/os1/local/ptt":
                if not on_ptt:
                    self._send(503, '{"error":"ptt not ready"}')
                else:
                    try:
                        result = on_ptt()
                        self._send(200, json.dumps(result, ensure_ascii=False))
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, json.dumps(
                            {"error": str(exc)[:200]}, ensure_ascii=False))
            elif path == "/os1/dictation":
                if not on_dictation:
                    self._send(503, '{"error":"dictation not ready"}')
                else:
                    threading.Thread(target=on_dictation, daemon=True).start()
                    self._send(200, '{"ok":true}')
            elif path == "/os1/private":
                body = self._read_json()
                want = bool(body.get("on"))
                reply = set_private(want)
                self._send(200, json.dumps({"ok": True, "private": PRIVATE["on"],
                                            "reply": reply}, ensure_ascii=False))
            elif path == "/os1/full_access":
                body = self._read_json()
                want = bool(body.get("on"))
                reply = set_full_access(want)
                self._send(200, json.dumps({"ok": True, "full_access": FULL_ACCESS["on"],
                                            "reply": reply}, ensure_ascii=False))
            elif _is_auto_route(path):
                body = self._read_json()
                key = next((k for k in ("on", "auto", "auto_mode", "cua_auto")
                            if k in body), "on")
                reply = set_auto_mode(bool(body.get(key)))
                self._send(200, json.dumps(
                    {"ok": True, **_auto_payload(), "reply": reply},
                    ensure_ascii=False))
            elif path == "/os1/vocab":
                body = self._read_json()
                if body.get("learn"):
                    terms = learn_vocab_from_memories()
                    self._send(200, json.dumps(
                        {"ok": True, "count": len(terms), "terms": terms},
                        ensure_ascii=False))
                else:
                    self._send(200, json.dumps(
                        {"ok": True, "terms": vocab_terms()}, ensure_ascii=False))
            elif path.startswith("/os1/approvals/") and path.endswith("/edit"):
                body = self._read_json()
                action_id = path.split("/")[3]
                reply = apply_mail_edits(action_id, body.get("edits") or body)
                ok = reply.startswith("改好了")
                with BUS_LOCK:
                    pending = BUS.get("pendingAction")
                    current = bool(pending and str(pending.get("id")) == action_id)
                    summary = (pending.get("summaryLines") or []) if current else []
                    editable = (pending.get("editable") or {}) if current else {}
                self._send(200 if ok else 400, json.dumps(
                    {"ok": ok, "reply": reply, "summaryLines": summary,
                     "editable": editable}, ensure_ascii=False))
            elif path in ("/api/shell_confirm", "/os1/local/shell_confirm"):
                body = self._read_json()
                command = str(body.get("command") or "").strip()
                cwd = str(body.get("cwd") or "").strip()
                reason = str(body.get("reason") or "").strip()
                title = str(body.get("title") or "").strip() or "允许执行这条命令吗？"
                try:
                    wait_s = max(5, min(int(body.get("timeout_s") or 120), 300))
                except (TypeError, ValueError):
                    wait_s = 120
                if not command:
                    self._send(400, json.dumps(
                        {"ok": False, "allowed": False, "error": "缺少命令"},
                        ensure_ascii=False))
                    return
                action_id = f"shell_{int(time.time() * 1000)}"
                entry = {"event": threading.Event(), "allow": False,
                         "choice": "", "expired": False}
                PENDING_SHELL[action_id] = entry
                lines = [f"命令：{command[:400]}"]
                if cwd:
                    lines.append(f"目录：{cwd}")
                if reason:
                    lines.append(f"原因：{reason}")
                with BUS_LOCK:
                    BUS["pendingAction"] = {
                        "id": action_id, "source": "shell",
                        "title": title,
                        "summaryLines": lines, "stakes": "computer",
                        "options": [{"phrase": "Allow", "choice": "do"},
                                    {"phrase": "Deny", "choice": "cancel"}],
                    }
                log_event("shell_confirm_pending", id=action_id,
                          reason=reason, pid=os.getpid())
                finished = entry["event"].wait(wait_s)
                PENDING_SHELL.pop(action_id, None)
                if not finished:
                    entry["expired"] = True
                    with BUS_LOCK:
                        cur = BUS.get("pendingAction")
                        if cur and str(cur.get("id")) == action_id:
                            BUS["pendingAction"] = None
                log_event("shell_confirm_result", id=action_id,
                          allowed=bool(entry["allow"]),
                          expired=bool(entry["expired"]), pid=os.getpid())
                self._send(200, json.dumps({
                    "ok": True, "allowed": bool(entry["allow"]),
                    "expired": bool(entry["expired"]),
                    "choice": str(entry.get("choice") or "")},
                    ensure_ascii=False))
            elif path in ("/api/screen_event", "/os1/local/screen_event"):
                body = self._read_json()
                role = str(body.get("role") or "").strip()
                text = str(body.get("text") or "").strip()
                status = str(body.get("status") or "").strip()
                if status in ("idle", "listening", "thinking", "speaking"):
                    ui_set(status)
                if role in ("user", "assistant") and text:
                    ui_set(add={"role": role, "text": text})
                self._send(200, '{"ok":true}')
            elif path in ("/os1/local/playback_done", "/os1/local/audio_done",
                          "/os1/local/speak_done", "/os1/local/played",
                          "/os1/local/announcement_flush"):
                try:
                    _her_playback_done()
                except Exception:  # noqa: BLE001
                    pass
                self._send(200, '{"ok":true}')
            elif path == "/os1/local/interrupt":
                self._send(200, json.dumps(
                    {"ok": True, "message": interrupt_speech()},
                    ensure_ascii=False))
            elif path.startswith("/os1/actions"):
                body = self._read_json()
                target = body.get("target")
                action = str(body.get("action") or "")
                payload = body.get("payload")
                if not isinstance(payload, dict):
                    payload = {}
                if target == "surface" and action:
                    with BUS_LOCK:
                        BUS["activeSurface"] = action
                elif target == "inbox" and action:
                    inbox_action(action, payload)
                elif target == "private" and action:
                    set_private(action == "on")
                elif target == "dictation" and on_dictation:
                    threading.Thread(target=on_dictation, daemon=True).start()
                self._send(200, '{"ok":true}')
            elif path == "/os1/memories/forget":
                body = self._read_json()
                mem_id = str(body.get("memory_id") or "")
                if body.get("confirmed"):
                    delete_memory(mem_id)
                    with BUS_LOCK:
                        BUS["pendingAction"] = None
                else:
                    mem = next((m for m in load_memories()
                                if m.get("id") == mem_id), None)
                    if mem:
                        with BUS_LOCK:
                            BUS["pendingAction"] = {
                                "id": f"forget_{mem_id}",
                                "source": "memory",
                                "title": "忘掉这条记忆？",
                                "summaryLines": [
                                    f"{mem.get('category')} · {mem.get('summary')}"],
                                "stakes": "forget",
                                "runId": mem_id,
                                "options": [
                                    {"phrase": "Yes, forget it", "choice": "forget"},
                                    {"phrase": "Keep it", "choice": "cancel"}],
                            }
                self._send(200, '{"ok":true}')
            elif path == "/os1/memories":
                body = self._read_json()
                summary = str(body.get("summary") or "").strip()
                if summary:
                    add_memory(str(body.get("category") or "things_you_love"),
                               summary, str(body.get("detail") or ""),
                               str(body.get("source") or "manual"))
                self._send(200, '{"ok":true}')
            elif path.startswith("/os1/approvals/") and path.endswith("/respond"):
                body = self._read_json()
                choice = str(body.get("choice") or "")
                with BUS_LOCK:
                    pending = BUS.get("pendingAction")
                edits = body.get("edits")
                if (pending and pending.get("source") == "mail"
                        and isinstance(edits, dict) and edits):
                    reply = apply_mail_edits(str(pending.get("id")), edits)
                    if reply.startswith("改不了"):
                        self._send(400, json.dumps(
                            {"ok": False, "error": reply}, ensure_ascii=False))
                        return
                with BUS_LOCK:
                    BUS["pendingAction"] = None
                if pending and pending.get("source") == "shell":
                    entry = PENDING_SHELL.get(str(pending.get("id")))
                    if entry:
                        entry["allow"] = choice in ("do", "allow", "approve")
                        entry["choice"] = choice
                        entry["event"].set()
                elif pending and pending.get("source") == "cua":
                    draft = PENDING_CUA.pop(str(pending.get("id")), None)
                    if draft and choice == "do":
                        try:
                            execute_cua_draft(draft)
                        except Exception as exc:  # noqa: BLE001
                            ui_set(add={"role": "assistant",
                                        "text": f"电脑操作失败：{str(exc)[:120]}"})
                    elif choice == "cancel":
                        ui_set(add={"role": "assistant", "text": "已取消电脑操作"})
                elif pending and pending.get("source") == "mail":
                    draft = PENDING_MAIL.pop(str(pending.get("id")), None)
                    if draft and choice == "send":
                        try:
                            execute_mail_draft(draft)
                        except Exception as exc:  # noqa: BLE001
                            ui_set(add={"role": "assistant",
                                        "text": f"发送失败：{str(exc)[:120]}"})
                    elif choice == "cancel":
                        ui_set(add={"role": "assistant", "text": "已取消发送"})
                elif pending and choice == "forget" and pending.get("runId"):
                    delete_memory(str(pending["runId"]))
                self._send(200, '{"ok":true}')
            elif path == "/os1/your-computer/revoke":
                with BUS_LOCK:
                    CUA_STATE["connected"] = False
                    CUA_STATE["status"] = "revoked"
                # 紧急停止必须同时退出全自动（同 t_computer_control disable 联动）
                if CUA_AUTO.get("on"):
                    set_auto_mode(False)
                cua_activity("撤销电脑操作", "界面上的紧急停止", status="revoked")
                self._send(200, '{"ok":true}')
            elif path == "/os1/your-computer/enable":
                with BUS_LOCK:
                    CUA_STATE["connected"] = True
                    CUA_STATE["status"] = "ready · bounded"
                cua_activity("启用电脑操作", "有界模式")
                self._send(200, '{"ok":true}')
            elif path == "/os1/her-computer/vnc-session":
                self._send(200, json.dumps(her_vnc_session(),
                                           ensure_ascii=False))
            elif path == "/os1/her-computer/observe":
                try:
                    result = t_her_computer_observe()
                    self._send(200, json.dumps(
                        {"ok": True, "result": result}, ensure_ascii=False))
                except Exception as exc:  # noqa: BLE001
                    self._send(500, json.dumps(
                        {"error": str(exc)[:200]}, ensure_ascii=False))
            elif path == "/os1/her-computer/run_task":
                body = self._read_body_or_400()
                if body is None:
                    return
                goal, max_steps, err = self._validate_task_body(body)
                if err:
                    self._send(400, json.dumps({"error": err},
                                                ensure_ascii=False))
                    return
                self._call_and_send(lambda: t_her_computer_task(
                    goal,
                    max_steps=max_steps,
                    dry_run=bool(body.get("dry_run")),
                    guide=bool(body.get("guide"))))
            elif path == "/os1/her-computer/act":
                body = self._read_body_or_400()
                if body is None:
                    return
                self._call_and_send(lambda: t_her_computer_act(body))
            elif path == "/os1/her-computer/command":
                body = self._read_body_or_400()
                if body is None:
                    return
                command = str(
                    body.get("command") or body.get("cmd")
                    or body.get("script") or "").strip()
                if not command:
                    self._send(400, json.dumps(
                        {"error": "需要命令 command"}, ensure_ascii=False))
                    return
                timeout = body.get("timeout", body.get("timeout_s", 30))
                try:
                    timeout = max(1, min(int(timeout), 120))
                except (TypeError, ValueError):
                    self._send(400, json.dumps(
                        {"error": "timeout 必须是整数"},
                        ensure_ascii=False))
                    return
                self._call_and_send(
                    lambda: t_her_computer_instant_command(
                        command, timeout=timeout))
            elif path == "/os1/her-computer/task-stream":
                body = self._read_body_or_400()
                if body is None:
                    return
                goal, max_steps, err = self._validate_task_body(body)
                if err:
                    self._send(400, json.dumps({"error": err},
                                                ensure_ascii=False))
                    return
                self.send_response(200)
                self.send_header("Content-Type",
                                 "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                def _emit(event, data):
                    try:
                        self.wfile.write(
                            (f"event: {event}\n"
                             f"data: {json.dumps(data, ensure_ascii=False)}\n\n")
                            .encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                def _progress(message):
                    _emit("progress", {"message": str(message)})

                try:
                    result = t_her_computer_task(
                        goal,
                        max_steps=max_steps,
                        dry_run=bool(body.get("dry_run")),
                        guide=bool(body.get("guide")),
                        progress=_progress)
                    _emit("result", {"ok": True, "result": result})
                except Exception as exc:  # noqa: BLE001
                    _emit("error", {"code": "task_error",
                                    "type": type(exc).__name__,
                                    "error": str(exc)[:200]})
                self.close_connection = True
            elif path == "/os1/her-computer/task-start":
                body = self._read_body_or_400()
                if body is None:
                    return
                goal, max_steps, err = self._validate_task_body(body)
                if err:
                    self._send(400, json.dumps({"error": err},
                                                ensure_ascii=False))
                    return
                idempotency_key = str(
                    body.get("idempotency_key") or body.get("idempotency")
                    or body.get("key") or "").strip()
                self._call_and_send(
                    lambda: t_her_computer_task_start(
                        goal, max_steps,
                        idempotency_key=idempotency_key))
            elif path == "/os1/her-computer/task-status":
                body = self._read_body_or_400()
                if body is None:
                    return
                job_id = str(body.get("job_id") or body.get("id") or "").strip()
                self._call_and_send(lambda: t_her_computer_task_status(job_id))
            elif path == "/os1/her-computer/stop":
                body = self._read_body_or_400()
                if body is None:
                    return
                reason = str(body.get("reason") or "user requested stop")
                self._call_and_send(lambda: t_her_computer_stop(reason))
            elif path == "/os1/her-computer/task-cancel":
                body = self._read_body_or_400()
                if body is None:
                    return
                job_id = str(body.get("job_id") or body.get("id") or "").strip()
                self._call_and_send(lambda: t_her_computer_task_cancel(job_id))
            elif path == "/os1/her-computer/permission-scopes":
                body = self._read_body_or_400()
                if body is None:
                    return
                scopes = body.get("scopes", body.get("scope"))
                self._call_and_send(
                    lambda: t_her_computer_permission_scopes(scopes, action="set"))
            elif path.startswith("/os1/"):
                # 连接器策略等写操作：确认接收，避免 404 噪声
                self._read_json()
                self._send(200, '{"ok":true}')
            else:
                self._send(404, '{"error":"not found"}')

        def do_PATCH(self):  # noqa: N802
            if not self._authorized():
                self._deny()
                return
            if self.path.split("?")[0].startswith("/os1/"):
                body = self._read_json()
                if body.get("voiceKey") or body.get("speed"):
                    try:
                        result = apply_voice_patch(body)
                        self._send(200, json.dumps(
                            {"ok": True, **result}, ensure_ascii=False))
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, json.dumps(
                            {"error": str(exc)[:200]}, ensure_ascii=False))
                    return
                self._send(200, '{"ok":true}')
            else:
                self._send(404, '{"error":"not found"}')

    class LocalServer(ThreadingHTTPServer):
        # Windows 下 SO_REUSEADDR 会允许多个进程同时绑定同一端口，必须关掉。
        allow_reuse_address = os.name != "nt"  # Linux 允许复用 TIME_WAIT端口

    srv = LocalServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _UI_ACTIVE["on"] = True
    kind = "os1-her 原版界面" if os.path.isdir(OS1_DIST) else "简易界面（os1 dist 未构建）"
    print(f"对话界面({kind}): http://127.0.0.1:{port}/?token={auth_token}", flush=True)
    print(f"访问令牌已保存: {os.path.join(RUN_DIR, 'ui_token.txt')}", flush=True)


# ---------------------------------------------------------------- PTT 热键
def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+v' -> (fsModifiers, vk)；至少要一个修饰键+一个普通键。"""
    mods, vk = 0, None
    for part in spec.replace(" ", "").lower().split("+"):
        if part in ("ctrl", "control"):
            mods |= 0x0002
        elif part == "alt":
            mods |= 0x0001
        elif part == "shift":
            mods |= 0x0004
        elif part == "win":
            mods |= 0x0008
        elif len(part) == 1 and part.isalpha():
            vk = ord(part.upper())
        elif len(part) == 1 and part.isdigit():
            vk = ord(part)
        elif part[:1] == "f" and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x70 + int(part[1:]) - 1
        else:
            raise ValueError(f"无法识别的热键键名: {part}")
    if not mods or vk is None:
        raise ValueError(f"热键需至少一个修饰键+一个普通键，如 ctrl+alt+v: {spec}")
    return mods, vk


def ptt_turn(a, speaker: Speaker, brain, messages,
             stop_event: threading.Event | None = None) -> str:
    """热键/界面触发的一轮：录音(VAD 自动停) -> 大脑(可带工具) -> TTS。"""
    if not TURN_LOCK.acquire(blocking=False):
        # 上一轮还在说话：再按热键 = 打断朗读
        msg = interrupt_speech()
        print(f"  [热键] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        return "continue"
    try:
        ui_set("listening")
        bus_run_start("聆听…")
        print("  [热键] 请讲…", flush=True)
        log_event("ptt_press")
        try:
            text = record_and_transcribe(
                input_device=a.input_device,
                silence_ms=getattr(a, "silence_ms", 3000))
        except Exception as exc:  # noqa: BLE001
            if stop_event is not None and stop_event.is_set():
                print("  [热键] 已取消录音", flush=True)
                bus_run_done("已结束")
                return "stopped"
            print(f"[ASR 错误] {exc}", flush=True)
            log_event("asr_error", error=str(exc)[:300])
            ui_set(add={"role": "assistant", "text": "录音出错了，请再说一次"})
            bus_run_done("录音出错")
            return "stopped"
        if stop_event is not None and stop_event.is_set():
            print("  [热键] 已取消录音", flush=True)
            log_event("heard", text="", ptt=True, cancelled=True)
            bus_run_done("已结束")
            return "stopped"
        if not text:
            print("  [热键] 未识别到语音", flush=True)
            log_event("heard", text="", ptt=True)
            ui_set(add={"role": "assistant", "text": "我没听清，请再说一次"})
            bus_run_done("没听清")
            say_local(speaker, "我没听清", tts=not a.no_tts)
            return "empty"
        print(f"听到: {text}", flush=True)
        log_event("heard", text=text, ptt=True)
        ui_set(add={"role": "user", "text": text})
        bus_run_update(f"听懂：{text[:18]}")
        pending_reply = (handle_extension_command(text)
                         or handle_mail_pending(text)
                         or handle_cua_pending(text)
                         or handle_offline_command(text)
                                                   or handle_debate_command(text, brain))
        if pending_reply:
            log_event("mail_confirm", text=text, reply=pending_reply)
            ui_set(add={"role": "assistant", "text": pending_reply})
            say_local(speaker, pending_reply, tts=not a.no_tts)
            append_conversation_turn(text, pending_reply)
            bus_run_done("邮件已处理")
            return "continue"
        if is_quit_command(text):
            bus_run_done("已退出")
            say_local(speaker, "好的，语音助手已关闭", tts=not a.no_tts)
            return "quit"
        ui_set("thinking")
        bus_run_update("思考中…")
        screen_desc = describe_screen_context()
        turn_text = text
        if screen_desc:
            turn_text = (f"[当前屏幕：{screen_desc}]\n{text}")
            log_event("screen_context", desc=screen_desc[:200])
        reply = process_turn(
            brain, messages, turn_text, speaker=speaker,
            tts=not a.no_tts, status_cb=ui_set,
            stream_cb=ui_stream_assistant,
            reply_cb=ui_finish_assistant,
            tool_cb=lambda name, _args: bus_run_update(f"调用 {name}"),
        )
        bus_run_done(f"回复：{reply[:18]}")
        append_conversation_turn(text, reply)
        compress_conversation(messages, brain)
        return "continue"
    finally:
        _release_turn()


def hands_free_loop(a, speaker: Speaker, brain, messages,
                    stop: threading.Event) -> None:
    """连续对话：说完自动接着听，不用再按热键。

    停下的时机：再按一次热键、没听到声音、或说“退出”。
    不是真全双工：录音期间停顿自动断句，说话时按热键会先停朗读。
    """
    print("[连续对话] 已开启，再按一次热键结束", flush=True)
    ui_set(add={"role": "assistant", "text": "连续对话已开启，直接说话就行"})
    log_event("hands_free_start", brain=BRAIN_NAME["name"])
    while not stop.is_set():
        result = ptt_turn(a, speaker, brain, messages, stop_event=stop)
        if result == "quit":
            log_event("hands_free_stop", reason="quit")
            return
        if result in ("empty", "stopped"):
            break
        time.sleep(0.2)
    log_event("hands_free_stop", reason="hotkey" if stop.is_set() else "empty")
    print("[连续对话] 已结束", flush=True)
    ui_set(add={"role": "assistant", "text": "连续对话已结束"})


def toggle_hands_free(a, speaker: Speaker, brain, messages) -> None:
    """热键切换：没在跑就开启连续对话，在跑就结束它。"""
    th = HANDS_FREE.get("thread")
    if th is not None and th.is_alive():
        HANDS_FREE["stop"].set()
        cancel_record()
        interrupt_speech()
        print("[连续对话] 收到结束请求", flush=True)
        return
    stop = threading.Event()
    HANDS_FREE["stop"] = stop
    th = threading.Thread(target=hands_free_loop,
                          args=(a, speaker, brain, messages, stop),
                          daemon=True)
    HANDS_FREE["thread"] = th
    th.start()


def voice_turn_reply(speaker: Speaker, brain, messages, text: str,
                     via: str = "browser") -> dict:
    """ASR 拿到文字之后的一轮：待确认动作/离线指令 -> 大脑 -> TTS 音频。

    浏览器录音与主机麦克风两条入口共用，避免逻辑分叉。
    """
    if not text:
        reply = "我没听清，请再说一次"
        ui_set(add={"role": "assistant", "text": reply})
        bus_run_done("没听清")
        return {"text": "", "reply": reply, "audio_b64": "", "mime": ""}
    if is_quit_command(text):
        reply = "好的，语音助手已关闭"
        ui_set(add={"role": "user", "text": text})
        ui_set(add={"role": "assistant", "text": reply})
        bus_run_done("已退出")
        log_event("browser_turn", text=text, reply=reply, audio_bytes=0)
        return {"text": text, "reply": reply, "audio_b64": "", "mime": ""}
    print(f"听到({'浏览器' if via == 'browser' else '本机麦克风'}): {text}", flush=True)
    log_event("heard", text=text, ptt=True, via=via)
    ui_set(add={"role": "user", "text": text})
    bus_run_update(f"听懂：{text[:18]}")
    pending_reply = (handle_extension_command(text)
                         or handle_mail_pending(text)
                     or handle_cua_pending(text)
                     or handle_offline_command(text)
                     or handle_debate_command(text, brain))
    if pending_reply:
        reply = pending_reply
        ui_set(add={"role": "assistant", "text": reply})
        append_conversation_turn(text, reply)
        bus_run_done("邮件已处理")
    else:
        ui_set("thinking")
        bus_run_update("思考中…")
        screen_desc = describe_screen_context()
        turn_text = text
        if screen_desc:
            turn_text = (f"[当前屏幕：{screen_desc}]\n{text}")
            log_event("screen_context", desc=screen_desc[:200])
        reply = process_turn(
            brain, messages, turn_text, speaker=None, tts=False,
            status_cb=ui_set,
            stream_cb=ui_stream_assistant,
            reply_cb=ui_finish_assistant,
            tool_cb=lambda name, _args: bus_run_update(f"调用 {name}"),
        )
        bus_run_done(f"回复：{reply[:18]}")
        append_conversation_turn(text, reply)
        compress_conversation(messages, brain)
    mime = ""
    audio = b""
    try:
        audio, mime = speaker.synth_bytes(reply)
    except Exception as exc:  # noqa: BLE001
        print(f"[远程 TTS 失败，本轮保持静音] {str(exc)[-160:]}", flush=True)
    log_event("browser_turn", text=text, reply=reply,
              audio_bytes=len(audio))
    return {"text": text, "reply": reply,
            "audio_b64": base64.b64encode(audio).decode() if audio else "",
            "mime": mime,
            "voice": speaker.describe()}


def browser_turn(a, speaker: Speaker, brain, messages, audio_b64: str) -> dict:
    """浏览器远程一轮：上传音频 -> ASR -> 大脑 -> 返回文字与 TTS 音频。"""
    if not TURN_LOCK.acquire(blocking=False):
        return {"error": "busy", "text": "", "reply": "", "audio_b64": ""}
    src = os.path.join(RUN_DIR, "browser_in.bin")
    wav = os.path.join(RUN_DIR, "browser_in.wav")
    reply_chars = 0
    try:
        ui_set("listening")
        bus_run_start("聆听(浏览器)…")
        try:
            raw = base64.b64decode(audio_b64)
        except Exception:  # noqa: BLE001
            raw = b""
        if not raw:
            bus_run_done("没收到音频")
            return {"error": "empty_audio", "text": "", "reply": "",
                    "audio_b64": ""}
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(src, "wb") as fh:
            fh.write(raw)
        ff = FFMPEG if os.path.exists(FFMPEG) else "ffmpeg"
        conv = subprocess.run([ff, "-y", "-loglevel", "error", "-i", src,
                               "-ar", "16000", "-ac", "1", wav],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=90)
        if conv.returncode != 0 or not os.path.exists(wav):
            bus_run_done("音频解码失败")
            return {"error": "decode_failed", "text": "", "reply": "",
                    "audio_b64": ""}
        with open(wav, "rb") as fh:
            wav_bytes = fh.read()
        # 过滤浏览器端噪声/误触发：按 30ms 帧找有效语音段，太短/无语音不送 ASR，
        # 避免把底噪送进 ASR 产生幻觉识别和乱回，同时裁掉首尾静音
        try:
            import io as _io
            import wave as _wave
            import numpy as _np
            with _wave.open(_io.BytesIO(wav_bytes), "rb") as _wf:
                _rate = _wf.getframerate() or 16000
                _ch = _wf.getnchannels() or 1
                _sw = _wf.getsampwidth() or 2
                _pcm = _wf.readframes(_wf.getnframes())
            _dur = len(_pcm) / float(_rate * _ch * _sw)
            _x = _np.frombuffer(_pcm, dtype=_np.int16).astype(_np.float32) / 32768.0
            _rms = float(_np.sqrt(_np.mean(_x * _x))) if _x.size else 0.0
            _frame = max(1, int(_rate * 0.03))
            _nf = _x.size // _frame
            _keep = False
            if _nf > 0 and _x.size:
                _fr = _x[:_nf * _frame].reshape(_nf, _frame)
                _frms = _np.sqrt(_np.mean(_fr * _fr, axis=1))
                _floor = float(_np.percentile(_frms, 20))
                _thr = max(0.05, _floor * 2.5)
                _loud = _frms > _thr
                _run = 0
                _best = 0
                _first = -1
                _last = -1
                for _i, _v in enumerate(_loud):
                    if _v:
                        _run += 1
                        if _first < 0:
                            _first = _i
                        if _run >= 10:
                            _best = max(_best, _run)
                            _last = _i
                    else:
                        _run = 0
                if _best >= 10 and _first >= 0 and _last >= 0:
                    _keep = True
                    _a = max(0, _first - 5) * _frame
                    _b = min(_x.size, (_last + 6) * _frame)
                    _trim = _np.clip(_x[_a:_b], -1.0, 1.0)
                    _buf = _io.BytesIO()
                    with _wave.open(_buf, "wb") as _wo:
                        _wo.setnchannels(_ch)
                        _wo.setsampwidth(_sw)
                        _wo.setframerate(_rate)
                        _wo.writeframes((_trim * 32767.0).astype(_np.int16).tobytes())
                    wav_bytes = _buf.getvalue()
            if _dur < 0.4 or _rms < 0.004 or not _keep:
                log_event("browser_audio_skip", duration=round(_dur, 2),
                          rms=round(_rms, 4), speech=_keep)
                print(f"[浏览器音频] 跳过 dur={_dur:.2f}s rms={_rms:.4f} keep={_keep}",
                      flush=True)
                bus_run_done("没听清")
                return {"text": "", "reply": "我没听清，请再说一次",
                        "audio_b64": "", "mime": ""}
        except Exception as _exc:  # noqa: BLE001
            print(f"[浏览器音频] 过滤异常，按原音频继续: {_exc}", flush=True)
        payload = {"audio_b64": base64.b64encode(wav_bytes).decode()}
        req = urllib.request.Request(
            ASR_BASE + "/transcribe", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + asr_token()})
        with urllib.request.urlopen(req, timeout=180) as r:
            text = (json.load(r).get("text") or "").strip()
        result = voice_turn_reply(speaker, brain, messages, text, via="browser")
        reply_chars = len(str(result.get("reply") or ""))
        return result
    except Exception as exc:  # noqa: BLE001
        bus_run_done("出错")
        log_event("browser_error", error=str(exc)[:300])
        return {"error": str(exc)[:200], "text": "", "reply": "",
                "audio_b64": ""}
    finally:
        for p in (src, wav):
            try:
                os.remove(p)
            except OSError:
                pass
        _release_turn(flush=False, reply_chars=reply_chars)


def host_mic_turn(a, speaker: Speaker, brain, messages) -> dict:
    """浏览器麦克风不可用（断网/权限/非安全上下文）时，用本机麦克风补一轮。"""
    if not TURN_LOCK.acquire(blocking=False):
        return {"error": "busy", "text": "", "reply": "", "audio_b64": ""}
    try:
        ui_set("listening")
        bus_run_start("聆听(本机麦克风)…")
        try:
            text = record_and_transcribe(
                input_device=a.input_device,
                silence_ms=getattr(a, "silence_ms", 3000))
        except Exception as exc:  # noqa: BLE001
            print(f"[本机麦克风错误] {exc}", flush=True)
            log_event("asr_error", error=str(exc)[:300])
            bus_run_done("录音出错")
            return {"error": f"asr: {str(exc)[:120]}", "text": "",
                    "reply": "", "audio_b64": ""}
        return voice_turn_reply(speaker, brain, messages, text, via="host")
    except Exception as exc:  # noqa: BLE001
        bus_run_done("出错")
        log_event("host_mic_error", error=str(exc)[:300])
        return {"error": str(exc)[:200], "text": "", "reply": "",
                "audio_b64": ""}
    finally:
        _release_turn()


def text_turn(a, speaker: Speaker, brain, messages, text: str) -> dict:
    """界面里的文字/按钮指令：直接跑一轮，返回文字与 TTS 音频。"""
    if not TURN_LOCK.acquire(blocking=False):
        return {"error": "busy", "text": "", "reply": "", "audio_b64": ""}
    reply = ""
    try:
        text = (text or "").strip()
        if not text:
            return {"error": "empty", "text": "", "reply": "", "audio_b64": ""}
        ui_set("listening")
        ui_set(add={"role": "user", "text": text})
        pending_reply = (handle_extension_command(text)
                         or handle_mail_pending(text)
                         or handle_cua_pending(text)
                         or handle_offline_command(text)
                         or handle_debate_command(text, brain))
        if pending_reply:
            reply = pending_reply
            ui_set(add={"role": "assistant", "text": pending_reply})
            append_conversation_turn(text, pending_reply)
            audio = b""
            mime = ""
            try:
                audio, mime = speaker.synth_bytes(pending_reply)
            except Exception:  # noqa: BLE001
                pass
            return {"text": text, "reply": pending_reply,
                    "audio_b64": base64.b64encode(audio).decode() if audio else "",
                    "mime": mime,
                    "voice": speaker.describe()}
        ui_set("thinking")
        bus_run_start(f"文字：{text[:16]}")
        bus_run_update("思考中…")
        reply = process_turn(
            brain, messages, text, speaker=None, tts=False,
            status_cb=ui_set,
            stream_cb=ui_stream_assistant,
            reply_cb=ui_finish_assistant,
            tool_cb=lambda name, _args: bus_run_update(f"调用 {name}"),
        )
        bus_run_done(f"回复：{reply[:18]}")
        append_conversation_turn(text, reply)
        compress_conversation(messages, brain)
        audio = b""
        mime = ""
        try:
            audio, mime = speaker.synth_bytes(reply)
        except Exception as exc:  # noqa: BLE001
            print(f"[远程 TTS 失败，本轮保持静音] {str(exc)[-160:]}", flush=True)
        log_event("text_turn", text=text, reply=reply, audio_bytes=len(audio))
        return {"text": text, "reply": reply,
                "audio_b64": base64.b64encode(audio).decode() if audio else "",
                "mime": mime,
                "voice": speaker.describe()}
    except Exception as exc:  # noqa: BLE001
        bus_run_done("出错")
        log_event("text_error", error=str(exc)[:300])
        return {"error": str(exc)[:200], "text": "", "reply": "",
                "audio_b64": ""}
    finally:
        _release_turn(flush=False, reply_chars=len(reply))


def open_text_dialog(a, speaker: Speaker, brain, messages) -> None:
    """全局热键唤起的小输入框：打字补充信息，Enter 发送并朗读回答。"""
    if not TEXT_DIALOG_LOCK.acquire(blocking=False):
        return
    try:
        import tkinter as tk  # noqa: PLC0415

        root = tk.Tk()
        root.title("灵犀 · 文字输入")
        root.attributes("-topmost", True)
        root.resizable(False, False)
        width, height = 520, 118
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{width}x{height}+{(sw - width) // 2}+{sh - height - 160}")
        root.configure(bg="#f4e7dd")
        tk.Label(root, text="输入补充信息，Enter 发送，Esc 取消",
                 bg="#f4e7dd", fg="#8c7568",
                 font=("Microsoft YaHei", 9)).pack(anchor="w", padx=14, pady=(10, 2))
        entry = tk.Entry(root, font=("Microsoft YaHei", 13), relief="flat")
        entry.pack(fill="x", padx=14, ipady=7)
        entry.focus_force()

        def close(_event=None):
            root.destroy()

        def send(_event=None):
            text = entry.get().strip()
            root.destroy()
            if not text:
                return
            result = text_turn(a, speaker, brain, messages, text)
            audio_b64 = result.get("audio_b64") or ""
            if not audio_b64:
                return
            tmp = os.path.join(RUN_DIR, "tts_text.mp3")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(base64.b64decode(audio_b64))
                Speaker._play(tmp)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

        entry.bind("<Return>", send)
        root.bind("<Escape>", close)
        root.mainloop()
    except Exception as exc:  # noqa: BLE001
        print(f"[文字输入窗口失败] {exc}", flush=True)
    finally:
        TEXT_DIALOG_LOCK.release()


def launch_realtime_voice() -> None:
    if MODE["name"] == "offline":
        print("[实时语音] 离线模式不可用（需要云端 realtime）", flush=True)
        ui_set(add={"role": "assistant",
                    "text": "离线模式下实时语音不可用，请先切到在线或混合模式"})
        return
    script = os.path.join(HERE, "realtime_voice.py")
    if not os.path.isfile(script):
        print("[实时语音] 缺少 trae/realtime_voice.py", flush=True)
        return
    if not (os.environ.get("BAILIAN_API_KEY", "").strip()
            or os.path.isfile(os.path.join(RUN_DIR, "bailian_key.txt"))):
        msg = "实时语音缺少 BAILIAN_API_KEY：请设环境变量，或写入 runs/voice/bailian_key.txt"
        print(f"[实时语音] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        return
    pid = read_pid(REALTIME_PID_FILE)
    if pid and _pid_alive(pid):
        # 再按一次同一个热键 = 结束会话
        kill_pid(pid)
        clear_pid(REALTIME_PID_FILE)
        msg = "实时语音已结束"
        print(f"[实时语音] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        log_event("realtime_stop")
        return
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    argv = [sys.executable, "-u", script, "--play"]
    if getattr(REALTIME_OPTS, "barge_in", False):
        argv.append("--barge-in")
    try:
        proc = subprocess.Popen(argv, cwd=AGENT_ROOT, creationflags=flags)
        write_pid(REALTIME_PID_FILE, proc.pid)
        msg = ("实时语音已开启：一直听着，按停顿自动接话；"
               f"再按一次 [{ACTIVE_HOTKEY['realtime']}] 结束")
        print(f"[实时语音] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        log_event("realtime_start", barge_in=bool(REALTIME_OPTS["barge_in"]))
    except Exception as exc:  # noqa: BLE001
        print(f"[实时语音] 启动失败: {exc}", flush=True)


def launch_screen_watch(a) -> None:
    """持续看屏（omni realtime 原型）：热键开关，子进程独立跑 WS 会话。"""
    if MODE["name"] == "offline":
        print("[持续看屏] 离线模式不可用（需要云端 omni realtime）", flush=True)
        ui_set(add={"role": "assistant",
                    "text": "离线模式下持续看屏不可用，请先切到在线或混合模式"})
        return
    script = os.path.join(HERE, "screen_realtime_voice.py")
    if not os.path.isfile(script):
        print("[持续看屏] 缺少 trae/screen_realtime_voice.py", flush=True)
        return
    if not (os.environ.get("BAILIAN_API_KEY", "").strip()
            or os.path.isfile(os.path.join(RUN_DIR, "bailian_key.txt"))):
        msg = "持续看屏缺少 BAILIAN_API_KEY：请设环境变量，或写入 runs/voice/bailian_key.txt"
        print(f"[持续看屏] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        return
    pid = read_pid(SCREEN_PID_FILE)
    if pid and _pid_alive(pid):
        kill_pid(pid)
        clear_pid(SCREEN_PID_FILE)
        msg = "持续看屏已结束"
        print(f"[持续看屏] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        log_event("screen_watch_stop")
        return
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    token = load_ui_token(getattr(a, "ui_token", ""))
    argv = [sys.executable, "-u", script, "--play",
            "--fps", str(SCREEN_OPTS["fps"]),
            "--ui-url", f"http://127.0.0.1:{getattr(a, 'ui_port', 8740)}",
            "--ui-token", token]
    try:
        proc = subprocess.Popen(argv, cwd=AGENT_ROOT, creationflags=flags)
        write_pid(SCREEN_PID_FILE, proc.pid)
        msg = ("持续看屏已开启：每秒看一次屏幕并听你说话；"
               f"再按一次 [{ACTIVE_HOTKEY['screen']}] 结束")
        print(f"[持续看屏] {msg}", flush=True)
        ui_set(add={"role": "assistant", "text": msg})
        log_event("screen_watch_start", fps=SCREEN_OPTS["fps"])
    except Exception as exc:  # noqa: BLE001
        print(f"[持续看屏] 启动失败: {exc}", flush=True)


def _hotkey_display(spec: str) -> str:
    """'ctrl+alt+v' -> 'Ctrl+Alt+V'（界面展示用）。"""
    names = {"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt",
             "shift": "Shift", "win": "Win"}
    out = []
    for part in spec.replace(" ", "").split("+"):
        p = part.lower()
        out.append(names.get(p, part.upper() if len(part) <= 2 else part))
    return "+".join(out)


def _pynput_hotkey_spec(spec: str) -> str:
    """把 'ctrl+alt+v' 转成 pynput GlobalHotKeys 的 '<ctrl>+<alt>+v'。"""
    mods = {"ctrl": "<ctrl>", "control": "<ctrl>", "alt": "<alt>",
            "shift": "<shift>", "win": "<cmd>"}
    parts = []
    for part in spec.replace(" ", "").lower().split("+"):
        if part in mods:
            parts.append(mods[part])
        elif len(part) == 1 and (part.isalpha() or part.isdigit()):
            parts.append(part)
        elif part[:1] == "f" and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            parts.append(f"<{part}>")
        else:
            raise ValueError(f"无法识别的热键键名: {part}")
    if not parts:
        raise ValueError(f"无效热键: {spec}")
    return "+".join(parts)


def _start_linux_hotkey(spec: str, on_trigger) -> threading.Thread:
    """X11 全局热键：pynput GlobalHotKeys，行为与 Windows WM_HOTKEY 对齐。

    服务可能在 Xorg 启动前就运行，线程会持续刷新 XAUTHORITY 并等显示就绪再注册。
    """
    stop_event = threading.Event()

    def loop():
        try:
            from pynput import keyboard
        except ImportError:
            sys.path.append("/usr/lib/python3/dist-packages")
            try:
                from pynput import keyboard
            except Exception as exc:  # noqa: BLE001
                print(f"[热键] 无法加载 pynput ({exc})，请在页面点「开始说话」",
                      flush=True)
                return
        try:
            combo = _pynput_hotkey_spec(spec)
        except Exception as exc:  # noqa: BLE001
            print(f"[热键] {exc}", flush=True)
            return
        os.environ.setdefault("DISPLAY", ":0")
        listener = None
        warned = False
        while not stop_event.is_set():
            _xa = _resolve_xauthority()
            if _xa:
                os.environ["XAUTHORITY"] = _xa
            try:
                chk = subprocess.run(
                    ["xdpyinfo"], stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=4)
                if chk.returncode != 0:
                    raise RuntimeError("X display not ready")
                listener = keyboard.GlobalHotKeys({combo: on_trigger})
                listener.start()
                listener.wait()
                print(
                    f"[热键] 已注册 [{spec}]（X11，任意窗口按一次开启连续对话，"
                    f"再按一次结束）", flush=True)
                log_event("hotkey_register", hotkey=spec,
                          backend="pynput", platform="linux")
                break
            except Exception as exc:  # noqa: BLE001
                if listener is not None:
                    try:
                        listener.stop()
                    except Exception:
                        pass
                    listener = None
                if not warned:
                    print(f"[热键] 等待 X 显示以注册 [{spec}]: {str(exc)[:120]}",
                          flush=True)
                    warned = True
                stop_event.wait(1.0)
        else:
            return
        try:
            while not stop_event.is_set():
                stop_event.wait(1.0)
        finally:
            try:
                if listener is not None:
                    listener.stop()
            except Exception:
                pass

    th = threading.Thread(target=loop, daemon=True, name="her-x11-hotkey")
    th.start()
    return th


def _run_ptt_linux(a, speaker: Speaker, brain, messages) -> None:
    """Linux 端：Web UI + X11 全局热键（默认 Ctrl+Alt+V 开启/结束连续对话）。"""
    global ACTIVE_SPEAKER
    ACTIVE_SPEAKER = speaker
    ACTIVE_HOTKEY["ptt"] = a.hotkey
    ACTIVE_HOTKEY["realtime"] = a.realtime_hotkey
    ACTIVE_HOTKEY["screen"] = a.screen_hotkey
    REALTIME_OPTS["barge_in"] = bool(getattr(a, "realtime_barge_in", False))
    ACTIVE_BRAIN["brain"] = brain
    restore_saved_voice(speaker)
    if MODE["name"] == "online":
        restore_mode_state(speaker)
    elif local_brain_active():
        speaker.set_voice("huihui")
    restore_access_state()
    if not a.no_ui:
        with BUS_LOCK:
            BUS["voice"] = speaker.voice_id
        try:
            start_ui(a.ui_port, lambda: ptt_turn(a, speaker, brain, messages),
                     a.ui_token,
                     lambda b64: browser_turn(a, speaker, brain, messages, b64),
                     lambda txt: text_turn(a, speaker, brain, messages, txt),
                     lambda: host_mic_turn(a, speaker, brain, messages),
                     lambda: dictation_turn(a, speaker))
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"界面端口 {a.ui_port} 无法绑定: {exc}")
    with UI_LOCK:
        UI_STATE["agent_line"] = (
            f"我在，点下面的“开始说话”，或按 {_hotkey_display(a.hotkey)} 开启连续对话")
    print(f"语音助手就绪 (brain={a.brain}, voice={speaker.describe()})", flush=True)
    _start_linux_hotkey(
        a.hotkey,
        lambda: toggle_hands_free(a, speaker, brain, messages))
    print(f"Linux 模式：点页面「开始说话」，或按 [{a.hotkey}] 开启连续对话"
          f"（X11 全局热键，再按一次结束）；Ctrl+C 退出", flush=True)
    log_event("ptt_start", hotkey=a.hotkey, brain=a.brain,
              voice=speaker.describe())
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass


def run_ptt(a, speaker: Speaker, brain, messages) -> int:
    """全局热键 PTT：不监听麦克风、不跑 ASR，按下热键才开始一轮，零待机开销。"""
    import sys as _sys
    if _sys.platform != "win32":
        # Linux：X11 全局热键（pynput）+ Web UI
        _run_ptt_linux(a, speaker, brain, messages)
        return 0
    import ctypes
    from ctypes import wintypes

    mods, vk = parse_hotkey(a.hotkey)
    user32 = ctypes.windll.user32
    MOD_NOREPEAT = 0x4000  # 长按不自动重复触发
    WM_HOTKEY, PM_REMOVE = 0x0312, 1
    if not user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk):
        raise SystemExit(f"注册热键 {a.hotkey} 失败（可能被其它程序占用），请用 --hotkey 换组合")
    tmods = None
    tvk = 0
    try:
        tmods, tvk = parse_hotkey(a.text_hotkey)
    except ValueError as exc:
        print(f"[文字热键] {exc}，已跳过", flush=True)
    if tmods is not None and not user32.RegisterHotKey(
            None, 2, tmods | MOD_NOREPEAT, tvk):
        print(f"[文字热键] 注册 {a.text_hotkey} 失败（被占用），已跳过", flush=True)
        tmods = None
    rmods = None
    try:
        rmods, rvk = parse_hotkey(a.realtime_hotkey)
    except ValueError as exc:
        print(f"[实时语音热键] {exc}，已跳过", flush=True)
    if rmods is not None and not user32.RegisterHotKey(
            None, 3, rmods | MOD_NOREPEAT, rvk):
        print(f"[实时语音热键] 注册 {a.realtime_hotkey} 失败（被占用），已跳过",
              flush=True)
        rmods = None
    smods = None
    try:
        smods, svk = parse_hotkey(a.screen_hotkey)
    except ValueError as exc:
        print(f"[持续看屏热键] {exc}，已跳过", flush=True)
    if smods is not None and not user32.RegisterHotKey(
            None, 5, smods | MOD_NOREPEAT, svk):
        print(f"[持续看屏热键] 注册 {a.screen_hotkey} 失败（被占用），已跳过",
              flush=True)
        smods = None
    dmods = None
    if not a.dictation_hotkey:
        print("[听写热键] 已停用（日常用灵犀右 Alt；HER 听写保留为 /os1/dictation 接口）",
              flush=True)
    else:
        try:
            dmods, dvk = parse_hotkey(a.dictation_hotkey)
        except ValueError as exc:
            print(f"[听写热键] {exc}，已跳过", flush=True)
        if dmods is not None and not user32.RegisterHotKey(
                None, 4, dmods | MOD_NOREPEAT, dvk):
            print(f"[听写热键] 注册 {a.dictation_hotkey} 失败（被占用），已跳过",
                  flush=True)
            dmods = None
    global ACTIVE_SPEAKER
    ACTIVE_SPEAKER = speaker
    ACTIVE_HOTKEY["ptt"] = a.hotkey
    ACTIVE_HOTKEY["realtime"] = a.realtime_hotkey
    ACTIVE_HOTKEY["screen"] = a.screen_hotkey
    REALTIME_OPTS["barge_in"] = bool(getattr(a, "realtime_barge_in", False))
    ACTIVE_BRAIN["brain"] = brain
    restore_saved_voice(speaker)
    if MODE["name"] == "online":
        restore_mode_state(speaker)  # 重启后沿用上次的模式
    elif local_brain_active():
        speaker.set_voice("huihui")
    restore_access_state()
    if not a.no_ui:
        with BUS_LOCK:
            BUS["voice"] = speaker.voice_id
        try:
            start_ui(a.ui_port, lambda: ptt_turn(a, speaker, brain, messages),
                     a.ui_token,
                     lambda b64: browser_turn(a, speaker, brain, messages, b64),
                     lambda txt: text_turn(a, speaker, brain, messages, txt),
                     lambda: host_mic_turn(a, speaker, brain, messages),
                     lambda: dictation_turn(a, speaker))
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"界面端口 {a.ui_port} 无法绑定（可能已有助手在运行）: {exc}")
    print(f"语音助手就绪 (brain={a.brain}, voice={speaker.describe()})", flush=True)
    dictation_hint = (f"按 [{a.dictation_hotkey}] 全局听写（文字进当前光标）；"
                      if a.dictation_hotkey else
                      "HER 听写不占热键（日常用灵犀右 Alt）；")
    print(f"按一次 [{a.hotkey}] 开启连续对话（说完自动接着听），再按一次结束；"
          f"按 [{a.text_hotkey}] 打字补充；"
          f"按 [{a.realtime_hotkey}] 百炼实时语音（连续，再按一次结束）；"
          f"按 [{a.screen_hotkey}] 持续看屏（omni realtime，再按一次结束）；"
          f"{dictation_hint}"
          f"说「离线模式/在线模式」切换纯端侧；说「退出程序」退出；"
          f"Ctrl+C 强制退出", flush=True)
    log_event("ptt_start", hotkey=a.hotkey, brain=a.brain, voice=speaker.describe())
    msg = wintypes.MSG()
    try:
        while True:
            if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1:
                        toggle_hands_free(a, speaker, brain, messages)
                    elif msg.wParam == 2:
                        threading.Thread(
                            target=open_text_dialog,
                            args=(a, speaker, brain, messages),
                            daemon=True).start()
                    elif msg.wParam == 3:
                        launch_realtime_voice()
                    elif msg.wParam == 4:
                        threading.Thread(target=dictation_turn,
                                         args=(a, speaker), daemon=True).start()
                    elif msg.wParam == 5:
                        launch_screen_watch(a)
            else:
                time.sleep(0.05)  # 空闲时只是轻量轮询，不录音不跑 ASR
    except KeyboardInterrupt:
        pass
    finally:
        user32.UnregisterHotKey(None, 1)
        if tmods is not None:
            user32.UnregisterHotKey(None, 2)
        if rmods is not None:
            user32.UnregisterHotKey(None, 3)
        if dmods is not None:
            user32.UnregisterHotKey(None, 4)
        if smods is not None:
            user32.UnregisterHotKey(None, 5)
    print("已退出（ASR 服务继续运行；--service stop 可关闭）")
    return 0


def is_quit_command(text: str) -> bool:
    compact = text.replace(" ", "")
    return any(w in compact for w in QUIT_WORDS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", choices=["tesseracted", "bailian", "deepseek", "aihubmix", "local", "agnes"],
                    default="tesseracted",
                    help="tesseracted=Kolibri-1.1(默认,20M/日)；bailian=glm-5.4；local=l2；agnes=AGNES")
    ap.add_argument("--hotkey", default="ctrl+alt+v",
                    help="PTT 全局热键，如 ctrl+alt+v / ctrl+shift+f9")
    ap.add_argument("--text-hotkey", default="ctrl+alt+t",
                    help="打字输入框全局热键，默认 ctrl+alt+t")
    ap.add_argument("--realtime-hotkey", default="ctrl+alt+r",
                    help="实时语音对话热键，默认 ctrl+alt+r（连续，再按一次结束）")
    ap.add_argument("--realtime-barge-in", action="store_true",
                    help="实时语音：助手说话时也听麦克风，开口即打断（建议戴耳机，否则回声会打断自己）")
    ap.add_argument("--screen-hotkey", default="ctrl+alt+s",
                    help="持续看屏（omni realtime）热键，默认 ctrl+alt+s（再按一次结束）")
    ap.add_argument("--dictation-hotkey", default="",
                    help="全局听写热键；默认关闭（日常用灵犀右 Alt），"
                         "设为 ctrl+alt+d 才启用 HER 听写")
    ap.add_argument("--dictation-say", action="store_true",
                    help="听写完成后说一句“好了”（默认不出声，不抢焦点）")
    ap.add_argument("--mode", choices=["online", "hybrid", "offline"],
                    help="启动模式：online=云端脑+全工具；hybrid=本地脑+云端工具；"
                         "offline=本地脑+本机工具。运行中可说“混合模式/离线模式/在线模式”切换")
    ap.add_argument("--backend", choices=["agent", "baidu"], default="",
                    help="对话后端：agent=助手（默认）；"
                         "baidu=百度文心助手（真实 Firefox）。"
                         "运行中可说「百度模式 / 退出百度模式」切换")
    ap.add_argument("--offline", action="store_true",
                    help="等同 --mode offline（保留旧参数）")
    ap.add_argument("--offline-base", default="",
                    help="离线模式端点，默认 http://127.0.0.1:8082/v1（l1）；l2 可传 8085/8086")
    ap.add_argument("--offline-model", default="",
                    help="离线模式模型名，默认 dr-tulu2-4b；l2 传 minicpm5")
    ap.add_argument("--ptt", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-ui", action="store_true", help="不启动本地对话界面")
    ap.add_argument("--ui-port", type=int, default=8740, help="对话界面端口，默认 8740")
    ap.add_argument("--ui-token", default="",
                    help="界面访问令牌；默认读 runs/voice/ui_token.txt，不存在则自动生成")
    ap.add_argument("--no-tts", action="store_true")
    ap.add_argument("--text", default="", help="跳过ASR直接输入一句话测试")
    ap.add_argument("--voice", default=os.environ.get("VOICE_ASSISTANT_TTS", "xiaoxiao"),
                    help="xiaoxiao/xiaoyi/yunxi/zh-CN-XxxNeural 或 bailian:<id> / fish:<id>")
    ap.add_argument("--rate", default="+0%", help="语速，如 -10%% / +20%%")
    ap.add_argument("--volume", type=int, default=100)
    ap.add_argument("--silence-ms", type=int, default=4500,
                    help="说完后停顿多久算这句话结束，默认 4500 毫秒；"
                         "短句被切断就把这个值调大（如 6000）")
    ap.add_argument("--input-device", type=int, default=None,
                    help="麦克风设备索引；不传用系统默认（可运行 python -c \"import sounddevice;print(sounddevice.query_devices())\" 查看）")
    ap.add_argument("--list-voices", action="store_true")
    ap.add_argument("--say", default="", help="只朗读这句话，用于试听语音")
    ap.add_argument("--chat", choices=["start", "stop", "status"])
    ap.add_argument("--service", choices=["start", "stop", "status", "restart"])
    a = ap.parse_args()

    # Linux：运行时解析 X authority，避免重启后 /tmp/serverauth.* 变化
    import sys as _sys
    if _sys.platform != "win32":
        os.environ.setdefault("DISPLAY", ":0")
        _xa = _resolve_xauthority()
        if _xa:
            os.environ["XAUTHORITY"] = _xa

    if a.ptt and not a.chat:
        # --chat start/status/stop 的瞬态进程同样带 --ptt，但它不是后台对话本体；
        # 若在此覆写 chat.pid，chat_start 会把自己误判为"已在运行"而永远拒绝启动。
        write_pid(CHAT_PID_FILE, os.getpid())

    if a.list_voices:
        list_voices()
        return 0
    if a.service:
        if a.service == "start":
            return service_start()
        if a.service == "stop":
            return service_stop()
        if a.service == "restart":
            service_stop()
            time.sleep(1)
            return service_start()
        return service_status()
    if a.chat:
        if a.chat == "start":
            return chat_start(a)
        if a.chat == "stop":
            return chat_stop()
        return chat_status()

    if getattr(a, "offline_base", ""):
        os.environ["OFFLINE_BASE"] = a.offline_base
    if getattr(a, "offline_model", ""):
        os.environ["OFFLINE_MODEL"] = a.offline_model
    speaker = Speaker(a.voice, a.rate, a.volume)
    _migrate_ui_user_to_ui()
    learn_vocab_from_memories()  # 启动时把记忆台账里的人名/产品名载入词表
    if a.say:
        print(f"试听 {speaker.describe()}")
        speaker.say(a.say)
        return 0

    brains = {"local": LocalBrain, "agnes": AgnesBrain, "bailian": BailianBrain,
              "tesseracted": TesseractedBrain, "deepseek": DeepSeekBrain,
              "aihubmix": AihubmixBrain}
    brain = OfflineSwitchBrain(lambda: brains[a.brain]())
    BRAIN_NAME["name"] = a.brain
    ACTIVE_BRAIN["brain"] = brain
    if getattr(a, "backend", "") == "baidu":
        set_chat_backend("baidu")
    start_mode = getattr(a, "mode", "") or ("offline" if getattr(a, "offline", False) else "")
    if start_mode:
        set_mode(start_mode, speaker=speaker, announce=False)
        _save_mode_state(MODE["name"])  # 显式启动模式要覆盖上次保存的模式
        log_event("mode_start", mode=MODE["name"])

    messages = [{"role": "system", "content": SYSTEM}]
    for _t in load_conversation_turns()[-12:]:
        if isinstance(_t, dict) and _t.get("role") in ("user", "assistant"):
            _c = str(_t.get("content") or "").strip()
            if _c:
                messages.append({"role": _t["role"], "content": _c})

    if a.text:  # 单测链路
        _reply = process_turn(brain, messages, a.text, speaker=speaker, tts=not a.no_tts)
        append_conversation_turn(a.text, _reply)
        compress_conversation(messages, brain)
        return 0

    return run_ptt(a, speaker, brain, messages)


if __name__ == "__main__":
    sys.exit(main())
