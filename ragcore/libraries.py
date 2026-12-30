# -*- coding: utf-8 -*-
"""多知识库：注册表 libraries.json。

默认库固定使用程序目录的 rag.db（或环境变量 RAG_DB 指定的文件），其余库放在
libraries/<id>.db；每个库都是独立的 SQLite（文件、片段、会话、回答缓存互不影响）。
"""
import hashlib
import json
import os
import re
import shutil
import time

from . import store

REG_NAME = "libraries.json"
DEFAULT_ID = "default"
DEFAULT_NAME = "默认知识库"


def _reg_path(base_dir):
    return os.path.join(base_dir, REG_NAME)


def load_registry(base_dir, default_db):
    """读取注册表；不存在或损坏时返回只含默认库的注册表。"""
    default_db = os.path.abspath(default_db)
    reg = {"active": DEFAULT_ID, "items": []}
    p = _reg_path(base_dir)
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                reg["active"] = str(raw.get("active") or DEFAULT_ID)
                items = raw.get("items")
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("id") and it.get("name"):
                            reg["items"].append(it)
        except Exception:
            pass
    if not any(it.get("id") == DEFAULT_ID for it in reg["items"]):
        reg["items"].insert(0, {"id": DEFAULT_ID, "name": DEFAULT_NAME, "file": "",
                                "created_at": 0})
    for it in reg["items"]:
        if it["id"] == DEFAULT_ID:
            it["name"] = it.get("name") or DEFAULT_NAME
            it["file"] = ""
    return reg


def save_registry(base_dir, reg):
    try:
        os.makedirs(base_dir, exist_ok=True)
        with open(_reg_path(base_dir), "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def library_path(base_dir, item, default_db):
    """注册表条目对应的数据库文件路径。"""
    if not item or item.get("id") == DEFAULT_ID:
        return os.path.abspath(default_db)
    rel = str(item.get("file") or "")
    if not rel:
        rel = os.path.join("libraries", "%s.db" % item["id"])
    if os.path.isabs(rel):
        return rel
    return os.path.join(base_dir, rel)


def find_item(reg, ident, default_db):
    """按 id 或名称（忽略大小写/首尾空格）查找条目。"""
    key = str(ident or "").strip()
    if not key:
        return None
    low = key.lower()
    for it in reg.get("items", []):
        if it.get("id") == key or str(it.get("name", "")).strip().lower() == low:
            return it
    return None


def list_libraries(base_dir, default_db, active_id=None):
    """列出全部知识库及统计信息（文件数 / 片段数 / 大小）。"""
    reg = load_registry(base_dir, default_db)
    out = []
    for it in reg["items"]:
        path = library_path(base_dir, it, default_db)
        exists = os.path.isfile(path)
        docs = chunks = 0
        indexed_at = ""
        size = 0
        if exists:
            try:
                size = os.path.getsize(path)
                info = store.db_info(path)
                docs, chunks, indexed_at = len(info["docs"]), info["chunks"], info.get("indexed_at", "")
            except Exception:
                pass
        out.append({"id": it["id"], "name": it.get("name") or it["id"], "path": path,
                    "exists": exists, "docs": docs, "chunks": chunks, "size": size,
                    "indexed_at": indexed_at, "current": bool(active_id and it["id"] == active_id)})
    return out


def _slug(name):
    s = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(name or "").strip()).strip("_").lower()
    if s and len(s) <= 24 and s != DEFAULT_ID:
        return s
    return "lib_" + hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:8]


def create_library(base_dir, name, default_db):
    """新建一个空知识库。返回 {ok, library} 或 {ok:False, error}。"""
    name = str(name or "").strip()
    if not name:
        return {"ok": False, "error": "知识库名称不能为空"}
    if len(name) > 40:
        return {"ok": False, "error": "知识库名称过长（最多 40 字）"}
    reg = load_registry(base_dir, default_db)
    if find_item(reg, name, default_db):
        return {"ok": False, "error": "已存在同名知识库：%s" % name}
    base = _slug(name)
    lid = base
    n = 1
    ids = {it.get("id") for it in reg["items"]}
    while lid in ids:
        n += 1
        lid = "%s_%d" % (base, n)
    lib_dir = os.path.join(base_dir, "libraries")
    try:
        os.makedirs(lib_dir, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": "无法创建目录：%s" % e}
    rel = os.path.join("libraries", "%s.db" % lid)
    path = os.path.join(base_dir, rel)
    try:
        con = store.connect(path)
        try:
            store.set_meta_kv(con, "library_id", lid)
            store.set_meta_kv(con, "library_name", name)
            con.commit()
        finally:
            con.close()
    except Exception as e:
        return {"ok": False, "error": "创建知识库失败：%s" % e}
    item = {"id": lid, "name": name, "file": rel, "created_at": time.time()}
    reg["items"].append(item)
    save_registry(base_dir, reg)
    return {"ok": True, "library": {"id": lid, "name": name, "path": path}}


def switch_library(base_dir, ident, default_db):
    """切换活动知识库（只改注册表里的 active，由调用方更新运行时 DB_PATH）。"""
    reg = load_registry(base_dir, default_db)
    it = find_item(reg, ident, default_db)
    if not it:
        return {"ok": False, "error": "知识库不存在：%s" % ident}
    path = library_path(base_dir, it, default_db)
    if it["id"] != DEFAULT_ID and not os.path.isfile(path):
        return {"ok": False, "error": "知识库文件不存在：%s" % path}
    reg["active"] = it["id"]
    save_registry(base_dir, reg)
    return {"ok": True, "library": {"id": it["id"], "name": it.get("name") or it["id"], "path": path}}


def rename_library(base_dir, ident, new_name, default_db):
    new_name = str(new_name or "").strip()
    if not new_name:
        return {"ok": False, "error": "名称不能为空"}
    if len(new_name) > 40:
        return {"ok": False, "error": "名称过长（最多 40 字）"}
    reg = load_registry(base_dir, default_db)
    it = find_item(reg, ident, default_db)
    if not it:
        return {"ok": False, "error": "知识库不存在：%s" % ident}
    other = find_item(reg, new_name, default_db)
    if other and other.get("id") != it["id"]:
        return {"ok": False, "error": "已存在同名知识库：%s" % new_name}
    it["name"] = new_name
    save_registry(base_dir, reg)
    if it["id"] != DEFAULT_ID:
        path = library_path(base_dir, it, default_db)
        try:
            con = store.connect(path)
            try:
                store.set_meta_kv(con, "library_name", new_name)
                con.commit()
            finally:
                con.close()
        except Exception:
            pass
    return {"ok": True, "library": {"id": it["id"], "name": new_name}}


def delete_library(base_dir, ident, default_db, active_id=None):
    """删除一个非默认、非当前活动的知识库（连同文件）。"""
    reg = load_registry(base_dir, default_db)
    it = find_item(reg, ident, default_db)
    if not it:
        return {"ok": False, "error": "知识库不存在：%s" % ident}
    if it["id"] == DEFAULT_ID:
        return {"ok": False, "error": "默认知识库不能删除"}
    if active_id and it["id"] == active_id:
        return {"ok": False, "error": "当前正在使用的知识库不能删除，请先切换到其他知识库"}
    path = library_path(base_dir, it, default_db)
    for p in (path, path + "-wal", path + "-shm"):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    reg["items"] = [x for x in reg["items"] if x.get("id") != it["id"]]
    save_registry(base_dir, reg)
    return {"ok": True, "deleted": it["id"], "name": it.get("name") or it["id"]}
