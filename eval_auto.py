# -*- coding: utf-8 -*-
"""自动评测：直接调用 rag.agent_stream 跑 eval_set.json 的题目，统计准确率与工具选择正确率。

用法：
  python eval_auto.py                    # 跑全部题目
  python eval_auto.py --only f01,r02     # 只跑指定 id
  python eval_auto.py --type tool        # 只跑某一类型（fact/multihop/refusal/tool/route/followup/chat）
  python eval_auto.py --json eval_report.json   # 另存 JSON 报告
需要本机 Ollama 已启动，且已完成过索引（python rag.py index 目录）。
"""
import argparse
import json
import os
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import rag  # noqa: E402


def ask(question, history=None):
    tools, answer, hint, elapsed, sources = [], "", "", 0.0, 0
    for ev in rag.agent_stream(question, history=history):
        t = ev.get("type")
        if t == "tool":
            tools.append(ev.get("name"))
        elif t == "final":
            answer = ev.get("answer") or ""
            hint = ev.get("hint") or ""
            elapsed = ev.get("elapsed") or 0.0
        elif t == "sources":
            sources = len(ev.get("sources") or [])
        elif t == "error":
            answer = "【错误】" + str(ev.get("message"))
    return {"answer": answer, "hint": hint, "tools": tools, "elapsed": elapsed, "sources": sources}


def judge(case, res):
    typ = case["type"]
    ans = res["answer"]
    if typ == "chat":
        # 闲聊/通用对话：有回答、不检索、不带引用、不出现“没找到”类拒答
        ok = (bool(ans.strip()) and res["sources"] == 0 and not res["tools"]
              and not any(w in ans for w in ("没有找到", "未找到", "找不到", "资料库中没有")))
    elif typ == "refusal":
        ok = ("没有找到" in ans) or ("未找到" in ans) or ("找不到" in ans) or bool(res["hint"])
    else:
        exp = case.get("expect") or []
        if not exp:
            ok = bool(ans.strip())
        elif case.get("all"):
            ok = all(e in ans for e in exp)
        else:
            ok = any(e in ans for e in exp)
    tool_ok = None
    if case.get("tool"):
        want = case["tool"] if isinstance(case["tool"], list) else [case["tool"]]
        tool_ok = any(w in res["tools"] for w in want)
    return ok, tool_ok


def run_case(case):
    if case["type"] == "followup":
        history, res = [], None
        for q in case["turns"]:
            res = ask(q, history=history)
            history = history + [{"role": "user", "content": q}, {"role": "assistant", "content": res["answer"]}]
        return res
    return ask(case["q"])


def main():
    ap = argparse.ArgumentParser(description="本机资料检索 Agent 自动评测")
    ap.add_argument("--set", default=os.path.join(HERE, "eval_set.json"))
    ap.add_argument("--only", default="", help="逗号分隔的题目 id")
    ap.add_argument("--type", default="", help="只跑某一类型")
    ap.add_argument("--json", default="", help="把报告写到指定 JSON 文件")
    args = ap.parse_args()

    with open(args.set, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    if only:
        cases = [c for c in cases if c["id"] in only]
    if args.type:
        cases = [c for c in cases if c["type"] == args.type]
    if not cases:
        sys.exit("没有匹配的评测题")

    stats = {}
    tool_total = tool_hit = 0
    records = []
    t_all = time.time()
    for i, case in enumerate(cases, 1):
        res = run_case(case)
        ok, tool_ok = judge(case, res)
        st = stats.setdefault(case["type"], {"total": 0, "pass": 0})
        st["total"] += 1
        st["pass"] += 1 if ok else 0
        if tool_ok is not None:
            tool_total += 1
            tool_hit += 1 if tool_ok else 0
        q = case.get("q") or " → ".join(case.get("turns") or [])
        flag = "PASS" if ok else "FAIL"
        extra = ""
        if tool_ok is not None:
            extra += " tool=%s" % ("ok" if tool_ok else "MISS")
        ans = res["answer"].replace("\n", " / ")
        print("[%d/%d] %s %-6s %-8s %5.1fs%s | %s" % (i, len(cases), case["id"], flag, case["type"],
                                                      res["elapsed"], extra, q[:40]))
        print("       答：%s" % ans[:110])
        if not ok:
            print("       期望：%s" % ("拒答" if case["type"] == "refusal" else case.get("expect")))
        if res["tools"]:
            print("       工具：%s" % ", ".join(res["tools"]))
        records.append({"id": case["id"], "type": case["type"], "q": q, "pass": ok, "tool_ok": tool_ok,
                        "answer": res["answer"], "tools": res["tools"], "elapsed": res["elapsed"],
                        "expect": case.get("expect")})

    total = sum(s["total"] for s in stats.values())
    passed = sum(s["pass"] for s in stats.values())
    print("\n===== 汇总（用时 %.1fs）=====" % (time.time() - t_all))
    for typ in sorted(stats):
        s = stats[typ]
        print("  %-9s %d/%d  %.0f%%" % (typ, s["pass"], s["total"], 100.0 * s["pass"] / s["total"]))
    print("  合计      %d/%d  %.1f%%" % (passed, total, 100.0 * passed / total))
    if tool_total:
        print("  工具选择  %d/%d  %.0f%%" % (tool_hit, tool_total, 100.0 * tool_hit / tool_total))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"total": total, "passed": passed, "by_type": stats,
                       "tool_total": tool_total, "tool_hit": tool_hit, "cases": records},
                      f, ensure_ascii=False, indent=2)
        print("  报告已写入 %s" % args.json)


if __name__ == "__main__":
    main()
