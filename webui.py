#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""本机资料检索 Agent 的轻量 Web 界面（零第三方依赖，只用标准库 + Ollama）

用法：
  python webui.py                       # http://127.0.0.1:7860 ，默认索引 D:\dataindex
  python webui.py --port 7860 --dir "D:\dataindex" --open
"""
import argparse
import contextlib
import io
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import rag

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))


def _find_html():
    """webui.html 的位置：打包成 exe 后在 _MEIPASS（内嵌资源）里，其次是程序同目录/源码目录。"""
    env = os.environ.get("RAG_UI_HTML")
    if env and os.path.exists(env):
        return env
    bases = [getattr(sys, "_MEIPASS", None), rag.HERE, HERE]
    for base in bases:
        if base:
            p = os.path.join(base, "webui.html")
            if os.path.exists(p):
                return p
    return os.path.join(rag.HERE, "webui.html")


HTML_PATH = _find_html()
DEFAULT_DIR = rag.CONFIG.get("default_dir") or r"D:\dataindex"
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ACCESS_LOG = None   # 可选：收到请求时的回调（桌面版用来写 ui.log 便于排查）


def _access(msg):
    cb = ACCESS_LOG
    if cb:
        try:
            cb(msg)
        except Exception:
            pass


def status():
    info = rag.db_info()
    mcp = rag.get_mcp()
    return {"docs": len(info["docs"]), "chunks": info["chunks"], "files": [rag.rel(p) for p in info["docs"]],
            "dir": info["dir"], "dirs": info.get("dirs") or [], "indexed_at": info["indexed_at"], "db": rag.DB_PATH,
            "model": rag.CHAT_MODEL, "embed": rag.EMBED_MODEL,
            "mcp": {"servers": [s.name for s in mcp.servers],
                    "tools": [t["function"]["name"] for t in mcp.tool_specs()],
                    "errors": mcp.errors}}


def do_index(directory):
    buf = io.StringIO()
    ok = True
    try:
        with contextlib.redirect_stdout(buf):
            rag.cmd_index(directory)
    except SystemExit as e:
        buf.write("\n" + str(e))
        ok = False
    except Exception as e:
        buf.write("\n%s: %s" % (type(e).__name__, e))
        ok = False
    return {"ok": ok, "log": buf.getvalue().strip()}


def open_document(path):
    """用系统默认程序打开索引库里的文件（只允许打开当前索引过的文件）。"""
    path = os.path.abspath(str(path or "").strip().strip('"'))
    info = rag.db_info()
    allowed = {os.path.abspath(p) for p in info["docs"]}
    if path not in allowed:
        return {"ok": False, "error": "只能打开当前索引库里的文件"}
    if not os.path.exists(path):
        return {"ok": False, "error": "文件不存在（可能已被移动或删除），请重建索引"}
    try:
        if os.name == "nt":
            os.startfile(path)  # noqa: S606
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", path])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "path": path}


def export_text(text):
    """把对话记录保存到程序目录 exports/ 下，返回保存路径。"""
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "error": "没有可导出的内容"}
    if len(text) > 500000:
        return {"ok": False, "error": "内容过长"}
    d = os.path.join(rag.HERE, "exports")
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "对话记录_%s.txt" % time.strftime("%Y%m%d_%H%M%S"))
        with open(p, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "path": p}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        _access("GET " + self.path[:160])
        if path == "/":
            try:
                with open(HTML_PATH, "rb") as f:
                    body = f.read()
            except OSError:
                self._json(500, {"error": "缺少 webui.html"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/status":
            try:
                res = status()
                _access("status ok docs=%s chunks=%s dir=%s" % (res["docs"], res["chunks"], res["dir"]))
                self._json(200, res)
            except Exception as e:
                _access("status fail %s" % e)
                self._json(500, {"error": str(e)})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        global DEFAULT_DIR
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except Exception:
            body = {}
        if path == "/api/index":
            directory = (body.get("dir") or DEFAULT_DIR).strip()
            res = do_index(directory)
            if res.get("ok"):
                DEFAULT_DIR = directory
            self._json(200, res)
        elif path == "/api/open":
            self._json(200, open_document(body.get("path")))
        elif path == "/api/export":
            self._json(200, export_text(body.get("text")))
        elif path == "/api/ask":
            self._ask(body)
        else:
            self._json(404, {"error": "not found"})

    def _ask(self, body):
        question = (body.get("question") or "").strip()
        mode = body.get("mode") or "ask"
        history = body.get("history") if isinstance(body.get("history"), list) else []
        _access("ask mode=%s q=%s history=%d" % (mode, question[:40], len(history)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def sse(obj):
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        try:
            if not question:
                sse({"type": "error", "message": "问题不能为空"})
                return
            if mode == "search":
                sse({"type": "status", "message": "只检索模式：正在检索资料库…"})
                t0 = time.time()
                top = rag.retrieve(question)
                sse({"type": "sources", "sources": rag._source_dicts(top), "elapsed": round(time.time() - t0, 1)})
                sse({"type": "done"})
                return
            for ev in rag.agent_stream(question, history=history):
                sse(ev)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                sse({"type": "error", "message": "%s: %s" % (type(e).__name__, e)})
            except Exception:
                pass


def start_server(port=0, default_dir=None):
    """在后台线程启动本地 HTTP 服务（只监听 127.0.0.1）。返回 (server, 实际端口)。"""
    global DEFAULT_DIR
    if default_dir:
        DEFAULT_DIR = default_dir
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, name="webui-server", daemon=True)
    t.start()
    return srv, srv.server_address[1]


def main():
    global DEFAULT_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = ap.parse_args()
    DEFAULT_DIR = args.dir
    srv, port = start_server(args.port, args.dir)
    print("Web UI: http://127.0.0.1:%d  （索引目录 %s，Ctrl+C 退出）" % (port, DEFAULT_DIR), flush=True)
    if args.open:
        import webbrowser
        threading.Timer(0.8, lambda: webbrowser.open("http://127.0.0.1:%d" % port)).start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        try:
            m = getattr(rag, "_MCP", None)
            if m:
                m.stop_all()
        except Exception:
            pass


if __name__ == "__main__":
    main()
