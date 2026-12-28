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
import secrets
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import rag
from ragcore import sessions as _sessions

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
TOKEN = ""          # 本地 API 访问令牌：启动服务时生成（或取环境变量 RAG_WEB_TOKEN），注入页面并写入 logs/webui.token
TOKEN_FILE = os.path.join(rag.LOG_DIR, "webui.token")


def _init_token():
    """生成（或读取环境变量指定的）本地 API 令牌并写入 logs/webui.token，供页面与本地脚本使用。"""
    global TOKEN
    TOKEN = os.environ.get("RAG_WEB_TOKEN") or secrets.token_urlsafe(18)
    try:
        os.makedirs(rag.LOG_DIR, exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(TOKEN)
    except Exception:
        pass
    return TOKEN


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
            "ollama": rag.ollama_status(),
            "pending": rag.pending_changes(info),
            "index_job": job_snapshot(),
            "mcp": {"servers": [s.name for s in mcp.servers],
                    "tools": [t["function"]["name"] for t in mcp.tool_specs()],
                    "errors": mcp.errors}}


def do_index(directory):
    """同步索引（命令行/自检用）。界面用的是后台任务 start_index_job。"""
    buf = io.StringIO()
    ok = True
    try:
        res = rag.index_dir(directory, log=lambda m: buf.write(str(m) + "\n"))
        if res.get("error"):
            buf.write("\n" + res["error"] + "\n")
            ok = False
        elif res.get("cancelled"):
            ok = False
    except SystemExit as e:
        buf.write("\n" + str(e))
        ok = False
    except Exception as e:
        buf.write("\n%s: %s" % (type(e).__name__, e))
        ok = False
    return {"ok": ok, "log": buf.getvalue().strip()}


# ---------- 后台索引任务（带进度与取消） ----------

_INDEX_LOCK = threading.Lock()
_INDEX_CANCEL = threading.Event()
_INDEX_JOB = {"running": False, "stage": "idle", "done": 0, "total": 0, "message": "", "log": "",
              "started": 0, "finished": 0, "error": "", "cancelled": False, "result": None}
_JOB_KEYS = ("running", "stage", "done", "total", "message", "log", "started", "finished", "error", "cancelled", "result")


def job_snapshot():
    with _INDEX_LOCK:
        return {k: _INDEX_JOB[k] for k in _JOB_KEYS}


def start_index_job(directory):
    with _INDEX_LOCK:
        if _INDEX_JOB["running"]:
            return {"ok": False, "error": "已有索引任务正在运行", "job": job_snapshot()}
        _INDEX_CANCEL.clear()
        _INDEX_JOB.update(running=True, stage="start", done=0, total=0, message="准备中…", log="",
                          started=time.time(), finished=0, error="", cancelled=False, result=None)
    threading.Thread(target=_run_index_job, args=(directory,), daemon=True, name="index-job").start()
    return {"ok": True, "started": True, "job": job_snapshot()}


def _run_index_job(directory):
    global DEFAULT_DIR
    logs = []

    def log(msg):
        logs.append(str(msg))
        with _INDEX_LOCK:
            _INDEX_JOB["log"] = "\n".join(logs[-300:])

    def progress(stage, done, total, message):
        with _INDEX_LOCK:
            _INDEX_JOB.update(stage=stage, done=done, total=total, message=message)

    t0 = time.time()
    try:
        res = rag.index_dir(directory, progress=progress, cancel=_INDEX_CANCEL, log=log)
    except Exception as e:
        res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        log(res["error"])
    with _INDEX_LOCK:
        if res.get("ok") and directory:
            DEFAULT_DIR = directory
        if res.get("cancelled"):
            stage, msg = "cancelled", "已取消（知识库未改动）"
        elif res.get("ok"):
            stage, msg = "done", "完成：%d 个文件 / %d 个片段" % (res.get("files", 0), res.get("chunks", 0))
        else:
            stage, msg = "error", "失败：" + (res.get("error") or "未知错误")
        _INDEX_JOB.update(running=False, finished=time.time(), stage=stage, message=msg,
                          error=res.get("error") or "", cancelled=bool(res.get("cancelled")),
                          result=res, log="\n".join(logs[-300:]))
    rag.audit("index", dir=str(directory)[:200], ok=bool(res.get("ok")), cancelled=bool(res.get("cancelled")),
              added=res.get("added", 0), removed=res.get("removed", 0), elapsed=round(time.time() - t0, 1),
              error=res.get("error", ""))


