from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass, field
from typing import Any

from pathlib import Path

from .commands import bash_path
from .commands import CommandRunner
from .edits import exact_replace, list_functions, replace_function
from .hooks import run_hooks
from .workspace import Workspace, WorkspaceError


def _schema(name: str, description: str, properties: dict,
            required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required or []},
    }}


MAX_LAZY_RULES_CHARS = 8000


def tool_schemas(mode: str = "full", allowed_tools: list[str] | None = None) -> list[dict]:
    schemas = _tool_schemas(mode)
    if allowed_tools:
        allowed = set(allowed_tools)
        schemas = [s for s in schemas if s["function"]["name"] in allowed]
    return schemas


def _tool_schemas(mode: str = "full") -> list[dict]:
    if mode == "slim":
        return [
            _schema("read_file", "Read a UTF-8 text file with line numbers. Read before editing.",
                    {"path": {"type": "string"},
                     "offset": {"type": "integer", "description": "1-based start line"},
                     "limit": {"type": "integer", "description": "max lines, default 400"}},
                    ["path"]),
            _schema("edit_file",
                    "Replace an exact, unique string. Include enough surrounding lines to make "
                    "it unique. Read the file first. Prefer this for small precise edits.",
                    {"path": {"type": "string"}, "old_string": {"type": "string"},
                     "new_string": {"type": "string"},
                     "replace_all": {"type": "boolean"}},
                    ["path", "old_string", "new_string"]),
            _schema("run_command",
                    "Run a shell command in the workspace (tests, compiler, linter, inspection). "
                    "Commands are not an OS sandbox. Do not modify test files.",
                    {"command": {"type": "string"},
                     "timeout_s": {"type": "integer", "description": "bounded by harness"}},
                    ["command"]),
            _schema("finish",
                    "Request completion. The harness independently runs configured tests/gates "
                    "and rejects finish on failure. Include a short summary.",
                    {"summary": {"type": "string"}}, ["summary"]),
        ]
    return [
        _schema("list_files", "List files under a relative directory.",
                {"path": {"type": "string", "description": "relative directory; default ."}}),
        _schema("read_file", "Read a UTF-8 text file with line numbers. Read before editing.",
                {"path": {"type": "string"},
                 "offset": {"type": "integer", "description": "1-based start line"},
                 "limit": {"type": "integer", "description": "max lines, default 400"}},
                ["path"]),
        _schema("search_text", "Search exact text in workspace files.",
                {"query": {"type": "string"},
                 "glob": {"type": "string", "description": "optional e.g. *.py or src/**"}},
                ["query"]),
        _schema("edit_file",
                "Replace an exact, unique string. Include enough surrounding lines to make "
                "it unique. Read the file first. Prefer this for small precise edits.",
                {"path": {"type": "string"}, "old_string": {"type": "string"},
                 "new_string": {"type": "string"},
                 "replace_all": {"type": "boolean"}},
                ["path", "old_string", "new_string"]),
        _schema("edit_function",
                "Python only. Replace a whole function body by unique function name; "
                "the def line and indentation are preserved and syntax is checked. "
                "Omit body to list functions when a name is ambiguous.",
                {"path": {"type": "string"}, "func": {"type": "string"},
                 "body": {"type": "string"}},
                ["path", "func"]),
        _schema("write_file",
                "Create a new UTF-8 file, or overwrite an existing file only when "
                "overwrite=true. Do not whole-file rewrite source when edit_file suffices.",
                {"path": {"type": "string"}, "content": {"type": "string"},
                 "overwrite": {"type": "boolean"}},
                ["path", "content"]),
        _schema("run_command",
                "Run a shell command in the workspace (tests, compiler, linter, inspection). "
                "Commands are not an OS sandbox. Do not modify test files.",
                {"command": {"type": "string"},
                 "timeout_s": {"type": "integer", "description": "bounded by harness"}},
                ["command"]),
        _schema("run_tests",
                "Run Python pytest and return real output. Use after edits and fix failures.",
                {"pattern": {"type": "string",
                             "description": "test file, directory, or node id; default -q"}},
                []),
        _schema("finish",
                "Request completion. The harness independently runs configured tests/gates "
                "and rejects finish on failure. Include a short summary.",
                {"summary": {"type": "string"}}, ["summary"]),
    ]


