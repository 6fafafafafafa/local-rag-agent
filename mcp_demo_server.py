# -*- coding: utf-8 -*-
"""演示用 MCP 服务（stdio 传输，纯标准库），用来验证 tool calling + MCP 链路。

工具（均为只读演示数据）：
  get_current_time()            返回当前日期时间
  lookup_employee(employee_id)  按工号查询员工姓名、部门、直属上级、年假余额
"""
import json
import sys
from datetime import datetime

EMPLOYEES = {
    "E1001": {"name": "张伟", "dept": "运维部", "manager": "李强", "annual_leave_left": 7},
    "E1002": {"name": "王芳", "dept": "财务部", "manager": "赵敏", "annual_leave_left": 3},
    "E1003": {"name": "刘洋", "dept": "产品部", "manager": "陈静", "annual_leave_left": 12},
}

TOOLS = [
    {
        "name": "get_current_time",
        "description": "返回当前日期和时间（本地时间）。用户问到今天几号、现在几点时使用。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "lookup_employee",
        "description": "按工号查询员工信息，返回姓名、部门、直属上级和年假余额。",
        "inputSchema": {
            "type": "object",
            "properties": {"employee_id": {"type": "string", "description": "工号，例如 E1001"}},
            "required": ["employee_id"],
        },
    },
]


def reply(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call_tool(name, args):
    args = args or {}
    if name == "get_current_time":
        return [{"type": "text", "text": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}]
    if name == "lookup_employee":
        eid = str(args.get("employee_id", "")).strip().upper()
        e = EMPLOYEES.get(eid)
        if not e:
            return [{"type": "text", "text": "没有找到工号 %s 对应的员工。" % (eid or "（空）")}]
        return [{"type": "text", "text": "%s（工号 %s）：部门 %s，直属上级 %s，年假余额 %d 天。" % (
            e["name"], eid, e["dept"], e["manager"], e["annual_leave_left"])}]
    raise KeyError(name)


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            reply(rid, {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "demo-mcp", "version": "1.0"},
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            reply(rid, {})
        elif method == "tools/list":
            reply(rid, {"tools": TOOLS})
        elif method == "tools/call":
            try:
                content = call_tool(params.get("name"), params.get("arguments"))
                reply(rid, {"content": content, "isError": False})
            except Exception as e:
                reply(rid, {"content": [{"type": "text", "text": "工具执行失败: %s" % e}], "isError": True})
        elif rid is not None:
            reply(rid, error={"code": -32601, "message": "method not found: %s" % method})


if __name__ == "__main__":
    main()
