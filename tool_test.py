# -*- coding: utf-8 -*-
"""测试 qwen3.5:4b 在 Ollama 下是否真的会发起 tool_calls（函数调用）。"""
import json
import sys
import time
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

OLLAMA = "http://localhost:11434"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, payload, timeout=600):
    req = urllib.request.Request(OLLAMA + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


TOOLS = [{
    "type": "function",
    "function": {
        "name": "search_docs",
        "description": "在本地资料库中检索与问题相关的片段，返回带文件名和内容的片段列表。凡涉及公司制度、流程、规定的问题都必须先调用本工具，不要凭记忆回答。",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "检索关键词或问题"}},
            "required": ["query"],
        },
    },
}]


def run(question):
    t0 = time.time()
    r = post("/api/chat", {
        "model": "qwen3.5:4b",
        "messages": [{"role": "user", "content": question}],
        "tools": TOOLS,
        "stream": False,
        "think": False,
        "keep_alive": "30m",
        "options": {"num_ctx": 4096, "num_predict": 384, "temperature": 0.2},
    })
    msg = r.get("message", {})
    tc = msg.get("tool_calls")
    print("Q:", question)
    print("  耗时 %.1fs" % (time.time() - t0))
    print("  tool_calls:", json.dumps(tc, ensure_ascii=False) if tc else None)
    print("  content:", (msg.get("content") or "")[:100].replace("\n", " "))
    print()
    return tc


if __name__ == "__main__":
    run("一线城市出差住宿每晚上限是多少？")
    run("数据库每天几点做全量备份？")
    run("你好，你是谁？")
