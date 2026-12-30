from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import tempfile
from pathlib import Path

IGNORE_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".prisir", ".code_harness", "dist", "build",
}
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
DEFAULT_PROTECTED_PATTERNS = ["test_*.py", "*_test.py", "tests/**"]


class WorkspaceError(ValueError):
    pass


class Workspace:
    def __init__(self, root: str, protected_paths: list[str] | None = None,
                 protect_tests: bool = True):
        self.root = Path(os.path.abspath(root)).resolve()
        if not self.root.is_dir():
            raise WorkspaceError(f"workdir does not exist or is not a directory: {root}")
        self.protected_paths = (list(protected_paths) if protected_paths is not None
                                else list(DEFAULT_PROTECTED_PATTERNS)) if protect_tests else []
        self.original: dict[str, bytes] = {}
        self.original_hashes: dict[str, str] = {}
        self._take_snapshot()

    def _take_snapshot(self) -> None:
        for rel, path in self._walk_files():
            try:
                if path.stat().st_size > MAX_SNAPSHOT_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            self.original[rel] = data
            self.original_hashes[rel] = hashlib.sha256(data).hexdigest()

    def _walk_files(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                try:
                    rel = path.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                yield rel, path

    def resolve(self, path: str) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise WorkspaceError("path must be a non-empty string")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(self.root)
        except (OSError, ValueError) as exc:
            raise WorkspaceError(f"path escapes workdir: {path}") from exc
        return resolved

    def rel(self, path: str | Path) -> str:
        return Path(path).resolve(strict=False).relative_to(self.root).as_posix()

    def is_protected(self, rel: str) -> bool:
        if not self.protected_paths:
            return False
        name = Path(rel).name
        return any(fnmatch.fnmatch(rel, pat)
                   or ("/" not in pat and fnmatch.fnmatch(name, pat))
                   for pat in self.protected_paths)

    def read_bytes(self, path: str) -> tuple[str, bytes]:
        p = self.resolve(path)
        if not p.is_file():
            raise WorkspaceError(f"file does not exist: {path}")
        return self.rel(p), p.read_bytes()

    def read_text(self, path: str) -> tuple[str, str]:
        rel, data = self.read_bytes(path)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise WorkspaceError(f"not a UTF-8 text file: {rel}") from exc
        return rel, text

    def write_text(self, path: str, text: str) -> str:
        p = self.resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.rel(p)
        fd, tmp_name = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp",
                                        dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            os.replace(tmp_name, p)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return self.rel(p)

    def list_files(self, path: str = ".", limit: int = 250) -> str:
        base = self.resolve(path)
        if not base.is_dir():
            raise WorkspaceError(f"directory does not exist: {path}")
        prefix = self.rel(base)
        rows = []
        for rel, p in self._walk_files():
            if prefix != "." and not (rel == prefix or rel.startswith(prefix + "/")):
                continue
            rows.append(rel)
            if len(rows) >= limit:
                rows.append(f"[truncated at {limit} files]")
                break
        return "\n".join(rows) if rows else "(empty directory)"

    def search_text(self, query: str, glob: str = "", max_results: int = 80,
                    max_per_file: int = 12) -> str:
        """Search exact text and group hits per file to save tokens."""
        if not query:
            raise WorkspaceError("query must not be empty")
        blocks: list[str] = []
        total = 0
        truncated = False
        for rel, p in self._walk_files():
            if glob and not (fnmatch.fnmatch(rel, glob)
                             or fnmatch.fnmatch(Path(rel).name, glob)):
                continue
            try:
                if p.stat().st_size > MAX_SNAPSHOT_BYTES:
                    continue
                text = p.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeError):
                continue
            rows = []
            file_hits = 0
            for lineno, line in enumerate(text.splitlines(), 1):
                if query not in line:
                    continue
                file_hits += 1
                total += 1
                if len(rows) < max_per_file:
                    rows.append(f"  {lineno}: {line.strip()[:200]}")
                if total >= max_results:
                    truncated = True
                    break
            if not rows:
                continue
            header = f"{rel} ({file_hits} hit{'s' if file_hits != 1 else ''})"
            if file_hits > len(rows):
                rows.append(f"  [+{file_hits - len(rows)} more in file]")
            blocks.append("\n".join([header] + rows))
            if truncated:
                break
        if not blocks:
            return f"no matches for {query!r}"
        summary = f"[search] hits={total} files={len(blocks)}"
        if truncated:
            summary += f" (truncated at {max_results})"
        return summary + "\n" + "\n".join(blocks)

    def restore_protected(self) -> list[str]:
        """Restore protected files changed by any tool, including shell writes."""
        restored: set[str] = set()
        current: dict[str, Path] = {}
        for rel, p in self._walk_files():
            if self.is_protected(rel):
                current[rel] = p
        for rel, data in self.original.items():
            if self.is_protected(rel):
                p = self.root / rel
                try:
                    if not p.exists() or p.read_bytes() != data:
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_bytes(data)
                        restored.add(rel)
                except OSError:
                    restored.add(rel)
        for rel, p in current.items():
            if rel not in self.original:
                try:
                    if p.is_file():
                        p.unlink()
                    restored.add(rel)
                except OSError:
                    restored.add(rel)
        return sorted(restored)

    def content_hashes(self) -> dict[str, str]:
        hashes = {}
        for rel, path in self._walk_files():
            try:
                if path.stat().st_size > MAX_SNAPSHOT_BYTES:
                    continue
                hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
        return hashes

    def touched_files(self) -> list[dict[str, str]]:
        current: dict[str, bytes] = {}
        for rel, p in self._walk_files():
            try:
                if p.stat().st_size <= MAX_SNAPSHOT_BYTES:
                    current[rel] = p.read_bytes()
            except OSError:
                continue
        result = []
        for rel in sorted(set(self.original) | set(current)):
            before = self.original.get(rel)
            after = current.get(rel)
            if before == after:
                continue
            status = "modified"
            if before is None:
                status = "added"
            elif after is None:
                status = "deleted"
            result.append({"path": rel, "status": status})
        return result

    def diff(self, max_chars: int = 120_000) -> tuple[str, bool]:
        chunks: list[str] = []
        truncated = False
        touched = {x["path"]: x["status"] for x in self.touched_files()}
        for rel, status in sorted(touched.items()):
            before_bytes = self.original.get(rel, b"")
            after_path = self.root / rel
            after_bytes = b""
            if after_path.is_file():
                try:
                    after_bytes = after_path.read_bytes()
                except OSError:
                    pass
            try:
                before = before_bytes.decode("utf-8").splitlines(keepends=True)
                after = after_bytes.decode("utf-8").splitlines(keepends=True)
            except UnicodeDecodeError:
                chunks.append(f"diff --binary {rel} ({status})\n")
                continue
            if before and not before[-1].endswith(("\n", "\r")):
                before[-1] += "\n\\ No newline at end of file\n"
            if after and not after[-1].endswith(("\n", "\r")):
                after[-1] += "\n\\ No newline at end of file\n"
            chunks.extend(difflib.unified_diff(
                before, after, fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3))
            if sum(len(x) for x in chunks) > max_chars:
                truncated = True
                break
        text = "".join(chunks)
        if len(text) > max_chars:
            text = text[:max_chars]
            truncated = True
        if truncated:
            text += "\n[diff truncated; inspect touched_files in the workdir]\n"
        return text, truncated
