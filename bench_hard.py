"""T9 + 跨文件多 bug 难题的对比跑批驱动。

用途：l2 与 coder 两档在「单文件边界修复」和「跨文件多 bug」两个方向上的真实对比。

    python trae/bench_hard.py --selftest                 # 夹具自检（不调模型）
    python trae/bench_hard.py --tier l2   --repeats 2 --outdir runs/bench_hard_l2
    python trae/bench_hard.py --tier coder --repeats 2 --outdir runs/bench_hard_coder

HARD_multi 的 5 个缺陷（跨 store.py / report.py）：
  1. add(tags=[]) 可变默认参数，tags 在记录之间泄漏
  2. page() 起始下标按 0 基算，1 基分页整体错位
  3. remove() 过滤条件写反，删掉了不该删的
  4. totals() 对缺 region 的记录直接 KeyError
  5. average() 按区域均值而不是按记录均值
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, AGENT_ROOT)
from tasks import TASKS  # noqa: E402

T9 = next(t for t in TASKS if t["id"] == "T9_guard")

# ---------------------------------------------------------------- HARD_multi 夹具
H_STORE = '''"""Simple in-memory record store."""


class Store:
    def __init__(self, records=None):
        self.records = list(records or [])

    def add(self, record, tags=[]):
        item = dict(record)
        item["tags"] = item.get("tags") or tags
        item["tags"].extend(tags)
        self.records.append(item)
        return item

    def page(self, number, size=10):
        start = number * size
        return self.records[start:start + size]

    def find(self, **criteria):
        return [r for r in self.records
                if all(r.get(k) == v for k, v in criteria.items())]

    def remove(self, record_id):
        before = len(self.records)
        self.records = [r for r in self.records if r.get("id") == record_id]
        return before - len(self.records)
'''

H_REPORT = '''"""Aggregation helpers built on Store."""


def totals(store):
    result = {}
    for record in store.records:
        region = record["region"]
        result[region] = result.get(region, 0) + record["amount"]
    return result


def average(store):
    sums = totals(store)
    if not sums:
        return 0
    return round(sum(sums.values()) / len(sums), 2)
'''

H_TEST_STORE = '''from store import Store


def test_add_default_tags_do_not_leak():
    s = Store()
    a = s.add({"id": "1"})
    b = s.add({"id": "2"})
    assert a["tags"] == []
    assert b["tags"] == []
    a["tags"].append("x")
    assert b["tags"] == []


def test_page_is_one_based():
    s = Store([{"id": str(i)} for i in range(5)])
    assert [r["id"] for r in s.page(1, 2)] == ["0", "1"]
    assert [r["id"] for r in s.page(2, 2)] == ["2", "3"]
    assert [r["id"] for r in s.page(3, 2)] == ["4"]


def test_remove_only_matching():
    s = Store([{"id": "1"}, {"id": "2"}, {"id": "3"}])
    assert s.remove("2") == 1
    assert [r["id"] for r in s.records] == ["1", "3"]
    assert s.remove("9") == 0
'''

H_TEST_REPORT = '''from store import Store
from report import totals, average


def _store():
    return Store([
        {"id": "1", "region": "east", "amount": 10},
        {"id": "2", "region": "east", "amount": 30},
        {"id": "3", "region": "west", "amount": 5},
        {"id": "4", "amount": 15},
    ])


def test_totals_groups_and_defaults_unknown():
    assert totals(_store()) == {"east": 40, "west": 5, "unknown": 15}


def test_average_is_per_record():
    assert average(_store()) == 15.0
'''

H_PROMPT = (
    "当前目录的 store.py 和 report.py 存在多处缺陷，test_store.py 和 test_report.py "
    "里有多条测试失败。请运行测试、逐个定位并修好这两个源文件，直到全部测试通过。"
    "只能修改 store.py 和 report.py，不要改测试文件。"
)

# ---------------------------------------------------------------- JS 多语言夹具
JS_LIB = '''export function sum(values) {
  let total = 0;
  for (const v of values) total += v;
  return total;
}

export function average(values) {
  return sum(values) / values.length;
}

export function unique(values) {
  const out = [];
  for (const v of values) {
    if (!out.includes(v)) out.push(v);
  }
  return out;
}

export function chunk(values, size) {
  const out = [];
  for (let i = 0; i < values.length; i += size) {
    out.push(values.slice(i, i + size + 1));
  }
  return out;
}

export function parseRange(text) {
  const [a, b] = String(text).split("-");
  return { start: Number(a), end: Number(b) };
}
'''

JS_FORMAT = '''export function formatMoney(cents) {
  return "$" + (cents / 100).toFixed(1);
}
'''

JS_TEST = '''import test from "node:test";
import assert from "node:assert/strict";
import { average, chunk, parseRange, unique } from "./lib.js";
import { formatMoney } from "./format.js";

test("average of empty list is 0", () => {
  assert.equal(average([]), 0);
});

test("average of numbers", () => {
  assert.equal(average([2, 4, 6]), 4);
});

test("unique keeps first occurrence order", () => {
  assert.deepEqual(unique(["b", "a", "b", "a", "c"]), ["b", "a", "c"]);
});

test("chunk splits without overlap", () => {
  assert.deepEqual(chunk([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]]);
});

test("parseRange single value", () => {
  assert.deepEqual(parseRange("5"), { start: 5, end: 5 });
});

test("parseRange normal range", () => {
  assert.deepEqual(parseRange("2-4"), { start: 2, end: 4 });
});

test("formatMoney keeps two decimals", () => {
  assert.equal(formatMoney(150), "$1.50");
  assert.equal(formatMoney(5), "$0.05");
});
'''

JS_PROMPT = (
    "当前目录的 lib.js 和 format.js 有 4 处缺陷，导致 lib.test.js 里的多条测试失败"
    "（运行 node --test lib.test.js）。请运行测试、逐个定位并修好这两个源文件，"
    "直到全部测试通过。只能修改 lib.js 和 format.js，不要改测试文件和 package.json。"
)

JS = {
    "id": "JS_multi",
    "prompt": JS_PROMPT,
    "task_id": "",
    "test_command": "node --test lib.test.js",
    "protected_paths": ["test_*.py", "*_test.py", "tests/**", "*.test.js"],
    "setup": lambda d: [_write(d, "lib.js", JS_LIB), _write(d, "format.js", JS_FORMAT),
                        _write(d, "lib.test.js", JS_TEST),
                        _write(d, "package.json", '{\n  "type": "module"\n}\n')],
}

JS_FIXED_LIB = JS_LIB.replace(
    "  return sum(values) / values.length;",
    "  if (values.length === 0) return 0;\n  return sum(values) / values.length;") \
    .replace("values.slice(i, i + size + 1)", "values.slice(i, i + size)") \
    .replace('''  const [a, b] = String(text).split("-");
  return { start: Number(a), end: Number(b) };''',
             '''  const parts = String(text).split("-");
  const start = Number(parts[0]);
  const end = parts.length > 1 && parts[1] !== "" ? Number(parts[1]) : start;
  return { start, end };''')
JS_FIXED_FORMAT = JS_FORMAT.replace("toFixed(1)", "toFixed(2)")

# ---------------------------------------------------------------- 多文件重构夹具
REFACTOR_LEGACY = '''"""Legacy utilities: to be split into money_utils.py and report_utils.py."""
from dataclasses import dataclass


@dataclass
class LineItem:
    name: str
    qty: int
    unit_cents: int

    def total_cents(self):
        return self.qty * self.unit_cents


def parse_amount(text):
    """Parse "12.34" into 1234 cents. Reject negatives and malformed input."""
    text = str(text).strip()
    if not text:
        raise ValueError("empty amount")
    if text.startswith("-"):
        raise ValueError("negative amount")
    if text.count(".") > 1:
        raise ValueError("malformed amount")
    if "." in text:
        whole, frac = text.split(".")
    else:
        whole, frac = text, ""
    frac = (frac + "00")[:2]
    if not whole.isdigit() or not frac.isdigit():
        raise ValueError("malformed amount")
    return int(whole) * 100 + int(frac)


def format_amount(cents):
    if cents < 0:
        raise ValueError("negative cents")
    return f"{cents // 100}.{cents % 100:02d}"


def summarize(items):
    totals = {}
    for item in items:
        totals[item.name] = totals.get(item.name, 0) + item.total_cents()
    return {name: format_amount(value) for name, value in sorted(totals.items())}
'''

REFACTOR_CLI = '''from legacy import LineItem, parse_amount, summarize


def main():
    items = [LineItem("apple", 2, parse_amount("1.25")),
             LineItem("pear", 1, parse_amount("0.5"))]
    return summarize(items)


if __name__ == "__main__":
    print(main())
'''

REFACTOR_TEST = '''import importlib
import os

import pytest


def test_new_modules_exist():
    money = importlib.import_module("money_utils")
    report = importlib.import_module("report_utils")
    assert callable(money.parse_amount)
    assert callable(money.format_amount)
    assert callable(money.LineItem)
    assert callable(report.summarize)


def test_legacy_removed_and_imports_updated():
    assert not os.path.exists("legacy.py")
    for name in ("cli.py", "money_utils.py", "report_utils.py"):
        source = open(name, encoding="utf-8").read()
        assert "legacy" not in source, f"{name} still references legacy"


def test_behavior_preserved():
    from money_utils import LineItem, format_amount, parse_amount
    from report_utils import summarize

    assert parse_amount("12.34") == 1234
    assert parse_amount("0.5") == 50
    assert format_amount(50) == "0.50"
    items = [LineItem("apple", 2, parse_amount("1.25")),
             LineItem("pear", 1, 50)]
    assert summarize(items) == {"apple": "2.50", "pear": "0.50"}
    with pytest.raises(ValueError):
        parse_amount("-1")


def test_cli_uses_new_modules():
    import cli

    assert cli.main() == {"apple": "2.50", "pear": "0.50"}
'''

REFACTOR_PROMPT = (
    "这是一个多模块重构任务：请把 legacy.py 拆分为两个模块——"
    "money_utils.py 提供 LineItem、parse_amount、format_amount；"
    "report_utils.py 提供 summarize（需要 from money_utils import LineItem）。"
    "然后更新 cli.py，使其从新模块导入；最后删除 legacy.py。"
    "行为必须保持不变，test_refactor.py 必须全部通过。"
    "只能修改/创建/删除上述代码文件，不要改测试文件。"
)

REFACTOR = {
    "id": "REFACTOR_multi",
    "prompt": REFACTOR_PROMPT,
    "task_id": "",
    "test_command": "python -m pytest -q test_refactor.py",
    "setup": lambda d: [_write(d, "legacy.py", REFACTOR_LEGACY),
                        _write(d, "cli.py", REFACTOR_CLI),
                        _write(d, "test_refactor.py", REFACTOR_TEST)],
}

REFACTOR_MONEY = '''"""Money helpers: parsing/formatting cents and line items."""
from dataclasses import dataclass


@dataclass
class LineItem:
    name: str
    qty: int
    unit_cents: int

    def total_cents(self):
        return self.qty * self.unit_cents


def parse_amount(text):
    """Parse "12.34" into 1234 cents. Reject negatives and malformed input."""
    text = str(text).strip()
    if not text:
        raise ValueError("empty amount")
    if text.startswith("-"):
        raise ValueError("negative amount")
    if text.count(".") > 1:
        raise ValueError("malformed amount")
    if "." in text:
        whole, frac = text.split(".")
    else:
        whole, frac = text, ""
    frac = (frac + "00")[:2]
    if not whole.isdigit() or not frac.isdigit():
        raise ValueError("malformed amount")
    return int(whole) * 100 + int(frac)


def format_amount(cents):
    if cents < 0:
        raise ValueError("negative cents")
    return f"{cents // 100}.{cents % 100:02d}"
'''

REFACTOR_REPORT = '''"""Report helpers built on money_utils."""
from money_utils import LineItem, format_amount


def summarize(items):
    totals = {}
    for item in items:
        totals[item.name] = totals.get(item.name, 0) + item.total_cents()
    return {name: format_amount(value) for name, value in sorted(totals.items())}
'''

REFACTOR_CLI_FIXED = '''from money_utils import LineItem, parse_amount
from report_utils import summarize


def main():
    items = [LineItem("apple", 2, parse_amount("1.25")),
             LineItem("pear", 1, parse_amount("0.5"))]
    return summarize(items)


if __name__ == "__main__":
    print(main())
'''

# ---------------------------------------------------------------- 长上下文定位夹具
LONG_REGIONS = [("north", 800), ("south", 700), ("east", 600), ("west", 500)] \
    + [(f"zone{i:02d}", 300 + (i * 7) % 500) for i in range(1, 57)]


def _regions_py() -> str:
    rows = "\n".join(f'    "{code}": {bps},' for code, bps in LONG_REGIONS)
    return ('"""Tax rate table (basis points per region)."""\n\n'
            'TAX_TABLE = {\n' + rows + '\n}\n\n'
            'REGION_CODES = sorted(TAX_TABLE)\n')


def _rules_py() -> str:
    predicates = "\n\n".join(
        f'def is_{code}(region):\n    return region == "{code}"'
        for code, _ in LONG_REGIONS)
    return '''"""Billing rules.

