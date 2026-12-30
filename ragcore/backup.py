# -*- coding: utf-8 -*-
"""知识库备份与恢复：把 rag.db（SQLite 在线备份，含 WAL 中未落盘的数据）、config.json、
审计日志、MCP 配置与 manifest 打包成 zip；恢复时校验后整体替换。"""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile

BACKUP_DIR_NAME = "backups"
_ALLOWED = {"rag.db", "config.json", "mcp_servers.json", "audit.log", "manifest.json"}


def backup_dir(base_dir):
    return os.path.join(base_dir, BACKUP_DIR_NAME)


def _db_snapshot(src_db, dst_db):
    """用 SQLite 在线备份 API 生成一致快照（自动包含 WAL 中的内容）。"""
    con = sqlite3.connect(src_db, timeout=30)
    try:
        out = sqlite3.connect(dst_db)
        try:
            con.backup(out)
        finally:
            out.close()
    finally:
        con.close()


def create_backup(base_dir, db_path, config_path, log_dir, mcp_path=None):
    """创建备份 zip，返回 {ok, path, size, manifest}。"""
    if not os.path.isfile(db_path):
        return {"ok": False, "error": "知识库文件不存在：%s" % db_path}
    d = backup_dir(base_dir)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": "无法创建备份目录：%s" % e}
    ts = time.strftime("%Y%m%d_%H%M%S")
    name = "backup_%s.zip" % ts
    dest = os.path.join(d, name)
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(d, "backup_%s_%d.zip" % (ts, n))
    tmp = tempfile.mkdtemp(prefix="ragbak_")
    snap = os.path.join(tmp, "rag.db")
    try:
        _db_snapshot(db_path, snap)
        con = sqlite3.connect(snap)
        try:
            docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
            chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            ver = con.execute("PRAGMA user_version").fetchone()[0]
        finally:
            con.close()
        manifest = {"app": "local-rag-agent", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "schema": ver, "docs": docs, "chunks": chunks,
                    "db_file": os.path.basename(db_path)}
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap, "rag.db")
            if config_path and os.path.isfile(config_path):
                z.write(config_path, "config.json")
            audit = os.path.join(log_dir or "", "audit.log")
            if log_dir and os.path.isfile(audit):
                z.write(audit, "audit.log")
            if mcp_path and os.path.isfile(mcp_path):
                z.write(mcp_path, "mcp_servers.json")
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        size = os.path.getsize(dest)
    except OSError:
        size = 0
    return {"ok": True, "path": dest, "name": os.path.basename(dest), "size": size, "manifest": manifest}


def list_backups(base_dir):
    """列出备份文件（新→旧）。"""
    d = backup_dir(base_dir)
    out = []
    if not os.path.isdir(d):
        return out
    for n in os.listdir(d):
        if not n.lower().endswith(".zip"):
            continue
        p = os.path.join(d, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        manifest = {}
        try:
            with zipfile.ZipFile(p) as z:
                if "manifest.json" in z.namelist():
                    manifest = json.loads(z.read("manifest.json").decode("utf-8"))
        except Exception:
            pass
        out.append({"name": n, "path": p, "size": st.st_size, "mtime": st.st_mtime,
                    "docs": manifest.get("docs", 0), "chunks": manifest.get("chunks", 0),
                    "created_at": manifest.get("created_at", "")})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def restore_backup(base_dir, db_path, config_path, zip_path, restore_config=True):
    """从备份 zip 恢复知识库（可选同时恢复 config.json）。返回 {ok, ...}。"""
    raw = str(zip_path or "").strip().strip('"')
    if not raw:
        return {"ok": False, "error": "缺少备份文件名"}
    cand = raw if os.path.isabs(raw) else os.path.join(backup_dir(base_dir), raw)
    if not os.path.isfile(cand):
        cand2 = os.path.join(base_dir, raw)
        if os.path.isfile(cand2):
            cand = cand2
        else:
            return {"ok": False, "error": "找不到备份文件：%s" % raw}
    tmp = tempfile.mkdtemp(prefix="ragres_")
    try:
        with zipfile.ZipFile(cand) as z:
            names = set(z.namelist())
            bad = [n for n in names if n not in _ALLOWED and not n.startswith("backup/")]
            if bad:
                return {"ok": False, "error": "备份包中包含未知文件：%s" % "、".join(bad[:3])}
            if "rag.db" not in names:
                return {"ok": False, "error": "备份包中没有 rag.db"}
            db_tmp = os.path.join(tmp, "rag.db")
            with open(db_tmp, "wb") as f:
                f.write(z.read("rag.db"))
            con = sqlite3.connect(db_tmp)
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                ver = con.execute("PRAGMA user_version").fetchone()[0]
                docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
                chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            except sqlite3.Error as e:
                return {"ok": False, "error": "备份里的数据库损坏：%s" % e}
            finally:
                con.close()
            if str(ok).lower() != "ok":
                return {"ok": False, "error": "备份里的数据库完整性校验失败：%s" % ok}
            if ver < 2:
                return {"ok": False, "error": "备份的数据库版本过旧（schema v%s）" % ver}
            # 先备份当前库与配置，再替换
            ts = time.strftime("%Y%m%d_%H%M%S")
            if os.path.isfile(db_path):
                try:
                    shutil.copy2(db_path, db_path + ".bak_" + ts)
                except Exception:
                    pass
            for suf in ("-wal", "-shm"):
                try:
                    os.remove(db_path + suf)
                except OSError:
                    pass
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
            shutil.copy2(db_tmp, db_path)
            restored_config = False
            if restore_config and "config.json" in names:
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        cur_cfg = f.read()
                    with open(config_path + ".bak_" + ts, "w", encoding="utf-8") as f:
                        f.write(cur_cfg)
                except Exception:
                    pass
                try:
                    with open(config_path, "wb") as f:
                        f.write(z.read("config.json"))
                    restored_config = True
                except Exception:
                    restored_config = False
        return {"ok": True, "path": db_path, "docs": docs, "chunks": chunks,
                "schema": ver, "restored_config": restored_config, "from": cand}
    except zipfile.BadZipFile:
        return {"ok": False, "error": "不是有效的备份 zip 文件"}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
