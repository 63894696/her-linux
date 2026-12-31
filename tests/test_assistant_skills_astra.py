"""Tests for Awesome GPT-6.3 Astra case search integrated in assistant_skills."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import assistant_skills as a

SAMPLE = [
    {"id": "racing", "rank": 1, "category": "games", "stack": ["threejs"],
     "shares": ["recipe", "demo"],
     "title": {"en": "Open-world racing game", "zh": "开放世界赛车游戏"},
     "what": {"en": "Drive a car in a city", "zh": "在城市里开车"},
     "author": {"handle": "@skirano"}, "post": "https://x.com/skirano/status/1",
     "views": 672000, "statsAt": "2026-12-14T08:54:27Z",
     "authorSays": [{"en": "Built in 24 hours", "zh": "24 小时做成"}],
     "recipe": "https://example.com/racing.md"},
    {"id": "film", "rank": 2, "category": "av", "stack": ["blender"],
     "shares": ["recipe"],
     "title": {"en": "Launch film in code", "zh": "用代码做的发布片"},
     "what": {"en": "A 3D film rendered in Blender", "zh": "Blender 渲染的 3D 影片"},
     "author": {"handle": "@OpenAI"}, "post": "https://x.com/OpenAI/status/2",
     "views": 19200000, "statsAt": "2026-12-14T08:54:27Z",
     "authorSays": [], "recipe": None},
    {"id": "paint", "rank": 3, "category": "agents", "stack": [],
     "shares": ["notes"],
     "title": {"en": "Computer use running a test", "zh": "电脑操控自动跑测试"},
     "what": {"en": "Model drives the mouse in Windows Paint", "zh": "控制鼠标在 Windows 画图里作画"},
     "author": {"handle": "@UFO2002616"}, "post": "https://x.com/UFO2002616/status/3",
     "views": 50000, "statsAt": "2026-12-14T08:54:27Z",
     "authorSays": [{"en": "Controlled the mouse", "zh": "控制鼠标"}],
     "recipe": None},
]


def _write(path):
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in SAMPLE),
                    encoding="utf-8")
    return path


def test_load_and_english_search(tmp_path, monkeypatch):
    p = _write(tmp_path / "cases.jsonl")
    cases = a.load_astra_cases(p)
    assert len(cases) == 3
    got = a.search_astra_cases("racing game", limit=5, path=p)
    assert got[0]["id"] == "racing"


def test_chinese_2gram_search(tmp_path):
    p = _write(tmp_path / "cases.jsonl")
    got = a.search_astra_cases("开放世界赛车", limit=5, path=p)
    assert got[0]["id"] == "racing"


def test_filters_category_stack_shares(tmp_path):
    p = _write(tmp_path / "cases.jsonl")
    assert [c["id"] for c in a.search_astra_cases(category="games", path=p)] == ["racing"]
    assert [c["id"] for c in a.search_astra_cases(stack="blender", path=p)] == ["film"]
    assert [c["id"] for c in a.search_astra_cases(shares="recipe", path=p)] == ["racing", "film"]


def test_hint_cites_author_post_and_says(tmp_path):
    p = _write(tmp_path / "cases.jsonl")
    hint = a.astra_case_hint("赛车", limit=2, path=p)
    assert "社区案例" in hint
    assert "@skirano" in hint
    assert "https://x.com/skirano/status/1" in hint
    assert "作者说" in hint
    assert "复刻配方" in hint


def test_skill_hint_appends_astra_when_data_present(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(a, "CANDIDATES_DIR", tmp_path / "skills" / "candidates")
    monkeypatch.setattr(a, "INDEX_FILE", tmp_path / "skills" / "index.json")
    p = _write(tmp_path / "cases.jsonl")
    monkeypatch.setattr(a, "ASTRA_CASES_FILE", p)
    a._ensure_dir()
    a.record_task_skill("创建文本文件并写入 hello", "done", 1, "ok", ["write_file"])
    cid = a.load_candidates()[0]["id"]
    a.approve_skill(cid)
    # 目标命中技能卡时，技能卡在前、案例参考在后
    hint = a.skill_hint("创建文本文件 hello 开放世界赛车游戏")
    assert "可复用技能卡" in hint
    assert "GPT-6.3 Astra 创作参考" in hint
    # 纯创作目标没有匹配技能卡时，仍返回案例参考
    only_astra = a.skill_hint("开放世界赛车游戏")
    assert "可复用技能卡" not in only_astra
    assert "GPT-6.3 Astra 创作参考" in only_astra


def test_missing_file_degrades_to_empty():
    assert a.load_astra_cases("/nonexistent/astra_cases.jsonl") == []
    assert a.search_astra_cases("racing", path="/nonexistent/astra_cases.jsonl") == []