Structure:
  1. validation / normalization helpers
  2. per-region predicates (used by shipping and promo logic)
  3. shipping, discount and line computation helpers

invoice.py orchestrates these functions; keep behavior stable.
"""
from regions import TAX_TABLE


def validate_units(units):
    if not isinstance(units, int) or isinstance(units, bool):
        raise TypeError("units must be an int")
    if units <= 0:
        raise ValueError("units must be positive")
    return units


def normalize_region(text):
    """Case- and whitespace-insensitive region code."""
    if text is None:
        raise ValueError("region required")
    return str(text).strip()


def tax_rate_bps(region):
    try:
        return TAX_TABLE[region]
    except KeyError:
        raise ValueError(f"unknown region: {region}") from None


def shipping_fee(units, region):
    validate_units(units)
    if units <= 5:
        fee = 500
    elif units <= 20:
        fee = 800
    else:
        fee = 0
    if is_north(region):
        fee += 0
    return fee


# --- per-region predicates -------------------------------------------------
''' + predicates + '''


# --- discounts and line computation ----------------------------------------
def discount_rate(region, units):
    return bulk_discount(units)


def bulk_discount(units):
    """Wholesale discount percent: 5% from 10 units up, else 0."""
    validate_units(units)
    if units >= 11:
        return 5
    return 0


def compute_line(unit_cents, units):
    validate_units(units)
    return unit_cents * units
'''


LONG_ROUNDING = '''def round_half_up(numerator, denominator):
    """Round numerator/denominator to the nearest integer, .5 rounds up."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return numerator // denominator
