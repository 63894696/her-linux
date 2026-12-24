# her-linux

Her agent Linux edition: voice orchestrator + code harness.

## Overview

This repository contains the Linux edition of the **her** agent. It includes:

- `voice_orchestrator.py` — the main orchestrator, including permissions, task control, desktop automation helpers, memory nudge, and tool registration.
- `code_harness/` — a lightweight coding agent harness with slim/full toolsets, permission gates, skills, and run tracking.
- `web_ui_patch.py` / `code_panel_ui_patch.py` — patches re-applied to the prebuilt os1-her Web UI at startup.
- `tests/` — pytest test suite.

## Requirements

- Python 3.11 or later
- Linux environment
- Optional: ffmpeg, Node.js, edge-tts, and audio/OCR libraries for the corresponding features

## Quick Start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python voice_orchestrator.py --help
```

Start the foreground PTT mode with `python voice_orchestrator.py`, or use the background/Web UI mode with `python voice_orchestrator.py --chat start`. The Web UI binds `127.0.0.1:8740` by default and prints a URL with an access token. The token is also read from/generated at `runs/voice/ui_token.txt`; API and WebSocket requests require that token or its login cookie.

## Web UI assets

`voice_orchestrator.py` serves the prebuilt os1-her frontend from `../vendor/os1-her/apps/web/dist` relative to the repository root when it exists. If that directory is missing, it falls back to the built-in simple UI. The UI patches are idempotent and are re-applied at UI startup; to apply them manually:

```bash
python web_ui_patch.py /path/to/os1-her/apps/web/dist
python code_panel_ui_patch.py /path/to/os1-her/apps/web/dist
```

## Configuration and safety

- `HER_ALLOWED_PATHS` extends the local path allowlist.
- New safety features are off by default: `HER_PROTECT_WRITES`, `HER_ACCEPT_RATE_TRACK`, `HER_FAILURE_ESCALATION`, and `HER_SASH_COMPRESS`.
- Full access and GUI automatic mode are off by default in a fresh install. They are persisted in `runs/voice/access_state.json`; do not commit `runs/`.
- Provider settings can come from environment variables (for example `FISH_API_KEY`, `TESSERACTED_API_KEY`, `BAILIAN_API_KEY`) or local config such as `~/.bailian/config.json`.
- Remote VPS/VNC features read `HER_VNC_HOST`, `HER_VNC_SSH_PORT`, and optionally `HER_VNC_HOSTNAME` (or the ignored local file `runs/voice/vps.json`).
- Never commit `runs/`, API keys, tokens, logs, or runtime databases.

## Tests

```bash
PYTHONPATH=. pytest tests/ -q
```

## Acknowledgments

This project is inspired by and builds on ideas from [os1-her](https://github.com/nickvasilescu/os1-her) by Nick Vasilescu. Thanks for the original work.

## License

This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](LICENSE).
