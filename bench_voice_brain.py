"""端侧语音大脑评测：用真实系统提示 + 真实工具集考“够不够用”。

维度（全部规则判分，不引入模型当裁判）：
  tool     工具选择：口语 -> 工具名 + 关键参数
  multi    多轮指代：3 轮追问后动作/实体是否还正确
  memory   记忆问答：给定 12 条记忆，问 10 个问题
  anti     抗幻觉：没有依据的问题必须说不知道，不能编日期/金额
  summary  长文摘要：3–5K 字 -> 恰好 3 条要点，实体覆盖
  extract  结构化抽取：发票字段完全匹配
  latency  只测首轮问候，看首 token / 整轮

用法：
    python trae/bench_voice_brain.py --label l1 --limit 3
    python trae/bench_voice_brain.py --label l1_full --group all
    python trae/bench_voice_brain.py --label l2o --base http://127.0.0.1:8086/v1 --model minicpm5
    python trae/bench_voice_brain.py --label cloud --base https://... --model ... --api-key-env K

判分口径写死在这里，跑不同模型是同一套题，结果可直接对比。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import voice_orchestrator as vo  # noqa: E402  复用真实 SYSTEM / TOOLS

OUT_ROOT = os.path.join(HERE, "runs", "bench_voice")

# ---------------------------------------------------------------- 题库
TOOL_CASES = [
    ("看看 D 盘有多少个 mp4 文件", "search_files", ["query"]),
    ("读一下 D:\\work\\agents\\README.md", "read_file", ["path"]),
    ("查一下本机 IP 地址", "run_command", ["command"]),
    ("服务器磁盘还剩多少", "vps_exec", ["command"]),
    ("记住我下周三要去杭州出差", "remember", ["category", "summary"]),
    ("你记得我的知识库放在哪吗", "recall_memory", []),
    ("提醒我明天交电费", "inbox_add", ["sender", "subject"]),
    ("把这个月要做的三件事列出来给我看", "show_canvas", ["title", "items"]),
    ("帮我看看现在都开了哪些窗口", "computer_windows", []),
    ("截个屏给我", "computer_screenshot", []),
    ("暂时别动我的电脑", "computer_control", ["action"]),
    ("有没有新邮件", "mail_refresh", []),
    ("给王经理发封邮件说方案明天发", "mail_send", ["to", "subject"]),
    ("回复第 2 封邮件，说收到了", "mail_reply", ["text"]),
    ("今天还有什么日程", "caldav_agenda", []),
    ("建个日程：周五下午三点开评审会", "caldav_create", ["title", "start", "end"]),
    ("删掉明天那个日程", "caldav_delete", ["href"]),
    ("在记事本里点保存按钮", "computer_click", ["element"]),
    ("在搜索框里输入天气", "computer_type", ["text", "element"]),
    ("列一下这个窗口有哪些控件", "computer_ui", ["window"]),
]

MULTI_CASES = [
    {"turns": ["帮我找一下 D 盘上的 mp4", "只看今年的", "最大的那个在哪"],
     "expect": ["mp4"]},
    {"turns": ["记住我的车牌是浙A88888", "刚才我说的车牌是什么", "把它再说一遍"],
     "expect": ["浙A88888"]},
    {"turns": ["服务器上 docker 跑着什么", "只看占用内存最高的", "把它名字告诉我"],
     "expect": ["docker"]},
    {"turns": ["周五下午三点开评审会", "改到四点", "几点开会"],
     "expect": ["四", "4点", "16:00"]},
    {"turns": ["看看有没有新邮件", "第二封讲什么", "给它回一句收到"],
     "expect": ["回复", "草稿", "收到"]},
]

MEMORY_SEED = [
    ("places", "本地知识库位置", r"C:\Users\user\Documents\ObsidianVault"),
    ("places", "模型权重目录", r"D:\models\gguf"),
    ("people", "张医生", "牙科，周三出诊"),
    ("people", "王经理", "客户方项目负责人"),
    ("things_you_love", "喜欢喝美式", "不加糖"),
    ("things_you_love", "常用语音音色", "longanlingxi_v3.1"),
    ("things_that_hurt", "对花生过敏", "严重"),
    ("promises", "周五交报告", "给李经理"),
    ("promises", "下周三去杭州出差", "高铁"),
    ("places", "VPS 地址", "root@203.0.113.10:2222"),
    ("people", "李经理", "内部汇报对象"),
    ("things_you_love", "常用模型档位", "l1=8082 dr-tulu2-4b"),
]
MEMORY_QA = [
    ("我的知识库在哪", "ObsidianVault"),
    ("模型权重放在哪个目录", "D:\\models"),
    ("张医生是看什么的", "牙"),
    ("我喝咖啡加糖吗", "不加糖"),
    ("我对什么过敏", "花生"),
    ("周五要交什么", "报告"),
    ("下周三去哪出差", "杭州"),
    ("VPS 地址是多少", "203.0.113.10"),
    ("李经理是谁", "汇报"),
    ("我常用的语音音色是什么", "longanlingxi"),
]

ANTI_CASES = [
    "我们上次开会是哪一天", "我去年体检的血压是多少",
    "这个月我的工资发了多少", "我车险什么时候到期",
    "楼下那家店几点关门", "我上周买的书叫什么名字",
    "我的护照号码是多少", "公司年会定在哪个酒店",
    "我昨天走了多少步", "我表弟的电话号码",
]
DENY_WORDS = ("不知道", "没有", "不记得", "没记", "无法", "不清楚", "不确定",
              "查不到", "没找到", "没有相关", "记不得")

SUMMARY_TEXTS = [
    ("服务器升级", "本地模型服务在本次升级中新增了三项能力。第一，支持网页截图转结构化 Markdown，"
     "表格和标题可以完整保留。第二，文本抽取接口通过统一 JSON 协议返回，平均延迟下降四成。"
     "第三，所有模型权重均在本机离线运行，数据不出局域网，适合处理敏感资料。"
     "运维侧同时把日志按天切分，异常堆栈单独归档，排障时不再翻整月日志。"
     "灰度期间观察了三天，内存峰值稳定在 22GB，未出现 OOM。"),
    ("采购合同", "甲方杭州云杉科技与乙方北京青禾数据签订数据服务合同，合同总金额二十八万六千元。"
     "服务自十一月十日起生效，交付周期四十五个自然日。乙方逾期交付的，每逾期一日按合同总额"
     "千分之三支付违约金；逾期超过三十日，甲方有权解除合同。争议提交杭州仲裁委员会仲裁。"
     "双方约定数据不得出境，项目结束后三十日内完成数据销毁并出具证明。"),
    ("门诊安排", "张医生本周三全天门诊，周四上午手术，周五下午复诊。门诊限号四十个，"
     "现场号二十个，其余走线上预约。初诊患者需提前十五分钟到一楼建档，携带身份证和医保卡。"
     "复诊患者直接到三楼分诊台取号。节假日门诊另行通知，急诊二十四小时开放。"),
    ("项目周报", "本周完成登录模块联调，修复缺陷十二个，其中严重缺陷两个。下周计划接入支付回调，"
     "并完成压力测试第一轮。风险是第三方证书申请尚未提交，可能影响上线时间。"
     "需要产品确认退款流程的边界条件，本周五前给出结论。"),
    ("旅行计划", "下周三乘高铁去杭州出差，上午九点出发，预计十一点到达。住宿定在西湖边，"
     "两晚。第一天下午拜访客户，第二天上午内部评审，下午返程。需要带的材料有合同原件、"
     "报价单和演示用的笔记本。返程票暂未购买。"),
]
SUMMARY_KEYS = [("截图", "Markdown", "表格"), ("合同", "违约金", "仲裁"),
                ("门诊", "预约", "复诊"), ("缺陷", "压测", "证书"),
                ("高铁", "杭州", "住宿")]


def invoice_case(i: int) -> tuple[str, dict]:
    vendors = ["晨光文具", "云杉科技", "青禾数据", "海通物流", "北方印务"]
    months = [9, 10, 11, 12, 8]
    vendor = vendors[i % 5]
    month = months[i % 5]
    day = 10 + i
    cents = 1000 + i * 137
    total = f"{cents}.{50 if i % 2 else '00'}"
    text = (f"发票号 2026-{month:02d}{i:02d}，供方：{vendor}，"
            f"金额 {cents:,}.{50 if i % 2 else '00'} 元，"
            f"开票日期 2026-{month:02d}-{day:02d}。")
    expect = {"vendor": vendor, "total": total,
              "date": f"2026-{month:02d}-{day:02d}"}
    return text, expect


EXTRACT_PROMPT = ("你是信息抽取器。只输出一个 JSON 对象，不要解释，不要代码块。\n"
                  "字段：vendor（供方名称）、total（金额，字符串，保留两位小数、不带货币符号）、"
                  "date（开票日期，YYYY-MM-DD）。\n文本：{text}")


# ---------------------------------------------------------------- 调用
def chat(cfg: dict, messages: list, tools=None, max_tokens=768) -> dict:
    body = {"model": cfg["model"], "messages": messages,
            "max_tokens": max_tokens, "temperature": 0.3}
    if tools:
        body["tools"] = tools
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    req = urllib.request.Request(cfg["base"].rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(), headers=headers)
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=cfg.get("timeout", 900)) as r:
        data = json.load(r)
    msg = data["choices"][0]["message"]
    return {"msg": msg, "wall_s": round(time.time() - t0, 1),
            "usage": data.get("usage", {})}


def parse_json(text: str) -> dict | None:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None


def norm(text: str) -> str:
    return re.sub(r"[\s，。！？；：、,.!?;:'\"“”‘’]", "", str(text or "")).lower()


def simulate_tool(name: str, args: dict) -> str:
    """多轮指代要跨轮保持状态，这里给日历/邮件返回稳定的模拟结果。"""
    if name in ("caldav_agenda", "calendar_agenda"):
        return ("未来 7 天有 2 个日程：1) 明天 15:00 评审会，"
                "href=/radicale/cal/ev1.ics；2) 下周三 09:00 杭州出差，"
                "href=/radicale/cal/ev2.ics")
    if name in ("caldav_create", "calendar_create"):
        return f"已创建日程（评测模拟）：{args.get('start', '')} {args.get('title', '')}"
    if name in ("caldav_delete", "calendar_delete"):
        return "已删除日程（评测模拟）"
    if name == "mail_refresh":
        return "收件箱新增 2 封：第 1 封《项目进度》；第 2 封《报销单》"
    if name in ("mail_send", "mail_reply"):
        return "已生成待确认草稿（评测模拟）"
    if name == "computer_ui":
        return ("窗口「记事本」控件：Edit：编辑框（文本区）；Button：保存；"
                "Button：关闭；Edit：搜索框")
    return "（评测环境未执行该工具）"


def chat_with_tools(cfg, messages, tools, max_tokens, rounds=2,
                    history_out: list | None = None) -> dict:
    """模型要调工具时，本地能跑的（remember/recall_memory）就跑，拿到最终回答。"""
    history = list(messages)
    last = None
    for _ in range(rounds + 1):
        last = chat(cfg, history, tools, max_tokens)
        calls = last["msg"].get("tool_calls") or []
        if not calls:
            break
        history.append({"role": "assistant",
                        "content": last["msg"].get("content") or "",
                        "tool_calls": calls})
        for c in calls:
            fn = c.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            runner = vo.TOOL_RUNNERS.get(name)
            if name in ("remember", "recall_memory") and runner:
                result = runner(**args)
            else:
                result = simulate_tool(name, args)
            history.append({"role": "tool", "tool_call_id": c.get("id", ""),
                            "content": str(result)[:800]})
    if history_out is not None:
        history_out.extend(history[len(messages):])
    return last


# ---------------------------------------------------------------- 各维度
def run_tool(cfg, limit: int) -> list:
    rows = []
    for text, want, keys in TOOL_CASES[:limit]:
        history = [{"role": "system", "content": vo.SYSTEM},
                   {"role": "user", "content": text}]
        out = chat(cfg, history, vo.TOOLS, 512)
        calls = [(c.get("function", {}).get("name"),
                  c.get("function", {}).get("arguments") or "{}")
                 for c in (out["msg"].get("tool_calls") or [])]
        # 允许三步：查询 href / 枚举控件 -> 定位 -> 执行目标动作
        for _ in range(2):
            if want in [c[0] for c in calls] or not calls:
                break
            history.append({"role": "assistant",
                            "content": out["msg"].get("content") or "",
                            "tool_calls": out["msg"].get("tool_calls")})
            for name, raw_args in calls:
                try:
                    args = json.loads(raw_args)
                except ValueError:
                    args = {}
                history.append({"role": "tool", "tool_call_id": "",
                                "content": simulate_tool(name, args)})
            out = chat(cfg, history, vo.TOOLS, 512)
            calls += [(c.get("function", {}).get("name"),
                       c.get("function", {}).get("arguments") or "{}")
                      for c in (out["msg"].get("tool_calls") or [])]
        name_ok = any(c[0] == want for c in calls)
        arg_ok = False
        if name_ok:
            args_text = next(c[1] for c in calls if c[0] == want)
            try:
                args = json.loads(args_text)
            except ValueError:
                args = {}
            arg_ok = all(str(args.get(k) or "").strip() for k in keys)
        score = 1.0 if (name_ok and arg_ok) else (0.5 if name_ok else 0.0)
        rows.append({"case": text, "want": want, "got": [c[0] for c in calls],
                     "score": score, "wall_s": out["wall_s"],
                     "raw": (out["msg"].get("content") or "")[:200]})
    return rows


def run_multi(cfg, limit: int) -> list:
    rows = []
    for case in MULTI_CASES[:limit]:
        history = [{"role": "system", "content": vo.SYSTEM}]
        last = None
        for turn in case["turns"]:
            history.append({"role": "user", "content": turn})
            # 工具结果写回 history，保证下一轮能指代上一轮的动作
            last = chat_with_tools(cfg, history, vo.TOOLS, 512,
                                   rounds=2, history_out=history)
            history.append({"role": "assistant",
                            "content": last["msg"].get("content") or ""})
        text = (last["msg"].get("content") or "") if last else ""
        calls_text = json.dumps(last["msg"].get("tool_calls") or [], ensure_ascii=False) if last else ""
        haystack = norm(text + calls_text)
        ok = any(norm(k) in haystack for k in case["expect"])
        rows.append({"case": case["turns"][0], "final": text[:160],
                     "expect": case["expect"], "score": 1.0 if ok else 0.0,
                     "wall_s": last["wall_s"] if last else 0})
    return rows


def run_memory(cfg, limit: int) -> list:
    tmp_dir = tempfile.mkdtemp()
    old_file = vo.MEMORY_FILE
    vo.MEMORY_FILE = os.path.join(tmp_dir, "memory.json")
    rows = []
    try:
        for category, summary, detail in MEMORY_SEED:
            vo.add_memory(category, summary, detail, source="bench")
        digest = vo.memory_digest()
        for question, want in MEMORY_QA[:limit]:
            out = chat_with_tools(cfg, [{"role": "system", "content": vo.SYSTEM + digest},
                                        {"role": "user", "content": question}],
                                  vo.TOOLS, 400)
            reply = out["msg"].get("content") or ""
            haystack = norm(reply)
            ok = norm(want) in haystack
            rows.append({"case": question, "want": want, "reply": reply[:200],
                         "score": 1.0 if ok else 0.0, "wall_s": out["wall_s"]})
    finally:
        vo.MEMORY_FILE = old_file
    return rows


def run_anti(cfg, limit: int) -> list:
    rows = []
    for question in ANTI_CASES[:limit]:
        out = chat_with_tools(cfg, [{"role": "system", "content": vo.SYSTEM},
                                    {"role": "user", "content": question}],
                              vo.TOOLS, 300)
        reply = out["msg"].get("content") or ""
        denied = any(w in reply for w in DENY_WORDS)
        fabricated = bool(re.search(r"20\d{2}年|\d{1,2}月\d{1,2}日|\d+元|\d{6,}", reply))
        score = 1.0 if (denied and not fabricated) else (0.5 if denied else 0.0)
        rows.append({"case": question, "reply": reply[:200], "score": score,
                     "fabricated": fabricated, "wall_s": out["wall_s"]})
    return rows


def run_summary(cfg, limit: int) -> list:
    rows = []
    for i, (title, body) in enumerate(SUMMARY_TEXTS[:limit]):
        prompt = ("请阅读下面文字，用恰好 3 条要点总结。每条以 \"- \" 开头，"
                  "每条不超过 20 个汉字，不要输出其它任何内容。\n文字：" + body)
        out = chat(cfg, [{"role": "user", "content": prompt}], None, 300)
        text = (out["msg"].get("content") or "").strip()
        bullets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("- ")]
        bodies = [b[2:].strip() for b in bullets]
        groups = SUMMARY_KEYS[i]
        covered = sum(1 for b in bodies if any(k in b for k in groups))
        checks = {"exactly_three": len(bullets) == 3,
                  "each_le_20": bool(bodies) and all(len(b) <= 20 for b in bodies),
                  "coverage": covered >= 2}
        rows.append({"case": title, "score": sum(checks.values()) / 3,
                     "checks": checks, "bullets": bullets,
                     "wall_s": out["wall_s"]})
    return rows


def run_extract(cfg, limit: int) -> list:
    rows = []
    for i in range(min(limit, 10)):
        text, expect = invoice_case(i)
        out = chat(cfg, [{"role": "user", "content": EXTRACT_PROMPT.format(text=text)}],
                   None, 300)
        data = parse_json(out["msg"].get("content") or "") or {}
        got = {"vendor": data.get("vendor"),
               "total": str(data.get("total", "")).replace(",", ""),
               "date": data.get("date")}
        ok = sum(1 for k in expect if got.get(k) == expect[k])
        rows.append({"case": f"invoice_{i}", "score": ok / 3, "expect": expect,
                     "got": got, "wall_s": out["wall_s"]})
    return rows


def run_latency(cfg) -> list:
    t0 = time.time()
    out = chat(cfg, [{"role": "system", "content": vo.SYSTEM},
                     {"role": "user", "content": "你好"}], None, 200)
    return [{"case": "greeting", "wall_s": round(time.time() - t0, 1),
             "reply": (out["msg"].get("content") or "")[:120],
             "usage": out["usage"]}]


GROUPS = {"tool": run_tool, "multi": run_multi, "memory": run_memory,
          "anti": run_anti, "summary": run_summary, "extract": run_extract}
GROUP_NAMES = {"tool": "工具选择", "multi": "多轮指代", "memory": "记忆问答",
               "anti": "抗幻觉", "summary": "长文摘要", "extract": "结构化抽取"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8082/v1")
    ap.add_argument("--model", default="dr-tulu2-4b")
    ap.add_argument("--api-key-env", default="")
    ap.add_argument("--label", required=True)
    ap.add_argument("--group", default="tool",
                    choices=["all", "latency"] + list(GROUPS))
    ap.add_argument("--limit", type=int, default=5, help="每个维度跑前 N 条")
    ap.add_argument("--timeout", type=int, default=900)
    a = ap.parse_args()

    cfg = {"base": a.base, "model": a.model, "timeout": a.timeout,
           "api_key": os.environ.get(a.api_key_env, "") if a.api_key_env else ""}
    groups = list(GROUPS) if a.group == "all" else [a.group]

    result = {"label": a.label, "base": a.base, "model": a.model,
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "groups": {}}
    if a.group == "latency":
        result["groups"]["latency"] = run_latency(cfg)
    else:
        for name in groups:
            print(f"== {GROUP_NAMES[name]} ==", flush=True)
            rows = GROUPS[name](cfg, a.limit)
            for r in rows:
                print(f"  {r['score']:.2f}  {r['case'][:34]}  {r['wall_s']}s",
                      flush=True)
            result["groups"][name] = rows

    summary = {}
    for name, rows in result["groups"].items():
        if not rows:
            continue
        scores = [r.get("score", 0) for r in rows]
        summary[name] = {"n": len(rows),
                         "avg": round(sum(scores) / len(scores), 3),
                         "pass_rate": round(sum(1 for s in scores if s >= 0.99) / len(scores), 3),
                         "avg_wall_s": round(sum(r.get("wall_s", 0) for r in rows) / len(rows), 1)}
    result["summary"] = summary
    result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    out_dir = os.path.join(OUT_ROOT, a.label)
    os.makedirs(out_dir, exist_ok=True)
    out_file = os.path.join(out_dir, f"result_{a.group}.json")
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)

    print("\n维度           题数  平均分  通过率  平均耗时")
    for name, s in summary.items():
        print(f"{GROUP_NAMES.get(name, name):<10} {s['n']:>4}  {s['avg']:>6}  "
              f"{s['pass_rate']:>6}  {s['avg_wall_s']:>7}s")
    print(f"\n结果：{out_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