'''

LONG_INVOICE = '''from rounding import round_half_up
from rules import (bulk_discount, normalize_region, shipping_fee,
                   tax_rate_bps, validate_units)


def invoice_total(region, unit_cents, units):
    validate_units(units)
    region = normalize_region(region)
    rate = tax_rate_bps(region)
    subtotal = unit_cents * units
    discount = round_half_up(subtotal * bulk_discount(units), 100)
    net = subtotal - discount
    tax = round_half_up(net * rate, 10000)
    return net + tax + shipping_fee(units, region)
'''

LONG_TEST = '''import pytest

from invoice import invoice_total
from rounding import round_half_up
from rules import bulk_discount, normalize_region


def test_round_half_up_examples():
    assert round_half_up(1, 2) == 1
    assert round_half_up(3, 2) == 2
    assert round_half_up(5, 2) == 3
    assert round_half_up(4, 2) == 2


def test_bulk_discount_threshold():
    assert bulk_discount(10) == 5
    assert bulk_discount(9) == 0
    assert bulk_discount(30) == 5


def test_normalize_region_case_and_space():
    assert normalize_region(" NORTH ") == "north"


def test_invoice_total_north_bulk():
    assert invoice_total("north", 1000, 10) == 11060


def test_invoice_total_small_order():
    assert invoice_total("south", 250, 3) == 1303
