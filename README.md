# her-linux

Her agent Linux edition: voice orchestrator + code harness.

## Overview

This repository contains the Linux edition of the **her** agent. It includes:

- `voice_orchestrator.py` — the main orchestrator, including permissions, task control, desktop automation helpers, memory nudge, and tool registration.
- `code_harness/` — a lightweight coding agent harness with slim/full toolsets, permission gates, skills, and run tracking.
- `tests/` — pytest test suite.

## Requirements

- Python 3.11 or later
- Linux environment

## Quick Start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt  # if present
python voice_orchestrator.py
```

## Tests

```bash
PYTHONPATH=. pytest tests/ -q
```

## Acknowledgments

This project is inspired by and builds on ideas from [os1-her](https://github.com/nickvasilescu/os1-her) by Nick Vasilescu. Thanks for the original work.

## License

This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](LICENSE).