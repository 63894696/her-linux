"""Job 字节级 journal：提交前快照工作区原始字节，供 rollback 恢复（对齐 tandem-mcp）。

- snapshot(workdir, journal_path)：把工作区文件字节 base64 存入 journal.json（含哈希）。
- restore(workdir, journal_path)：把工作区恢复到快照时的字节状态，
  恢复被修改/删除的文件，删除快照后新增的文件；返回恢复清单。
- 只快照小于 max_bytes 的文件，跳过 IGNORE_DIRS（与 workspace.py 一致）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

IGNORE_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules",
               ".venv", "venv", ".mypy_cache", ".ruff_cache"}
MAX_BYTES = 2 * 1024 * 1024


def _walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            yield rel, p


def snapshot(workdir: str, journal_path: str, max_bytes: int = MAX_BYTES) -> dict:
    root = Path(os.path.abspath(workdir)).resolve()
    files: dict[str, dict] = {}
    for rel, p in _walk(root):
        try:
            if p.stat().st_size > max_bytes:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        files[rel] = {"sha256": hashlib.sha256(data).hexdigest(),
                      "b64": base64.b64encode(data).decode("ascii")}
    journal = {"workdir": str(root), "files": files}
    os.makedirs(os.path.dirname(os.path.abspath(journal_path)), exist_ok=True)
    tmp = journal_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(journal, f, ensure_ascii=False)
    os.replace(tmp, journal_path)
    return {"files": len(files), "journal": journal_path}


def restore(workdir: str, journal_path: str) -> dict:
    with open(journal_path, encoding="utf-8") as f:
        journal = json.load(f)
    root = Path(os.path.abspath(workdir)).resolve()
    orig = journal.get("files", {})
    restored: list[str] = []
    created: list[str] = []
    # 1) 恢复快照中存在、但当前被改/被删的文件
    for rel, meta in orig.items():
        p = root / rel
        data = base64.b64decode(meta["b64"])
        try:
            if not p.exists() or p.read_bytes() != data:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                restored.append(rel)
        except OSError:
            restored.append(rel)
    # 2) 删除快照后新增的文件
    for rel, p in _walk(root):
        if rel not in orig:
            try:
                if p.is_file():
                    p.unlink()
                created.append(rel)
            except OSError:
                pass
    return {"restored": sorted(restored), "removed": sorted(created),
            "workdir": str(root)}


def selftest() -> None:
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="journal_")
    jp = os.path.join(d, "journal.json")
    wd = os.path.join(d, "work")
    os.makedirs(wd)
    open(os.path.join(wd, "a.py"), "w").write("def f(): return 1\n")
    open(os.path.join(wd, "test_a.py"), "w").write("assert True\n")
    s = snapshot(wd, jp)
    assert s["files"] == 2, s
    # 改动 + 删除 + 新增
    open(os.path.join(wd, "a.py"), "w").write("def f(): return 999\n")
    os.remove(os.path.join(wd, "test_a.py"))
    open(os.path.join(wd, "new.py"), "w").write("junk\n")
    r = restore(wd, jp)
    assert r["restored"] == ["a.py", "test_a.py"], r
    assert r["removed"] == ["new.py"], r
    assert open(os.path.join(wd, "a.py")).read() == "def f(): return 1\n"
    assert open(os.path.join(wd, "test_a.py")).read() == "assert True\n"
    assert not os.path.exists(os.path.join(wd, "new.py"))
    shutil.rmtree(d, ignore_errors=True)
    print("JOURNAL SELFTEST OK — 字节级快照/恢复/删除新增全通过")


if __name__ == "__main__":
    selftest()
