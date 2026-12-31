"""CUA 感知循环的增量降本原语（纯函数，双平台）。

目标：不改「截图→视觉模型→动作」的回合制架构，只减少每一步的图片 token
与不必要的 VLM 往返。供 voice_orchestrator 调用，不依赖其全局状态。

三个原语：
- vision_jpeg_budget: 按画面变化幅度分档压缩上送 JPEG 体积（零坐标风险）。
- uia_brief: 把 UIA 控件清单压成精简文本，供「UIA 优先」精准点击，少走看图轮次。
- changed_bbox / roi_crop: 由缩略图差分推算变化区域，可选只上送变化 ROI。
"""
from __future__ import annotations

import os
from typing import Any

_THUMB_SIZE = (64, 36)


def vision_jpeg_budget(change_ratio: float | None,
                       full: int = 190 * 1024,
                       floor: int = 40 * 1024) -> int:
    """按画面变化比例给出本步 JPEG 字节上限。

    change_ratio 为 0~1 的变化像素占比；None/非法值回退 full（向后兼容）。
    变化越小，上送图片越省 token；下限 floor 保证文字/按钮仍可读。
    """
    try:
        ratio = float(change_ratio)
    except (TypeError, ValueError):
        return int(full)
    if ratio < 0 or ratio != ratio:  # NaN
        return int(full)
    if ratio < 0.02:
        factor = 0.45
    elif ratio < 0.08:
        factor = 0.70
    elif ratio < 0.25:
        factor = 0.85
    else:
        factor = 1.0
    return max(int(floor), min(int(full), int(full * factor)))


def uia_brief(items: list[dict[str, Any]], limit: int = 25) -> str:
    """把 win_cua._elements 风格的控件清单压成一行一条的精简摘要。"""
    seen: set[str] = set()
    lines: list[str] = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        kind = str(it.get("kind") or "")
        if kind == "menu":
            lines.append("菜单：" + str(it.get("path") or name)[:80])
        else:
            typ = str(it.get("type") or "控件")
            lines.append(f"{typ}：{name[:80]}")
        if len(lines) >= max(1, int(limit or 25)):
            break
    return "\n".join(lines)


def changed_bbox(before: bytes | None, after: bytes | None,
                 size: tuple[int, int],
                 thumb_size: tuple[int, int] = _THUMB_SIZE,
                 delta: int = 12,
                 min_hit: int = 1) -> tuple[int, int, int, int] | None:
    """比较两张等长灰度缩略图，返回变化区域在原图中的 bbox；无变化返回 None。"""
    if not before or not after or len(before) != len(after):
        return None
    tw, th = int(thumb_size[0]), int(thumb_size[1])
    if len(before) != tw * th or tw <= 0 or th <= 0:
        return None
    w, h = int(size[0]), int(size[1])
    sx, sy = w / tw, h / th
    min_x, min_y, max_x, max_y = tw, th, -1, -1
    hits = 0
    for idx, (a, b) in enumerate(zip(before, after)):
        if abs(a - b) <= delta:
            continue
        hits += 1
        if hits < min_hit:
            continue
        ty, tx = divmod(idx, tw)
        if tx < min_x:
            min_x = tx
        if tx > max_x:
            max_x = tx
        if ty < min_y:
            min_y = ty
        if ty > max_y:
            max_y = ty
    if max_x < min_x or hits < min_hit:
        return None
    x0 = max(0, int(min_x * sx) - 1)
    y0 = max(0, int(min_y * sy) - 1)
    x1 = min(w, int((max_x + 1) * sx) + 1)
    y1 = min(h, int((max_y + 1) * sy) + 1)
    return (x0, y0, x1, y1)


def roi_crop(path: str, bbox: tuple[int, int, int, int] | None,
             min_coverage: float = 0.55,
             pad: int = 40) -> tuple[str, tuple[int, int]]:
    """变化区域足够小时裁图，返回 (新图路径, 左上角偏移)；否则返回 (原图, (0,0))。

    调用方需把模型给出的裁剪图坐标加上 offset 才得到全图坐标。
    """
    if not path or not os.path.isfile(path) or not bbox:
        return path, (0, 0)
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
            x0, y0, x1, y1 = bbox
            x0 = max(0, int(x0) - pad)
            y0 = max(0, int(y0) - pad)
            x1 = min(w, int(x1) + pad)
            y1 = min(h, int(y1) + pad)
            if x1 <= x0 or y1 <= y0:
                return path, (0, 0)
            coverage = (x1 - x0) * (y1 - y0) / max(1.0, float(w * h))
            if coverage >= min_coverage:
                return path, (0, 0)
            crop = im.crop((x0, y0, x1, y1))
            out = os.path.splitext(path)[0] + "_roi.png"
            crop.save(out)
            return (out if os.path.isfile(out) else path), (x0, y0)
    except Exception:  # noqa: BLE001
        return path, (0, 0)
