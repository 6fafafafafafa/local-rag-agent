# -*- coding: utf-8 -*-
"""极简 MCP 客户端（stdio 传输，纯标准库）。

读取同目录的 mcp_servers.json，启动配置里的 MCP 服务子进程，完成 initialize 握手，
把它们的工具转成 Ollama 的 tool 定义，并负责 tools/call 转发。
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time

FROZEN = getattr(sys, "frozen", False)
HERE = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
BUILTIN_SERVERS = ("demo", "weather")   # 打包在 mcp_runner.exe 里的内置 MCP 服务


class MCPServer:
    def __init__(self, name, command, args=None, env=None, cwd=None, timeout=30):
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env or {}
        self.cwd = cwd
        self.timeout = timeout
        self.proc = None
        self.tools = []
        self._q = queue.Queue()
        self._id = 0
        self._lock = threading.Lock()

    def alive(self):
        return bool(self.proc and self.proc.poll() is None)

    def restart(self):
        """重启服务进程（进程异常退出或调用超时后恢复用）。"""
        try:
            self.stop()
        except Exception:
            pass
        self._q = queue.Queue()
        return self.start()

    def start(self):
        env = os.environ.copy()
        env.update(self.env)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # Windows 下以 CREATE_NO_WINDOW 启动子进程：mcp_runner.exe 是控制台程序，
        # 不隐藏的话 GUI 主程序每启动一个 MCP 服务就会弹出一个黑色终端窗口。
        kwargs = {}
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = si
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [self.command] + list(self.args),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=self.cwd, env=env, **kwargs,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "local-rag-agent", "version": "1.0"},
        })
        self.notify("notifications/initialized", {})
        res = self.request("tools/list", {})
        self.tools = res.get("tools", [])
        return self

    def _reader(self):
        for raw in self.proc.stdout:
            raw = raw.strip()
            if not raw:
                continue
            try:
                self._q.put(json.loads(raw.decode("utf-8", "replace")))
            except Exception:
                continue

    def _send(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
        with self._lock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=None):
        timeout = timeout or self.timeout
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = self._q.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError("MCP 错误: %s" % (msg["error"],))
                return msg.get("result", {})
        raise TimeoutError("MCP 请求超时: %s" % method)

    def call_tool(self, tool_name, arguments):
        """调用 MCP 工具：单次超时 30 秒；超时或进程退出时自动重启服务并重试一次。"""
        last = None
        for attempt in range(2):
            try:
                if not self.alive():
                    self.restart()
                return self.request("tools/call", {"name": tool_name, "arguments": arguments or {}}, timeout=self.timeout)
            except (TimeoutError, BrokenPipeError, OSError) as e:
                last = e
                if attempt == 0:
                    try:
                        self.restart()
                    except Exception as e2:
                        last = e2
                        break
        raise last if last else RuntimeError("MCP 调用失败")

    def stop(self):
        p = self.proc
        if not p:
            return
        try:
            if p.poll() is not None:
                return
            try:
                p.stdin.close()   # 关闭管道后服务端读到 EOF 会自行退出
            except Exception:
                pass
            try:
                p.wait(timeout=2)
                return
            except Exception:
                pass
            p.terminate()
            try:
                p.wait(timeout=1)
            except Exception:
                p.kill()
        except Exception:
            pass


def _flatten_result(res):
    parts = []
    for item in res.get("content", []) or []:
        if isinstance(item, dict):
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif item.get("type") == "resource":
                r = item.get("resource") or {}
                parts.append(r.get("text") or r.get("uri") or "")
            else:
                parts.append(json.dumps(item, ensure_ascii=False)[:500])
        else:
            parts.append(str(item))
    return "\n".join(p for p in parts if p).strip() or "（工具没有返回文本内容）"


class MCPManager:
    def __init__(self, config_path, timeout=30):
        self.servers = []
        self.errors = []
        self.timeout = timeout
        if not config_path or not os.path.exists(config_path):
            return
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            self.errors.append("读取 mcp_servers.json 失败: %s" % e)
            return
        for item in cfg.get("servers", []):
            if not item.get("enabled", True):
                continue
            name = item.get("name") or "server"
            try:
                cmd_cfg = str(item.get("command") or "").strip()
                if FROZEN:
                    # 打包后：command 是 python 等占位符时用内置 mcp_runner.exe（只内置 demo/weather）；
                    # 配了外部可执行文件（如 node、python.exe 绝对路径）时直接启动，新增 MCP 工具无需重打包。
                    if cmd_cfg and cmd_cfg.lower() not in ("python", "python3", "py"):
                        command = cmd_cfg
                        args = []
                        for a in item.get("args", []):
                            if isinstance(a, str) and a.endswith(".py") and not os.path.isabs(a):
                                cand = os.path.join(HERE, a)
                                if os.path.exists(cand):
                                    a = cand
                            args.append(a)
                        cwd = item.get("cwd")
                        if cwd and not os.path.isabs(cwd):
                            cwd = os.path.join(HERE, cwd)
                        cwd = cwd or HERE
                    else:
                        if name not in BUILTIN_SERVERS:
                            raise RuntimeError(
                                "内置 mcp_runner 只支持 %s；新增 MCP 服务请在 mcp_servers.json 里把 command 设为外部可执行文件（如 node 或 python.exe 的绝对路径）"
                                % "/".join(BUILTIN_SERVERS))
                        # 打包后没有可用的 python 命令：统一用同目录的 mcp_runner.exe 拉起对应服务
                        runner = os.path.join(HERE, "mcp_runner.exe")
                        command = runner if os.path.exists(runner) else sys.executable
                        args = ["--mcp", name]
                        cwd = HERE
                else:
                    args = []
                    for a in item.get("args", []):
                        if isinstance(a, str) and a.endswith(".py") and not os.path.isabs(a):
                            cand = os.path.join(HERE, a)
                            if os.path.exists(cand):
                                a = cand
                        args.append(a)
                    command = item["command"]
                    cwd = item.get("cwd")
                    if cwd and not os.path.isabs(cwd):
                        cwd = os.path.join(HERE, cwd)
                    cwd = cwd or HERE
                srv = MCPServer(name, command, args, item.get("env"), cwd, timeout=self.timeout)
                srv.start()
                self.servers.append(srv)
            except Exception as e:
                self.errors.append("启动 MCP 服务 %s 失败: %s" % (name, e))

    def tool_specs(self):
        specs = []
        for srv in self.servers:
            for t in srv.tools:
                specs.append({
                    "type": "function",
                    "function": {
                        "name": "mcp__%s__%s" % (srv.name, t["name"]),
                        "description": (t.get("description") or t.get("name") or "")[:400],
                        "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                    },
                })
        return specs

    def call(self, full_name, arguments):
        parts = full_name.split("__")
        if len(parts) < 3 or parts[0] != "mcp":
            raise KeyError("不是 MCP 工具: %s" % full_name)
        srv_name, tool = parts[1], "__".join(parts[2:])
        for srv in self.servers:
            if srv.name == srv_name:
                try:
                    return _flatten_result(srv.call_tool(tool, arguments))
                except (TimeoutError, BrokenPipeError, OSError):
                    if not srv.alive():
                        srv.restart()
                    return _flatten_result(srv.call_tool(tool, arguments))
        raise KeyError("MCP 服务未运行: %s" % srv_name)

    def stop_all(self):
        for srv in self.servers:
            srv.stop()
