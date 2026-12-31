"""Tests for incremental cost-reduction primitives in cua_delta."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cua_delta as d


def test_vision_jpeg_budget_tiers():
    full = 190 * 1024
    assert d.vision_jpeg_budget(0.0) < full          # 几乎没变化 -> 更省
    assert d.vision_jpeg_budget(0.01) < d.vision_jpeg_budget(0.05)
    assert d.vision_jpeg_budget(0.05) < d.vision_jpeg_budget(0.15)
    assert d.vision_jpeg_budget(0.15) < d.vision_jpeg_budget(0.5)
    assert d.vision_jpeg_budget(0.5) == full
    assert d.vision_jpeg_budget(None) == full        # 兼容旧调用
    assert d.vision_jpeg_budget(-1) == full
    assert d.vision_jpeg_budget(float("nan")) == full
    assert d.vision_jpeg_budget(0.0, floor=50_000) >= 50_000


def test_uia_brief_dedupe_and_limit():
    items = [
        {"type": "Button", "name": "允许"},
        {"type": "Button", "name": "允许"},
        {"kind": "menu", "name": "文件", "path": "文件 > 保存"},
        {"type": "Edit", "name": "地址"},
        {"type": "Hyperlink", "name": "链接"},
    ]
    out = d.uia_brief(items, limit=3)
    lines = out.splitlines()
    assert len(lines) == 3
    assert "允许" in lines[0]
    assert "菜单" in out
    assert out.count("允许") == 1


def test_changed_bbox_and_ratio():
    tw, th = 64, 36
    base = bytes([100] * (tw * th))
    same = bytes(base)
    assert d.changed_bbox(base, same, (1920, 1080)) is None
    # 只改右下角一个像素块
    changed = bytearray(base)
    changed[th - 1 * tw + (tw - 1)] = 200
    bbox = d.changed_bbox(base, bytes(changed), (1920, 1080), delta=12)
    assert bbox is not None
    x0, y0, x1, y1 = bbox
    assert x1 > x0 and y1 > y0 and x0 >= tw - 40
    assert d.changed_bbox(base, None, (1920, 1080)) is None
    assert d.changed_bbox(base, b"\x00", (1920, 1080)) is None


def test_roi_crop_small_region(tmp_path):
    from PIL import Image
    p = tmp_path / "shot.png"
    im = Image.new("RGB", (1000, 600), (255, 255, 255))
    for x in range(800, 820):
        for y in range(400, 420):
            im.putpixel((x, y), (0, 0, 0))
    im.save(p)
    out, offset = d.roi_crop(str(p), (800, 400, 820, 420), min_coverage=0.55, pad=20)
    assert out.endswith("_roi.png")
    assert offset == (780, 380)
    from PIL import Image as I
    with I.open(out) as crop:
        assert crop.size == (60, 60)


def test_roi_crop_large_or_missing_returns_original(tmp_path):
    from PIL import Image
    p = tmp_path / "shot.png"
    Image.new("RGB", (1000, 600)).save(p)
    out, offset = d.roi_crop(str(p), (0, 0, 1000, 600))
    assert out == str(p) and offset == (0, 0)
    out2, offset2 = d.roi_crop(str(tmp_path / "none.png"), (10, 10, 20, 20))
    assert offset2 == (0, 0)


def test_orchestrator_change_ratio_and_budget(monkeypatch):
    import voice_orchestrator as VO
    before = ("thumb", bytes([100] * (64 * 36)))
    same = ("thumb", bytes([100] * (64 * 36)))
    assert VO._her_screen_change_ratio(before, same) == 0.0
    diff = bytearray(before[1])
    for i in range(0, 64 * 36, 4):
        diff[i] = 200
    r = VO._her_screen_change_ratio(before, ("thumb", bytes(diff)))
    assert r is not None and 0 < r <= 1
    assert VO._her_screen_change_ratio(("hash", "a"), ("hash", "b")) is None
