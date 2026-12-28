# -*- coding: utf-8 -*-
"""通过 Web 服务的 /api/ask 接口跑一组回归问题，打印答案与首条来源（用于改完代码后的快速验证）。"""
import json
import os
import sys
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE = os.environ.get("RAG_WEB_URL") or "http://127.0.0.1:7860"
URL = BASE.rstrip("/") + "/api/ask"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "logs", "webui.token")


def _token():
    """读取本地 API 令牌：优先环境变量 RAG_WEB_TOKEN，其次 webui 启动时写入的 logs/webui.token。"""
    tok = os.environ.get("RAG_WEB_TOKEN")
    if tok:
        return tok
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


TOKEN = _token()

QUESTIONS = [
    "每个城市出差住宿每晚上限是多少？",
    "新员工试用期是几个月？",
    "新员工入职当天要带哪些材料？账号和设备怎么安排？",
    "数据库每天几点做全量备份？备份保留多少天？",
    "公司年会在几月份举办？",
    "帮我查一下员工 E1002 的部门和年假余额",
    "现在几点了？",
]


def ask(q):
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["X-RAG-Token"] = TOKEN
    req = urllib.request.Request(URL, data=json.dumps({"question": q, "mode": "ask", "save": False}).encode("utf-8"),
                                 headers=headers)
    final, top = None, None
    with opener.open(req, timeout=600) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            if ev.get("type") == "sources":
                top = ev["sources"][0] if ev.get("sources") else None
            elif ev.get("type") == "final":
                final = ev
    return final, top


for q in QUESTIONS:
    final, top = ask(q)
    print("Q:", q)
    if final:
        print("  A:", final["answer"].replace("\n", " / "))
        print("  （用时 %.1fs，修正引用 %d 处；首条来源：%s 相似度 %s）" % (
            final["elapsed"], final["fixes"], top["file"] if top else "-", top["score"] if top else "-"))
    print()