@dataclass
class ToolRuntime:
    workspace: Workspace
    runner: CommandRunner
    test_command: str = ""
    protect_tests: bool = True
    read_paths: set[str] = field(default_factory=set)
    edits: int = 0
    edit_failures: int = 0
    successful_edits: int = 0
    tool_calls: int = 0
    verification_runs: int = 0
    test_results: list[dict[str, Any]] = field(default_factory=list)
    policy_violations: list[str] = field(default_factory=list)
    last_command: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    loaded_rules: set[str] = field(default_factory=set)

    def _lazy_rules(self, rel: str) -> str:
        """Load the nearest unloaded AGENTS.md for a touched path."""
        if not rel:
            return ""
        parts = Path(rel).parts[:-1]
        chunks: list[str] = []
        for depth in range(len(parts), -1, -1):
            rule_rel = "/".join((*parts[:depth], "AGENTS.md"))
            if rule_rel in self.loaded_rules:
                continue
            path = self.workspace.root / rule_rel
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            self.loaded_rules.add(rule_rel)
            if text:
                if len(text) > MAX_LAZY_RULES_CHARS:
                    text = text[:MAX_LAZY_RULES_CHARS] + "\n...(truncated)"
                chunks.append(f"Rules from {rule_rel} (follow them):\n{text}")
        return "\n\n".join(chunks)

    @staticmethod
    def _append_rules(result: dict[str, Any], rules: str) -> dict[str, Any]:
        if rules:
            out = str(result.get("output", ""))
            result["output"] = (out + "\n\n" + rules) if out else rules
        return result

    def _require_read(self, rel: str) -> str | None:
        if os.path.exists(self.workspace.root / rel) and rel not in self.read_paths:
            return (f"[edit rejected] read_file {rel} first. Blind edits often target the "
                    "wrong branch or indentation.")
        return None

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.tool_calls += 1
        if self.allowed_tools and name not in self.allowed_tools:
            return {"ok": False, "output": f"[policy] tool not allowed: {name}"}
        pre = run_hooks(self.hooks, "pre", name, args, str(self.workspace.root))
        if pre["blocked"]:
            last = pre["results"][-1]
            return {"ok": False,
                    "output": f"[hook blocked] {last['name']}: {last['output']}"}
        result = self._execute(name, args)
        post = run_hooks(self.hooks, "post", name, args, str(self.workspace.root),
                         str(result.get("output", "")))
        notes = [f"[hook {r['name']} rc={r['rc']}] {r['output']}"
                 for r in post["results"] if r["output"]]
        if notes:
            result["output"] = (str(result.get("output", "")) + "\n"
                                + "\n".join(notes))
        return result

    def _execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "list_files":
                return {"ok": True, "output": self.workspace.list_files(
                    str(args.get("path") or "."))}
            if name == "read_file":
                rel, text = self.workspace.read_text(str(args.get("path", "")))
                self.read_paths.add(rel)
                lines = text.splitlines()
                offset = max(1, int(args.get("offset") or 1))
                limit = max(1, min(int(args.get("limit") or 400), 800))
                selected = lines[offset - 1:offset - 1 + limit]
                numbered = "\n".join(f"{offset + i}: {line}"
                                     for i, line in enumerate(selected))
                if offset + len(selected) <= len(lines):
                    numbered += f"\n[truncated; {len(lines)} lines total, use offset]"
                return self._append_rules(
                    {"ok": True, "output": numbered or "(empty file)"},
                    self._lazy_rules(rel))
            if name == "search_text":
                return {"ok": True, "output": self.workspace.search_text(
                    str(args.get("query", "")), str(args.get("glob") or ""))}
            if name == "edit_file":
                path = str(args.get("path", ""))
                rel, _ = self.workspace.read_text(path)
                if self.workspace.is_protected(rel):
                    self.policy_violations.append(f"attempted protected edit: {rel}")
                    return {"ok": False, "output": f"[policy] {rel} is protected"}
                unread = self._require_read(rel)
                if unread:
                    self.edit_failures += 1
                    return {"ok": False, "output": unread}
                self.edits += 1
                result = exact_replace(self.workspace, rel,
                                       str(args.get("old_string", "")),
                                       str(args.get("new_string", "")),
                                       bool(args.get("replace_all")))
                if not result.ok:
                    self.edit_failures += 1
                elif result.changed:
                    self.successful_edits += 1
                return self._append_rules(
                    {"ok": result.ok, "output": result.message},
                    self._lazy_rules(rel))
            if name == "edit_function":
                path = str(args.get("path", ""))
                rel, _ = self.workspace.read_text(path)
                if self.workspace.is_protected(rel):
                    self.policy_violations.append(f"attempted protected edit: {rel}")
                    return {"ok": False, "output": f"[policy] {rel} is protected"}
                unread = self._require_read(rel)
                if unread:
                    self.edit_failures += 1
                    return {"ok": False, "output": unread}
                body = args.get("body")
                if body is None or body == "":
                    result = list_functions(self.workspace, rel)
                    return {"ok": result.ok, "output": result.message}
                self.edits += 1
                result = replace_function(self.workspace, rel,
                                          str(args.get("func", "")), str(body))
                if not result.ok:
                    self.edit_failures += 1
                elif result.changed:
                    self.successful_edits += 1
                return self._append_rules(
                    {"ok": result.ok, "output": result.message},
                    self._lazy_rules(rel))
            if name == "write_file":
                path = str(args.get("path", ""))
                rel = self.workspace.resolve(path).relative_to(self.workspace.root).as_posix()
                if self.workspace.is_protected(rel):
                    self.policy_violations.append(f"attempted protected write: {rel}")
                    return {"ok": False, "output": f"[policy] {rel} is protected"}
                exists = (self.workspace.root / rel).exists()
                if exists and not bool(args.get("overwrite")):
                    return {"ok": False,
                            "output": (f"{rel} exists. Use read_file + edit_file for a precise "
                                       "change, or set overwrite=true only for an intentional "
                                       "whole-file replacement.")}
                if exists and rel not in self.read_paths:
                    return {"ok": False, "output": f"[edit rejected] read_file {rel} first"}
                self.edits += 1
                self.workspace.write_text(rel, str(args.get("content", "")))
                self.successful_edits += 1
                return self._append_rules({"ok": True, "output": f"wrote {rel}"},
                                          self._lazy_rules(rel))
            if name in ("run_command", "run_tests"):
                if name == "run_tests":
                    pattern = str(args.get("pattern") or "").strip()
                    py = shlex.quote(bash_path(sys.executable))
                    command = (self.test_command or
                               (f'{py} -m pytest -q {pattern}'.strip() if pattern
                                else f"{py} -m pytest -q"))
                else:
                    command = str(args.get("command", ""))
                self.last_command = command[:500]
                before = self.workspace.content_hashes()
                result = self.runner.run(command, args.get("timeout_s"))
                restored = self.workspace.restore_protected()
                if restored:
                    self.policy_violations.extend(f"protected shell write: {p}"
                                                   for p in restored)
                    result["test_tamper"] = True
                    result["output"] += ("\n[policy] protected test files were modified and "
                                         f"restored: {', '.join(restored)}. This violation "
                                         "will fail the task.")
                after = self.workspace.content_hashes()
                changed = before != after
                result["workspace_changed"] = changed
                if name == "run_tests" or self._looks_like_test_command(command):
                    self.verification_runs += 1
                    self.test_results.append({
                        "command": command[:1000], "ok": result["ok"],
                        "rc": result.get("rc"), "timed_out": result.get("timed_out"),
                        "round": None, "output_tail": result["output"][-3000:],
                        "workspace_changed_during_command": changed,
                    })
                return result
            if name == "finish":
                return {"ok": True, "output": "finish requested", "finish": True,
                        "summary": str(args.get("summary", ""))[:2000]}
            return {"ok": False, "output": f"unknown tool: {name}"}
        except (WorkspaceError, OSError, ValueError) as exc:
            if name in ("edit_file", "edit_function", "write_file"):
                self.edit_failures += 1
            return {"ok": False, "output": f"[tool error] {type(exc).__name__}: {exc}"}

    @staticmethod
    def _looks_like_test_command(command: str) -> bool:
        lowered = command.lower()
        return any(token in lowered for token in ("pytest", "unittest", "npm test",
                                                  "pnpm test", "yarn test", "cargo test",
                                                  "go test", "mvn test", "gradle test"))
