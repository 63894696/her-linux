"""Prepare an isolated cloud-code task directory and export its unified diff.

This helper never commits, resets, cleans, or writes back to the source repo.
Only explicitly listed files are copied. The manifest records source SHA256 so
a later manual merge can detect that the main workspace changed meanwhile.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import time


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def prepare(source: str, destination: str, files: list[str], task: str) -> dict:
    source = os.path.abspath(source)
    destination = os.path.abspath(destination)
    if os.path.exists(destination):
        raise FileExistsError(f"refusing to overwrite existing task dir: {destination}")
    os.makedirs(destination, exist_ok=False)
    rows = []
    for rel in files:
        rel = rel.replace("\\", "/").lstrip("/")
        src = os.path.abspath(os.path.join(source, rel))
        if src != source and not src.startswith(source + os.sep):
            raise ValueError(f"path escapes source: {rel}")
        if not os.path.isfile(src):
            raise FileNotFoundError(src)
        dst = os.path.join(destination, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        rows.append({"path": rel, "sha256": sha256(src), "bytes": os.path.getsize(src)})
    manifest = {"source_root": source, "created": time.time(), "task": task,
                "files": rows, "merge_policy": "manual after independent review"}
    with open(os.path.join(destination, "task_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--destination", required=True)
    ap.add_argument("--files", nargs="+", required=True)
    ap.add_argument("--task", default="")
    a = ap.parse_args()
    print(json.dumps(prepare(a.source, a.destination, a.files, a.task),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
