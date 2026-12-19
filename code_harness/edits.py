from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass

from .workspace import Workspace, WorkspaceError


@dataclass
class EditResult:
    ok: bool
    message: str
    changed: bool = False


def exact_replace(workspace: Workspace, path: str, old_string: str,
                  new_string: str, replace_all: bool = False) -> EditResult:
    rel, text = workspace.read_text(path)
    if not old_string:
        return EditResult(False, "old_string must not be empty")
    count = text.count(old_string)
    if count == 0:
        lines = text.splitlines()
        preview = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(lines[:80]))
        return EditResult(False,
                          f"old_string not found in {rel}. Copy it exactly from read_file; "
                          f"whitespace and indentation must match. First lines:\n{preview}")
    if count > 1 and not replace_all:
        return EditResult(False,
                          f"old_string occurs {count} times in {rel}; refusing ambiguous "
                          "replacement. Include more surrounding context or set "
                          "replace_all=true only if every occurrence should change.")
    updated = text.replace(old_string, new_string)
    if updated == text:
        return EditResult(True, f"no change: old_string equals new_string in {rel}")
    workspace.write_text(rel, updated)
    occurrences = count if replace_all else 1
    return EditResult(True, f"replaced {occurrences} occurrence(s) in {rel}", changed=True)


def _function_candidates(tree: ast.AST, lines: list[str]) -> list[str]:
    rows = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            signature = lines[node.lineno - 1].strip()[:100]
            rows.append(f"{node.name}: L{node.lineno}-{node.end_lineno} {signature}")
    return rows


def replace_function(workspace: Workspace, path: str, func: str,
                     body: str) -> EditResult:
    """Replace only a Python function body, preserving its def line and indentation."""
    rel, text = workspace.read_text(path)
    if not func or not body.strip():
        return EditResult(False, "func and non-empty body are required; call with no body "
                                  "to list candidates")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return EditResult(False, f"cannot parse {rel}:{exc.lineno}: {exc.msg}")

    candidates = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == func
    ]
    if len(candidates) != 1:
        listing = "\n".join(_function_candidates(tree, text.splitlines()))
        if not candidates:
            return EditResult(False, f"function {func!r} not found in {rel}.\n{listing}")
        return EditResult(False,
                          f"function {func!r} is ambiguous ({len(candidates)} matches) in "
                          f"{rel}; no change made. Candidates:\n{listing}")

    node = candidates[0]
    lines = text.splitlines(keepends=True)
    start, end = node.lineno - 1, node.end_lineno
    header = lines[start]
    header_indent = header[:len(header) - len(header.lstrip())]
    body_indent = header_indent + "    "
    dedented = textwrap.dedent(body.strip("\n")).splitlines()
    if not dedented:
        return EditResult(False, "body is empty after stripping")
    indented = []
    for line in dedented:
        indented.append(body_indent + line if line.strip() else "")
    new_block = header + "\n".join(indented) + "\n"
    updated = "".join(lines[:start]) + new_block + "".join(lines[end:])
    try:
        ast.parse(updated)
    except SyntaxError as exc:
        return EditResult(False,
                          f"replacement would create a syntax error at line {exc.lineno}: "
                          f"{exc.msg}. No change written.")
    workspace.write_text(rel, updated)
    return EditResult(True,
                      f"replaced body of {func} in {rel}; signature preserved and syntax "
                      "check passed", changed=True)


def list_functions(workspace: Workspace, path: str) -> EditResult:
    rel, text = workspace.read_text(path)
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return EditResult(False, f"cannot parse {rel}: {exc}")
    rows = _function_candidates(tree, text.splitlines())
    if not rows:
        return EditResult(True, f"no Python functions found in {rel}")
    return EditResult(True, f"functions in {rel}:\n" + "\n".join(rows))
