#!/usr/bin/env python3
"""List and switch LX Music user-defined music sources."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "lx-music-desktop" / "LxDatas"
SOURCES_FILE = CONFIG_DIR / "user_api.json"
CONFIG_FILE = CONFIG_DIR / "config_v2.json"


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"读取失败 {path}: {exc}")


def sources() -> list[dict]:
    data = read_json(SOURCES_FILE)
    items = data.get("userApis")
    if not isinstance(items, list):
        raise SystemExit("user_api.json 中没有 userApis 列表")
    return items


def label(item: dict) -> str:
    parts = [item.get("name") or "(未命名)"]
    if item.get("version"):
        parts.append(f"v{item['version']}")
    if item.get("author"):
        parts.append(f"by {item['author']}")
    desc = (item.get("description") or "").strip()
    if desc:
        parts.append(f"- {desc[:60]}")
    return " ".join(parts)


def find(items: list[dict], query: str) -> dict:
    text = query.strip()
    if not text:
        raise SystemExit("请提供音源 id、名称或序号")
    if text.isdigit():
        idx = int(text)
        if 1 <= idx <= len(items):
            return items[idx - 1]
        if 0 <= idx < len(items):
            return items[idx]
    for item in items:
        if item.get("id") == text or item.get("name") == text:
            return item
    matches = [item for item in items if text in (item.get("name") or "")]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise SystemExit("多个音源匹配 %r: %s" % (text, ", ".join(i.get("name", "") for i in matches)))
    raise SystemExit("未找到音源: %r" % text)


def cmd_list(_args) -> int:
    items = sources()
    config = read_json(CONFIG_FILE)
    current = config.get("setting", {}).get("common.apiSource")
    for idx, item in enumerate(items, 1):
        mark = "*" if item.get("id") == current else " "
        print(f"{mark} {idx:2d}. {label(item)}")
        print(f"      id={item.get('id')}")
    print(f"\n当前音源: {current}")
    print(f"共 {len(items)} 个音源（* 为当前）")
    return 0


def cmd_current(_args) -> int:
    config = read_json(CONFIG_FILE)
    current = config.get("setting", {}).get("common.apiSource")
    item = next((i for i in sources() if i.get("id") == current), None)
    print("当前音源: %s" % (label(item) if item else f"{current}（未在 user_api.json 中找到）"))
    return 0


def cmd_set(args) -> int:
    items = sources()
    item = find(items, args.source)
    config = read_json(CONFIG_FILE)
    setting = config.setdefault("setting", {})
    old = setting.get("common.apiSource")
    if old == item.get("id"):
        print("音源未变化: %s" % label(item))
        return 0
    if args.dry_run:
        print("将切换: %s -> %s" % (old, item.get("id")))
        return 0
    try:
        shutil.copy2(CONFIG_FILE, CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak"))
    except OSError as exc:
        print("备份失败: %s" % exc, file=sys.stderr)
    setting["common.apiSource"] = item.get("id")
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_FILE)
    print("已切换音源: %s -> %s" % (old, label(item)))
    print("需要重启 LX Music 才能生效。")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="LX Music 音源切换工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出所有音源").set_defaults(func=cmd_list)
    sub.add_parser("current", help="显示当前音源").set_defaults(func=cmd_current)
    set_parser = sub.add_parser("set", help="切换音源")
    set_parser.add_argument("source", help="音源 id、名称或序号")
    set_parser.add_argument("--dry-run", action="store_true", help="只显示将要切换的音源")
    set_parser.set_defaults(func=cmd_set)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
