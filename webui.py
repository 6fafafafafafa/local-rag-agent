#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""本机资料检索 Agent 的轻量 Web 界面（零第三方依赖，只用标准库 + Ollama）

用法：
  python webui.py                       # http://127.0.0.1:7860 ，默认索引 D:\dataindex
  python webui.py --port 7860 --dir "D:\dataindex" --open
"""
import argparse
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
            "library": rag.library_info(),
            "cache": rag.answer_cache_stats(),
            "cloud": rag.cloud_configured(),
            "auto_index": auto_index_state(),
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


def _mask_config(cfg):
    """脱敏：API Key 不回传明文，只用 cloud_api_key_set 标明是否已配置。"""
    c = dict(cfg)
    key = str(c.get("cloud_api_key") or "")
    c["cloud_api_key"] = ""
    c["cloud_api_key_set"] = bool(key)
    return c


def config_public():
    return {"config": _mask_config(rag.CONFIG), "defaults": _mask_config(rag.DEFAULT_CONFIG),
            "config_path": rag.CONFIG_PATH, "db_path": rag.DB_PATH}


def update_config(patch):
    global DEFAULT_DIR
    if isinstance(patch, dict) and patch.get("cloud_api_key") == "***":
        patch = {k: v for k, v in patch.items() if k != "cloud_api_key"}
    ok, res = rag.update_config(patch)
    if not ok:
        return {"ok": False, "error": res}
    if res.get("default_dir"):
        DEFAULT_DIR = str(res["default_dir"])
    return {"ok": True, "config": _mask_config(rag.CONFIG)}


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


# ---------- 多知识库 / 备份恢复 / 回答缓存 ----------

def _job_running():
    with _INDEX_LOCK:
        return bool(_INDEX_JOB["running"])


def libraries_list():
    res = rag.list_libraries()
    return {"ok": True, "current": res["current"], "libraries": res["libraries"]}


def library_action(body):
    global DEFAULT_DIR
    action = str(body.get("action") or "list")
    ident = body.get("id") or body.get("name") or ""
    if action == "list":
        return libraries_list()
    if action in ("switch", "select"):
        if _job_running():
            return {"ok": False, "error": "索引任务运行中，请稍后再切换知识库"}
        res = rag.switch_library(ident)
        if res.get("ok"):
            try:
                d = rag.db_info().get("dir")
                if d:
                    DEFAULT_DIR = d
            except Exception:
                pass
        res.update(libraries_list())
        return res
    if action == "create":
        res = rag.create_library(body.get("name"), switch=bool(body.get("switch")))
        if res.get("ok") and body.get("switch"):
            try:
                d = rag.db_info().get("dir")
                if d:
                    DEFAULT_DIR = d
            except Exception:
                pass
        res.update(libraries_list())
        return res
    if action == "rename":
        res = rag.rename_library(ident, body.get("new_name"))
        res.update(libraries_list())
        return res
    if action == "delete":
        if _job_running():
            return {"ok": False, "error": "索引任务运行中，请稍后再删除知识库"}
        res = rag.delete_library(ident)
        res.update(libraries_list())
        return res
    return {"ok": False, "error": "未知操作：%s" % action}


def backup_create():
    res = rag.create_backup()
    res["backups"] = rag.list_backups()
    return res


def backups_list():
    return {"ok": True, "backups": rag.list_backups()}


def backup_restore(body):
    global DEFAULT_DIR
    if _job_running():
        return {"ok": False, "error": "索引任务运行中，请先等待完成或取消后再恢复"}
    restore_config = body.get("restore_config", True) is not False
    res = rag.restore_backup(body.get("name") or body.get("path"), restore_config=restore_config)
    if res.get("ok"):
        try:
            d = rag.CONFIG.get("default_dir")
            if d:
                DEFAULT_DIR = str(d)
        except Exception:
            pass
    res["backups"] = rag.list_backups()
    return res


def cache_clear():
    n = rag.clear_answer_cache()
    return {"ok": True, "removed": n, "cache": rag.answer_cache_stats()}


# ---------- 自动增量索引（后台守护线程） ----------

_AUTO_LOCK = threading.Lock()
_AUTO_THREAD = None
_AUTO_STATE = {"enabled": False, "interval": 0, "last_check": 0, "last_run": 0, "last_pending": 0,
               "runs": 0, "fail_streak": 0, "next_check": 0, "last_result": ""}
_AUTO_KEYS = ("enabled", "interval", "last_check", "last_run", "last_pending", "runs", "fail_streak",
              "next_check", "last_result")


def auto_index_state():
    with _AUTO_LOCK:
        return {k: _AUTO_STATE[k] for k in _AUTO_KEYS}


def auto_index_tick(now=None):
    """检查一次是否有磁盘变化并按需启动增量索引。返回本次动作说明（"skip"/"index"/"busy"/"clean"）。"""
    now = time.time() if now is None else now
    enabled = bool(getattr(rag, "AUTO_INDEX", False))
    try:
        interval = int(getattr(rag, "AUTO_INDEX_INTERVAL", 300))
    except Exception:
        interval = 300
    interval = max(30, interval)
    with _AUTO_LOCK:
        _AUTO_STATE["enabled"] = enabled
        _AUTO_STATE["interval"] = interval
        if not enabled:
            _AUTO_STATE["next_check"] = 0
            return "skip"
        if now < _AUTO_STATE["next_check"]:
            return "skip"
        _AUTO_STATE["last_check"] = now
        # 失败后退避：interval × 2^streak（最多 8 倍），避免坏文件反复触发
        wait = interval * min(2 ** int(_AUTO_STATE.get("fail_streak", 0)), 8)
        _AUTO_STATE["next_check"] = now + wait
    if _job_running():
        return "busy"
    try:
        info = rag.db_info()
    except Exception:
        return "skip"
    if not info["docs"] and not info.get("indexed_at"):
        # 从未建立过索引的库不自动触发全量索引（避免刚装好就偷偷扫盘）
        return "clean"
    try:
        pend = rag.pending_changes(info)
    except Exception:
        return "skip"
    total = int(pend.get("total") or 0)
    with _AUTO_LOCK:
        _AUTO_STATE["last_pending"] = total
    if total <= 0:
        return "clean"
    try:
        dirs = info.get("dirs") or []
        target = dirs[0] if dirs else DEFAULT_DIR
    except Exception:
        target = DEFAULT_DIR
    if not target:
        return "skip"
    res = start_index_job(target)
    if not res.get("ok"):
        return "busy"
    with _AUTO_LOCK:
        _AUTO_STATE["last_run"] = now
        _AUTO_STATE["runs"] += 1
        _AUTO_STATE["last_result"] = "pending=%d dir=%s" % (total, target)
    rag.audit("auto_index", dir=str(target)[:200], pending=total)
    return "index"


def _auto_index_loop(stop_event):
    seen_finished = 0
    while not stop_event.wait(3.0):
        try:
            auto_index_tick()
            job = job_snapshot()
            fin = job.get("finished") or 0
            if fin and fin != seen_finished:
                seen_finished = fin
                with _AUTO_LOCK:
                    if job.get("stage") == "error":
                        _AUTO_STATE["fail_streak"] = min(int(_AUTO_STATE.get("fail_streak", 0)) + 1, 4)
                        wait = max(30, int(_AUTO_STATE.get("interval") or 300)) * (2 ** _AUTO_STATE["fail_streak"])
                        _AUTO_STATE["next_check"] = time.time() + wait
                    elif job.get("stage") == "done":
                        _AUTO_STATE["fail_streak"] = 0
        except Exception:
            pass


def start_auto_index_thread(stop_event=None):
    """启动自动增量索引守护线程（幂等）。返回线程对象。设置环境变量 RAG_NO_AUTO_INDEX=1 可禁用。"""
    global _AUTO_THREAD
    if os.environ.get("RAG_NO_AUTO_INDEX") == "1":
        return None
    with _AUTO_LOCK:
        if _AUTO_THREAD is not None and _AUTO_THREAD.is_alive():
            return _AUTO_THREAD
        ev = stop_event or threading.Event()
        _AUTO_THREAD = threading.Thread(target=_auto_index_loop, args=(ev,), daemon=True, name="auto-index")
        _AUTO_THREAD.start()
        return _AUTO_THREAD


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
        elif path == "/api/libraries":
            try:
                self._json(200, libraries_list())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/backups":
            try:
                self._json(200, backups_list())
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
        elif path in ("/api/library", "/api/library/switch", "/api/library/create",
                      "/api/library/rename", "/api/library/delete"):
            try:
                if path != "/api/library":
                    body = dict(body)
                    body["action"] = path.rsplit("/", 1)[-1]
                self._json(200, library_action(body))
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/cache/clear":
            try:
                self._json(200, cache_clear())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/backup":
            try:
                self._json(200, backup_create())
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
        elif path == "/api/backup/restore":
            try:
                self._json(200, backup_restore(body))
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
    start_auto_index_thread()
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
