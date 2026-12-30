# -*- coding: utf-8 -*-
"""本机资料检索 —— 桌面版入口（原生窗口 + 进程内 127.0.0.1 随机端口 HTTP 服务）

双击「本机资料检索.exe」打开窗口；数据（rag.db、mcp_servers.json、mcp_runner.exe）都在 exe 同目录。
窗口用系统自带的 WebView2 渲染，界面与浏览器版完全一致（走本地 HTTP/SSE），不占用固定端口、不需要浏览器。
自检：本机资料检索.exe --selftest   结果写入同目录 selftest.log
"""
import json
import os
import sys
import threading
import time

import rag
import webui

UI_LOG = os.path.join(rag.HERE, "ui.log")


def _ulog(msg):
    try:
        with open(UI_LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def run_gui():
    try:
        if os.path.exists(UI_LOG):
            os.remove(UI_LOG)
    except Exception:
        pass

    import webview

    webui.ACCESS_LOG = _ulog
    info = rag.db_info()
    default_dir = info.get("dir") or rag.CONFIG.get("default_dir") or r"D:\dataindex"
    srv, port = webui.start_server(0, default_dir)
    url = "http://127.0.0.1:%d/" % port
    _ulog("launch port=%d dir=%s frozen=%s" % (port, default_dir, bool(getattr(sys, "frozen", False))))

    webview.create_window("本机资料检索", url=url, width=1000, height=780, min_size=(760, 560))
    try:
        webview.start()
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        # 显式停止 MCP 子进程（即使没停止，stdin 管道关闭后它们也会自行退出，这里更稳妥）
        try:
            m = getattr(rag, "_MCP", None)
            if m:
                m.stop_all()
        except Exception:
            pass
        # pywebview 的 JS 桥注入线程在部分环境下会卡住（非守护线程），这里直接结束进程
        os._exit(0)


def selftest():
    lines = []

    def log(*a):
        lines.append(" ".join(str(x) for x in a))

    try:
        try:
            import webview  # noqa
            from webview.platforms import winforms  # noqa
            log("webview_import: OK")
        except Exception as e:
            log("webview_import: FAIL", e)
        info = rag.db_info()
        log("db_dir:", info["dir"], "docs:", len(info["docs"]), "chunks:", info["chunks"])
        log("config:", rag.CONFIG_PATH, os.path.exists(rag.CONFIG_PATH), "top_k:", rag.TOP_K, "chat:", rag.CHAT_MODEL)
        for mod in ("pypdf", "openpyxl", "xlrd"):
            try:
                __import__(mod)
                log("parser %s: OK" % mod)
            except Exception as e:
                log("parser %s: MISSING %s" % (mod, e))
        log("html:", webui.HTML_PATH, os.path.exists(webui.HTML_PATH))
        os.environ.setdefault("RAG_NO_AUTO_INDEX", "1")   # 自检期间不自动触发索引
        srv, port = webui.start_server(0, info.get("dir") or rag.CONFIG.get("default_dir") or r"D:\dataindex")
        import urllib.error
        import urllib.request
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        auth = {"X-RAG-Token": webui.TOKEN}
        req = urllib.request.Request("http://127.0.0.1:%d/api/status" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            st = json.loads(r.read().decode("utf-8"))
        log("http_status:", st.get("docs"), st.get("chunks"), st.get("dir"))
        log("ollama:", st.get("ollama", {}).get("ok"), "missing:", st.get("ollama", {}).get("missing"))
        log("pending_changes:", st.get("pending", {}).get("total"))
        log("library:", (st.get("library") or {}).get("name"), "cache:", (st.get("cache") or {}).get("count"),
            "cloud:", st.get("cloud"))
        req = urllib.request.Request("http://127.0.0.1:%d/api/config" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            cg = json.loads(r.read().decode("utf-8"))
        log("config_api:", "config" in cg, "keys:", len(cg.get("config", {})),
            "key_masked:", cg.get("config", {}).get("cloud_api_key") == "",
            "key_set_flag:", "cloud_api_key_set" in cg.get("config", {}))
        req = urllib.request.Request("http://127.0.0.1:%d/api/libraries" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            ll = json.loads(r.read().decode("utf-8"))
        log("libraries_api:", ll.get("ok"), "count:", len(ll.get("libraries", [])))
        req = urllib.request.Request("http://127.0.0.1:%d/api/backups" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            bb = json.loads(r.read().decode("utf-8"))
        log("backups_api:", bb.get("ok"), "count:", len(bb.get("backups", [])))
        req = urllib.request.Request("http://127.0.0.1:%d/api/index/status" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            jb = json.loads(r.read().decode("utf-8"))
        log("index_job_api:", jb.get("stage"), "running:", jb.get("running"))
        req = urllib.request.Request("http://127.0.0.1:%d/api/sessions" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            ss = json.loads(r.read().decode("utf-8"))
        log("session_api:", ss.get("ok"), "count:", len(ss.get("sessions", [])))
        req = urllib.request.Request("http://127.0.0.1:%d/api/docs" % port, headers=auth)
        with op.open(req, timeout=15) as r:
            dd = json.loads(r.read().decode("utf-8"))
        log("docs_api:", dd.get("ok"), "count:", len(dd.get("docs", [])))
        try:
            op.open("http://127.0.0.1:%d/api/status" % port, timeout=15)
            log("auth_guard: FAIL (no token accepted)")
        except urllib.error.HTTPError as e:
            log("auth_guard:", "OK" if e.code == 401 else ("unexpected %s" % e.code))
        srv.shutdown()
        m = rag.get_mcp()
        log("mcp_servers:", [s.name for s in m.servers], "errors:", m.errors)
        log("tools:", [t["function"]["name"] for t in m.tool_specs()])
        log("local_tools:", [t["function"]["name"] for t in rag.LOCAL_TOOLS], "now:", rag._now_text())
        log("weather:", m.call("mcp__weather__get_weather", {"city": "清远"}).replace("\n", " ")[:80])
        log("employee:", m.call("mcp__demo__lookup_employee", {"employee_id": "E1001"}))
        hits = rag.retrieve("住宿标准")
        log("retrieve_top:", os.path.basename(hits[0]["path"]), round(hits[0]["vec_score"], 3))
        log("SELFTEST_OK")
    except Exception as e:
        import traceback
        log("SELFTEST_FAIL:", e)
        log(traceback.format_exc()[:900])
    out = "\n".join(lines)
    try:
        with open(os.path.join(rag.HERE, "selftest.log"), "w", encoding="utf-8") as f:
            f.write(out + "\n")
    except Exception:
        pass
    try:
        print(out)
    except Exception:
        pass


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    run_gui()


if __name__ == "__main__":
    main()
