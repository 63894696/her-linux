"""web_search DuckDuckGo 解析的聚焦测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


FIXTURE_HTML = r"""
<div class="result results_links web-result ">
  <div class="links_main result__body">
    <h2 class="result__title">
      <a class="result__a" href="https://example.com/a">Result A</a>
    </h2>
    <div class="result__snippet">Snippet for A</div>
  </div>
</div>
<div class="result results_links web-result ">
  <div class="links_main result__body">
    <h2 class="result__title">
      <a class="result__a" href="https://example.com/b">Result B</a>
    </h2>
  </div>
</div>
<div class="result results_links web-result ">
  <div class="links_main result__body">
    <h2 class="result__title">
      <a class="result__a" href="https://example.com/c">Result C</a>
    </h2>
    <div class="result__snippet">Snippet for C</div>
  </div>
</div>
"""


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_web_search_ddg_block_parsing_keeps_snippet_alignment(monkeypatch):
    monkeypatch.setattr(vo, "_env_or_reg", lambda name: "")
    monkeypatch.setattr(
        vo.urllib.request, "urlopen",
        lambda *a, **k: _FakeResp(FIXTURE_HTML.encode("utf-8")),
    )

    out = vo.t_web_search("demo query", count=5)

    assert "Result A — https://example.com/a：Snippet for A" in out
    assert "Result B — https://example.com/b" in out
    assert "Snippet for C" not in out.split("Result B")[1].split("Result C")[0]
    assert "Result C — https://example.com/c：Snippet for C" in out


def test_web_search_ddg_respects_count(monkeypatch):
    monkeypatch.setattr(vo, "_env_or_reg", lambda name: "")
    monkeypatch.setattr(
        vo.urllib.request, "urlopen",
        lambda *a, **k: _FakeResp(FIXTURE_HTML.encode("utf-8")),
    )

    out = vo.t_web_search("demo query", count=2)
    assert "Result A" in out
    assert "Result B" in out
    assert "Result C" not in out
