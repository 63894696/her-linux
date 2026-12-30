# her-linux

**A warm, local-first voice agent for Linux — she talks with you, writes code with you, and touches your desktop only with your permission.**

![her-linux hero](assets/hero.webp)

[English](#english) · [简体中文](#中文)

## English

her is a voice-first companion that turns conversation into real work on your Linux desktop. Speak naturally. She listens, remembers context, calls tools, writes and reviews code, and reports back with her own voice. When a task reaches beyond reading — changing files, running commands, or controlling the desktop — she stops at the permission gate and asks first.

### What makes her useful

- **Voice that feels present.** A browser voice loop with push-to-talk, speech recognition, reasoning, and spoken replies. Connect the providers you already use through environment variables or local config.
- **A coding partner that shows its work.** `code_harness/` adds focused toolsets, permission gates, reusable skills, and run tracking. It also supports tool allowlists, lazy `AGENTS.md` rules, deterministic pre/post command hooks, grouped search results, prompt-cache hit tracking, concurrent job conflict notices, and optional automatic tier routing (`tier="auto"`). The Web UI code panel follows `/os1/events` in real time, renders read output and line-numbered diffs, and keeps a reopen button after you close it.
- **Web reading and an independent chat backend.** Lightpanda tools read JavaScript pages, fill forms, and import cookies for one site at a time from your Firefox profile when you ask. A separate Baidu chat backend (`--backend baidu`, or say “百度模式”) answers through a real Firefox on chat.baidu.com without using the assistant brain or writing to its message history.
- **Desktop help with guardrails.** Task control, desktop activity, memory nudge, and automation helpers sit behind explicit confirmation. Full access and GUI automatic mode are off by default, even on a fresh install.
- **Quietly local.** The Web UI binds `127.0.0.1:8740` and protects API and WebSocket requests with a token. Runtime data stays in `runs/`, outside version control.

![Voice conversation and safe code changes](assets/features.webp)

### Designed for trust, not just speed

Voice agents should feel like a capable friend, not an unlocked back door. her starts with safety switches off, keeps risky actions behind confirmation, and leaves a visible trail of what changed. You decide when to open the gate — and you can close it again from the same place.

**The best assistant is the one you feel safe inviting into your workspace.**

## 中文

her 是一个把对话变成真实行动的 Linux 语音助手。你可以像和朋友说话一样提出需求。她会聆听、记住上下文、调用工具、编写与检查代码，再用语音把结果告诉你。遇到需要越界的事情——修改文件、执行命令或操作桌面——她会先停在确认门槛前，征求你的同意。

### 她有什么不同

- **有陪伴感的语音交互。** 浏览器里完成按住说话、语音识别、推理和语音回复。已经接入的服务可通过环境变量或本地配置继续使用。
- **把过程摊开给你看的编程搭档。** `code_harness/` 提供精简/完整工具集、权限门槛、可复用技能与运行记录，也支持工具白名单、按路径懒加载 `AGENTS.md`、确定性的 pre/post 命令钩子、分组搜索结果、提示词缓存命中统计、并发任务文件冲突提示，以及可选的自动模型分档（`tier="auto"`）。Web UI 代码面板实时订阅 `/os1/events`，显示读取内容与带真实行号的差异；关闭后仍保留恢复入口。
- **网页读取与独立对话后端。** Lightpanda 工具可读取动态网页、填表，并在你要求时按单个网站从 Firefox 配置导入 Cookie。独立的后端 `--backend baidu`（或说「百度模式」）用真实 Firefox 在 chat.baidu.com 回答，不经过助手大脑，也不写入助手消息历史。
- **有边界的桌面协助。** 任务控制、桌面活动记录、记忆提醒和自动化工具都放在明确确认之后。完全访问和图形界面自动模式默认关闭，全新安装也不会自动打开。
- **安静地待在你的机器上。** Web UI 只监听 `127.0.0.1:8740`，API 与 WebSocket 请求需要令牌。运行数据留在 `runs/`，不进入版本库。

![语音对话与有保护机制的代码修改](assets/features.webp)

### 值得信任，而不只是快

好的语音助手应该像一个靠谱的朋友，而不是一扇没上锁的后门。her 默认关闭新安全开关，把高风险动作留在确认之后，并保留清晰可见的改动轨迹。什么时候放行由你决定，也可以随时在同一处收回权限。

**最好的助手，是那个你愿意放心请进工作区的人。**

## Quick Start / 快速开始

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python voice_orchestrator.py --help
```

Requirements / 环境要求：Python 3.11 or later, Linux. Optional: `ffmpeg`, Node.js, `edge-tts`, and audio/OCR libraries for the matching features.

Start foreground PTT mode with `python voice_orchestrator.py`, or the background Web UI mode with `python voice_orchestrator.py --chat start`. The Web UI binds `127.0.0.1:8740` by default and prints a URL with an access token. The token is also read from or generated at `runs/voice/ui_token.txt`; API and WebSocket requests require that token or its login cookie.

前台按住说话模式：`python voice_orchestrator.py`；后台 Web UI 模式：`python voice_orchestrator.py --chat start`。界面默认监听 `127.0.0.1:8740`，启动时打印带令牌的地址；令牌也保存在 `runs/voice/ui_token.txt`。

## Web UI assets / 界面补丁

`voice_orchestrator.py` serves the prebuilt os1-her frontend from `../vendor/os1-her/apps/web/dist` relative to the repository root when it exists. If that directory is missing, it falls back to the built-in simple UI. The UI patches are idempotent and are re-applied at UI startup; to apply them manually:

```bash
python web_ui_patch.py /path/to/os1-her/apps/web/dist
python code_panel_ui_patch.py /path/to/os1-her/apps/web/dist
```

界面加载仓库旁 `../vendor/os1-her/apps/web/dist` 的预构建前端；缺失时回退到内置简易界面。补丁可重复执行，启动时自动应用。

## Configuration and safety / 配置与安全

- `HER_ALLOWED_PATHS` extends the local path allowlist. / 扩展本地路径白名单。
- New safety features are off by default: `HER_PROTECT_WRITES`, `HER_ACCEPT_RATE_TRACK`, `HER_FAILURE_ESCALATION`, and `HER_SASH_COMPRESS`. / 新安全功能默认关闭。
- Full access and GUI automatic mode are off by default in a fresh install. They are persisted in `runs/voice/access_state.json`; do not commit `runs/`. / 完全访问与自动模式默认关闭，状态只保存在本地 `runs/`。
- Provider settings can come from environment variables (for example `FISH_API_KEY`, `TESSERACTED_API_KEY`, `BAILIAN_API_KEY`) or local config such as `~/.bailian/config.json`. / 服务密钥走环境变量或本地配置。
- Remote VPS/VNC features read `HER_VNC_HOST`, `HER_VNC_SSH_PORT`, and optionally `HER_VNC_HOSTNAME` (or the ignored local file `runs/voice/vps.json`). / 远程 VPS/VNC 配置走环境变量或被忽略的本地文件。
- Never commit `runs/`, API keys, tokens, logs, or runtime databases. / 不要提交运行数据、密钥、令牌、日志或数据库。

## Tests / 测试

```bash
PYTHONPATH=. pytest tests/ -q
```

## Acknowledgments / 致谢

This project is inspired by and builds on ideas from [os1-her](https://github.com/nickvasilescu/os1-her) by Nick Vasilescu. Thanks for the original work.

本项目受 Nick Vasilescu 的 [os1-her](https://github.com/nickvasilescu/os1-her) 启发，并在其思路基础上继续开发。感谢原作者的工作。

## License / 许可

This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](LICENSE). / 本项目采用 GNU AGPL-3.0 许可。