def cancel_index_job():
    with _INDEX_LOCK:
        if not _INDEX_JOB["running"]:
            return {"ok": False, "error": "当前没有索引任务"}
        _INDEX_CANCEL.set()
    return {"ok": True}


def config_public():
    return {"config": dict(rag.CONFIG), "defaults": dict(rag.DEFAULT_CONFIG),
            "config_path": rag.CONFIG_PATH, "db_path": rag.DB_PATH}


def update_config(patch):
    global DEFAULT_DIR
    ok, res = rag.update_config(patch)
    if not ok:
        return {"ok": False, "error": res}
    if res.get("default_dir"):
        DEFAULT_DIR = str(res["default_dir"])
    return {"ok": True, "config": dict(rag.CONFIG)}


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


def open_index_dir():
    """用系统文件管理器打开当前索引目录，方便往里放资料。"""
    info = rag.db_info()
    dirs = info.get("dirs") or ([info["dir"]] if info.get("dir") else [])
    if not dirs:
        return {"ok": False, "error": "还没有索引目录，请先点“更换目录”选择资料文件夹"}
    target = dirs[0]
    if not os.path.isdir(target):
        return {"ok": False, "error": "目录不存在：%s" % target}
    try:
        if os.name == "nt":
            os.startfile(target)  # noqa: S606
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", target])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", target])
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "path": target}


def export_text(text, fmt="txt"):
    """把对话记录保存到程序目录 exports/ 下，返回保存路径。fmt=txt|md。"""
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "error": "没有可导出的内容"}
    if len(text) > 500000:
        return {"ok": False, "error": "内容过长"}
    fmt = "md" if str(fmt or "").lower() in ("md", "markdown") else "txt"
    d = os.path.join(rag.HERE, "exports")
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "对话记录_%s.%s" % (time.strftime("%Y%m%d_%H%M%S"), fmt))
        with open(p, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "path": p}


# ---------- 会话持久化 / 单文件维护（供 HTTP 接口调用） ----------

def session_list():
    return {"ok": True, "sessions": _sessions.list_sessions(rag.DB_PATH)}


def session_get(sid):
    try:
        sid = int(sid)
    except Exception:
        return {"ok": False, "error": "会话编号无效"}
    s = _sessions.get_session(rag.DB_PATH, sid)
    if not s:
        return {"ok": False, "error": "会话不存在"}
    return {"ok": True, "session": s}


def session_action(body):
    action = str(body.get("action") or "create")
    if action == "create":
        s = _sessions.create_session(rag.DB_PATH, body.get("title") or "")
        return {"ok": True, "session": s}
    try:
        sid = int(body.get("id"))
    except Exception:
        return {"ok": False, "error": "会话编号无效"}
    if action == "rename":
        res = _sessions.rename_session(rag.DB_PATH, sid, body.get("title"))
        rag.audit("session_rename", id=sid, title=res.get("title", ""))
        return res
    if action == "delete":
        res = _sessions.delete_session(rag.DB_PATH, sid)
        rag.audit("session_delete", id=sid)
        return res
    return {"ok": False, "error": "未知操作：%s" % action}


def docs_list():
    return {"ok": True, "docs": rag.list_docs()}