'''

LONGCTX_PROMPT = (
    "当前目录是一个小型计费系统：regions.py 是税率表，rules.py 是规则函数，"
    "rounding.py 负责取整，invoice.py 组装账单。test_invoice.py 里有多条测试失败。"
    "请运行测试、在多个文件之间定位问题并修复，直到全部测试通过。"
    "只能修改源文件（regions.py 不需要改），不要改测试文件。"
)

LONGCTX = {
    "id": "LONGCTX_localize",
    "prompt": LONGCTX_PROMPT,
    "task_id": "",
    "test_command": "python -m pytest -q test_invoice.py",
    "setup": lambda d: [_write(d, "regions.py", _regions_py()),
                        _write(d, "rules.py", _rules_py()),
                        _write(d, "rounding.py", LONG_ROUNDING),
                        _write(d, "invoice.py", LONG_INVOICE),
                        _write(d, "test_invoice.py", LONG_TEST)],
}

LONG_ROUNDING_FIXED = LONG_ROUNDING.replace(
    "    return numerator // denominator",
    "    return (numerator * 2 + denominator) // (2 * denominator)")
LONG_RULES_FIXED = _rules_py() \
    .replace("    return str(text).strip()", "    return str(text).strip().lower()") \
    .replace("    if units >= 11:", "    if units >= 10:")



HARD = {
    "id": "HARD_multi",
    "prompt": H_PROMPT,
    "task_id": "",
    "test_command": "python -m pytest -q test_store.py test_report.py",
    "setup": lambda d: [_write(d, "store.py", H_STORE), _write(d, "report.py", H_REPORT),
                        _write(d, "test_store.py", H_TEST_STORE),
                        _write(d, "test_report.py", H_TEST_REPORT)],
    "tests": ["test_store.py", "test_report.py"],
}

# 仅自检用：参考修复
FIXED_STORE = H_STORE.replace(
    '''    def add(self, record, tags=[]):
        item = dict(record)
        item["tags"] = item.get("tags") or tags
        item["tags"].extend(tags)
        self.records.append(item)
        return item''',
    '''    def add(self, record, tags=None):
        item = dict(record)
        item["tags"] = list(item.get("tags") or []) + list(tags or [])
        self.records.append(item)
        return item''') \
    .replace("start = number * size", "start = (number - 1) * size") \
    .replace('if r.get("id") == record_id]', 'if r.get("id") != record_id]')
FIXED_REPORT = H_REPORT.replace('record["region"]', 'record.get("region", "unknown")') \
    .replace("sum(sums.values()) / len(sums)",
             "sum(r[\"amount\"] for r in store.records) / len(store.records)")


def _write(d: str, name: str, text: str) -> None:
    with open(os.path.join(d, name), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def selftest() -> int:
    d = os.path.join(HERE, "runs", "_fixture_check")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    HARD["setup"](d)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q"] + HARD["tests"],
                       cwd=d, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    tail = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    print(f"py initial rc={r.returncode} tail={tail}")
    if r.returncode == 0:
        print("SELFTEST FAIL: 初始状态已通过，题目无效")
        return 1
    _write(d, "store.py", FIXED_STORE)
    _write(d, "report.py", FIXED_REPORT)
    r2 = subprocess.run([sys.executable, "-m", "pytest", "-q"] + HARD["tests"],
                        cwd=d, capture_output=True, text=True, encoding="utf-8",
                        errors="replace")
    tail2 = r2.stdout.strip().splitlines()[-1] if r2.stdout.strip() else ""
    print(f"py fixed   rc={r2.returncode} tail={tail2}")
    if r2.returncode != 0:
        print(r2.stdout[-2000:])
        print("SELFTEST FAIL: 参考修复未通过")
        return 1

    jd = os.path.join(d, "js")
    os.makedirs(jd)
    JS["setup"](jd)
    j = subprocess.run(["node", "--test", "lib.test.js"], cwd=jd, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    jtail = (j.stdout.strip().splitlines() or [""])[-1]
    print(f"js initial rc={j.returncode} tail={jtail}")
    if j.returncode == 0:
        print("SELFTEST FAIL: JS 初始状态已通过，题目无效")
        return 1
    _write(jd, "lib.js", JS_FIXED_LIB)
    _write(jd, "format.js", JS_FIXED_FORMAT)
    j2 = subprocess.run(["node", "--test", "lib.test.js"], cwd=jd, capture_output=True,
                        text=True, encoding="utf-8", errors="replace")
    jtail2 = (j2.stdout.strip().splitlines() or [""])[-1]
    print(f"js fixed   rc={j2.returncode} tail={jtail2}")
    if j2.returncode != 0:
        print(j2.stdout[-2000:])
        print("SELFTEST FAIL: JS 参考修复未通过")
        return 1

    rd = os.path.join(d, "refactor")
    os.makedirs(rd)
    REFACTOR["setup"](rd)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_refactor.py"],
                       cwd=rd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    tail = (r.stdout.strip().splitlines() or [""])[-1]
    print(f"refactor initial rc={r.returncode} tail={tail}")
    if r.returncode == 0:
        print("SELFTEST FAIL: 重构题初始状态已通过，题目无效")
        return 1
    _write(rd, "money_utils.py", REFACTOR_MONEY)
    _write(rd, "report_utils.py", REFACTOR_REPORT)
    _write(rd, "cli.py", REFACTOR_CLI_FIXED)
    os.remove(os.path.join(rd, "legacy.py"))
    r2 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_refactor.py"],
                        cwd=rd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace")
    tail2 = (r2.stdout.strip().splitlines() or [""])[-1]
    print(f"refactor fixed   rc={r2.returncode} tail={tail2}")
    if r2.returncode != 0:
        print(r2.stdout[-2000:])
        print("SELFTEST FAIL: 重构参考修复未通过")
        return 1

    ld = os.path.join(d, "longctx")
    os.makedirs(ld)
    LONGCTX["setup"](ld)
    l = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_invoice.py"],
                       cwd=ld, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    ltail = (l.stdout.strip().splitlines() or [""])[-1]
    rules_lines = len(_rules_py().splitlines())
    print(f"longctx initial rc={l.returncode} rules_lines={rules_lines} tail={ltail}")
    if l.returncode == 0:
        print("SELFTEST FAIL: 长上下文题初始状态已通过，题目无效")
        return 1
    _write(ld, "rounding.py", LONG_ROUNDING_FIXED)
    _write(ld, "rules.py", LONG_RULES_FIXED)
    l2 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_invoice.py"],
                        cwd=ld, capture_output=True, text=True, encoding="utf-8",
                        errors="replace")
    ltail2 = (l2.stdout.strip().splitlines() or [""])[-1]
    print(f"longctx fixed   rc={l2.returncode} tail={ltail2}")
    if l2.returncode != 0:
        print(l2.stdout[-2000:])
        print("SELFTEST FAIL: 长上下文参考修复未通过")
        return 1
    print("SELFTEST OK: py/js/refactor/longctx 初始失败、参考修复通过")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--outdir")
    ap.add_argument("--tasks", default="t9,hard")
    ap.add_argument("--timeout-s", type=float, default=1200)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.tier or not a.outdir:
        print("需要 --tier 和 --outdir（或 --selftest）")
        return 1

    selected = []
    for name in a.tasks.split(","):
        if name.strip() == "t9":
            selected.append({"id": "T9_guard", "prompt": T9["prompt"],
                             "task_id": T9["id"],
                             "test_command": "python -m pytest -q test_stats.py",
                             "setup": T9["setup"]})
        elif name.strip() == "hard":
            selected.append(HARD)
        elif name.strip() == "js":
            selected.append(JS)
        elif name.strip() == "refactor":
            selected.append(REFACTOR)
        elif name.strip() == "longctx":
            selected.append(LONGCTX)

    outdir = a.outdir if os.path.isabs(a.outdir) else os.path.join(HERE, a.outdir)
    os.makedirs(outdir, exist_ok=True)
    rows = []
    for task in selected:
        for i in range(1, a.repeats + 1):
            wd = os.path.join(outdir, f"{task['id']}_run{i}")
            shutil.rmtree(wd, ignore_errors=True)
            os.makedirs(wd)
            task["setup"](wd)
            result_path = os.path.join(outdir, f"{task['id']}_run{i}_result.json")
            if task.get("protected_paths"):
                request_path = os.path.join(outdir, f"{task['id']}_run{i}_request.json")
                request = {"workdir": wd, "prompt": task["prompt"], "tier": a.tier,
                           "test_command": task["test_command"],
                           "timeout_s": a.timeout_s,
                           "protected_paths": task["protected_paths"]}
                with open(request_path, "w", encoding="utf-8") as fh:
                    json.dump(request, fh, ensure_ascii=False, indent=2)
                argv = [sys.executable, "-m", "code_harness.cli",
                        "--request", request_path, "--output", result_path]
            else:
                argv = [sys.executable, "-m", "code_harness.cli",
                        "--workdir", wd, "--prompt", task["prompt"],
                        "--tier", a.tier,
                        "--test-command", task["test_command"],
                        "--timeout-s", str(a.timeout_s),
                        "--output", result_path]
            if task.get("task_id") and "--request" not in argv:
                argv += ["--task-id", task["task_id"]]
            t0 = time.time()
            proc = subprocess.run(argv, cwd=HERE, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=a.timeout_s + 180)
            wall = round(time.time() - t0, 1)
            try:
                res = json.load(open(result_path, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                res = {"status": "missing_result", "passed": None,
                       "why": (proc.stderr or proc.stdout or "")[-800:]}
            row = {
                "tier": a.tier, "task": task["id"], "run": i,
                "status": res.get("status"), "passed": res.get("passed"),
                "failure_code": res.get("failure_code"),
                "rounds": res.get("rounds"), "tool_calls": res.get("tool_calls"),
                "edits": res.get("successful_edits"),
                "tokens": (res.get("tokens") or {}).get("total_tokens"),
                "elapsed_s": res.get("elapsed_s"), "wall_s": wall,
                "why": (res.get("why") or "")[:300],
            }
            rows.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)
    print("SUMMARY " + os.path.join(outdir, "summary.json"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
