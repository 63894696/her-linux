from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import Any

ENDPOINTS = {
    "l1": ("http://127.0.0.1:8082/v1", "dr-tulu2-4b"),
    "l2": ("http://127.0.0.1:8085/v1", "minicpm5"),
}

DEFAULT_PROTECTED = ["test_*.py", "*_test.py", "tests/**"]

STRONG_SIGNALS = ("refactor", "multi-file", "multifile", "migrate", "rename",
                  "architecture", "重构", "迁移")


def route_tier(prompt: str) -> str:
    """Pick a model tier for a subtask: harder tasks go to the stronger tier."""
    text = (prompt or "").lower()
    if len(text) > 600 or any(signal in text for signal in STRONG_SIGNALS):
        return "l2"
    return "l1"


def normalize_test_command(command: str) -> str:
    """Quote a leading Windows Python path containing spaces for Git Bash.

    Cloud planners often send C:/Program Files/Python312/python.exe without
    shell quotes. Only the leading interpreter token is normalized; arbitrary
    shell operators and arguments remain untouched.
    """
    text = command.strip()
    if os.name != "nt" or not text or text.startswith(('"', "'")):
        return text
    lower = text.lower()
    markers = ("python.exe", "python3.exe", "pythonw.exe", "pytest.exe")
    index = min((lower.find(marker) for marker in markers if marker in lower), default=-1)
    if index < 0:
        return text
    end = index + len(next(m for m in markers if lower.startswith(m, index)))
    prefix = text[:end]
    # A drive path with spaces before the executable: quote the full token.
    if " " in prefix and (":/" in prefix or ":\\" in prefix):
        return '"' + prefix.replace("\\", "/") + '"' + text[end:]
    return text


@dataclass
class HarnessConfig:
    workdir: str
    prompt: str
    tier: str = "l2"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    task_id: str = ""
    test_command: str = ""
    gate_spec: dict[str, Any] | None = None
    max_rounds: int = 12
    token_budget: int = 60_000
    timeout_s: float = 900.0
    tool_timeout_s: float = 120.0
    command_timeout_s: float = 180.0
    max_tokens: int = 1400
    temperature: float = 0.0
    protect_tests: bool = True
    protected_paths: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED))
    max_diff_chars: int = 120_000
    job_dir: str = ""
    toolset: str = "full"
    allowed_tools: list[str] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HarnessConfig":
        allowed = set(cls.__dataclass_fields__)
        values = {k: v for k, v in data.items() if k in allowed}
        if "workdir" not in values or "prompt" not in values:
            raise ValueError("request requires workdir and prompt")
        if not str(values.get("prompt", "")).strip():
            raise ValueError("prompt must not be empty")
        if not str(values.get("workdir", "")).strip():
            raise ValueError("workdir must not be empty")
        if values.get("test_command"):
            values["test_command"] = normalize_test_command(str(values["test_command"]))
        return cls(**values)

    def resolved_tier(self) -> str:
        return route_tier(self.prompt) if self.tier == "auto" else self.tier

    def endpoint(self) -> tuple[str, str, str]:
        tier = self.resolved_tier()
        if tier in ENDPOINTS:
            default_url, default_model = ENDPOINTS[tier]
        else:
            default_url, default_model = "", ""
        url = (self.base_url or os.getenv("CODE_HARNESS_BASE_URL")
               or default_url).rstrip("/")
        model = (self.model or os.getenv("CODE_HARNESS_MODEL")
                 or default_model)
        key = (self.api_key or os.getenv("CODE_HARNESS_API_KEY")
               or ("local" if tier in ENDPOINTS else ""))
        if not url or not model:
            raise ValueError("model endpoint is not configured; use tier l1/l2/auto "
                             "or set base_url and model")
        return url, model, key

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("api_key", None)
        return data