def doc_action(body, reindex=False):
    path = body.get("path")
    res = rag.reindex_file(path) if reindex else rag.remove_doc(path)
    if res.get("ok"):
        res["docs"] = len(rag.db_info()["docs"])
    return res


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

    def _authed(self):
        """校验本地 API 令牌（请求头 X-RAG-Token 或查询参数 token）。"""
        if not TOKEN:
            return True
        tok = self.headers.get("X-RAG-Token") or ""
        if not tok:
            tok = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
        return bool(tok) and secrets.compare_digest(str(tok), str(TOKEN))

    def _origin_ok(self):
        """跨站防护：浏览器发来的 POST 若带 Origin，必须是本页面自身（或 null）。"""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host") or ""
        return origin in ("http://" + host, "https://" + host, "null")

    def _deny(self, code, msg):
        self._json(code, {"ok": False, "error": msg})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        _access("GET " + self.path[:160])
        if path == "/":
            try:
                with open(HTML_PATH, "rb") as f:
                    html = f.read().decode("utf-8")
                # 把本次启动生成的本地令牌注入页面，前端所有 /api 请求自动带上 X-RAG-Token
                html = html.replace('"__RAG_TOKEN__"', json.dumps(TOKEN))
                body = html.encode("utf-8")
            except OSError:
                self._json(500, {"error": "缺少 webui.html"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/") and not self._authed():
            self._deny(401, "缺少或无效的本地访问令牌（请通过界面访问，或从 logs/webui.token 读取 token 后放在 X-RAG-Token 请求头）")
            return
        if path == "/api/status":
            try:
                res = status()
                _access("status ok docs=%s chunks=%s dir=%s" % (res["docs"], res["chunks"], res["dir"]))
                self._json(200, res)
            except Exception as e:
                _access("status fail %s" % e)
                self._json(500, {"error": str(e)})
        elif path == "/api/config":
            try:
                self._json(200, config_public())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/index/status":
            try:
                self._json(200, job_snapshot())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/sessions":
            try:
                self._json(200, session_list())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/session":
            try:
                sid = (parse_qs(parsed.query).get("id") or [""])[0]
                res = session_get(sid)
                self._json(200 if res.get("ok") else 404, res)
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/docs":
            try:
                self._json(200, docs_list())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        global DEFAULT_DIR
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            if not self._origin_ok():
                self._deny(403, "拒绝跨站请求（Origin 与本地服务不一致）")
                return
            if not self._authed():
                self._deny(401, "缺少或无效的本地访问令牌")
                return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except Exception:
            body = {}
        if path == "/api/index":
            directory = (body.get("dir") or DEFAULT_DIR).strip()
            self._json(200, start_index_job(directory))
        elif path == "/api/index/cancel":
            self._json(200, cancel_index_job())
        elif path == "/api/config":
            patch = body.get("patch") if isinstance(body.get("patch"), dict) else body
            self._json(200, update_config(patch))
        elif path == "/api/open":
            self._json(200, open_document(body.get("path")))
        elif path == "/api/open_dir":
            self._json(200, open_index_dir())
        elif path == "/api/export":
            self._json(200, export_text(body.get("text"), body.get("format") or "txt"))
        elif path == "/api/sessions":
            try:
                self._json(200, session_action(body))
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/doc/remove":
            try:
                self._json(200, doc_action(body, reindex=False))
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/doc/reindex":
            try:
                self._json(200, doc_action(body, reindex=True))
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/ask":
            self._ask(body)
        else:
            self._json(404, {"error": "not found"})

    def _ask(self, body):
        question = (body.get("question") or "").strip()
        mode = body.get("mode") or "ask"
        history = body.get("history") if isinstance(body.get("history"), list) else []
        save = (mode != "search") and (body.get("save") is not False)
        sid = body.get("session_id")
        _access("ask mode=%s q=%s history=%d session=%s" % (mode, question[:40], len(history), sid))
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
                rag.audit("ask", question=question[:200], mode="search", elapsed=round(time.time() - t0, 1),
                          tools=[], sources=len(top))
                sse({"type": "done"})
                return
            if save:
                try:
                    sid = int(sid) if sid else 0
                except Exception:
                    sid = 0
                if not sid or not _sessions.session_exists(rag.DB_PATH, sid):
                    sess = _sessions.create_session(rag.DB_PATH)
                    sid = sess["id"]
                _sessions.add_message(rag.DB_PATH, sid, "user", question)
                sse({"type": "session", "id": sid})
            last_sources = []
            saved = False
            for ev in rag.agent_stream(question, history=history):
                t = ev.get("type")
                if t == "sources":
                    last_sources = ev.get("sources") or []
                if t == "final" and save and sid:
                    try:
                        _sessions.add_message(rag.DB_PATH, sid, "assistant", ev.get("answer") or "", last_sources)
                        saved = True
                    except Exception:
                        pass
                sse(ev)
            if save and sid and not saved:
                # 流异常结束（未产出 final）时也补一条占位，保持会话消息成对
                try:
                    _sessions.add_message(rag.DB_PATH, sid, "assistant", "（本次回答未完成）", [])
                except Exception:
                    pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                sse({"type": "error", "message": "%s: %s" % (type(e).__name__, e)})
            except Exception:
                pass


def start_server(port=0, default_dir=None):
    """在后台线程启动本地 HTTP 服务（只监听 127.0.0.1）。返回 (server, 实际端口)。
    启动时生成一次性本地 API 令牌（写入 logs/webui.token 并注入页面），所有 /api/* 需带 X-RAG-Token。"""
    global DEFAULT_DIR
    if default_dir:
        DEFAULT_DIR = default_dir
    if not TOKEN:
        _init_token()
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
