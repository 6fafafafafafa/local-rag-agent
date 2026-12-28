# -*- coding: utf-8 -*-
"""SQLite 存储层：连接与 schema 迁移、目录/元信息、片段加载、单文件增删。

schema 版本用 PRAGMA user_version 记录：
  0/1 -> 旧库（docs 无 size 列，无 sessions/messages 表）
  2   -> docs.size（增量索引快速跳过）、sessions / messages（会话持久化）
"""
import array
import json
import os
import re
import sqlite3
import threading
import time

SCHEMA_VERSION = 2
_MIGRATE_LOCK = threading.Lock()

_DOCS_DDL = """CREATE TABLE IF NOT EXISTS docs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    mtime REAL, sha TEXT, chunk_count INTEGER DEFAULT 0, size INTEGER DEFAULT 0)"""


def _migrate(con, ver):
    """把数据库升级到 SCHEMA_VERSION（幂等，可重复执行）。"""
    con.execute(_DOCS_DDL)
    con.execute("""CREATE TABLE IF NOT EXISTS chunks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        doc_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        heading TEXT, text TEXT NOT NULL, vec BLOB NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)")
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("""CREATE TABLE IF NOT EXISTS sessions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT DEFAULT '',
        created_at REAL, updated_at REAL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        sources TEXT DEFAULT '',
        created_at REAL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id)")
    cols = [r[1] for r in con.execute("PRAGMA table_info(docs)")]
    if "size" not in cols:
        con.execute("ALTER TABLE docs ADD COLUMN size INTEGER DEFAULT 0")
    con.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
    con.commit()


def connect(db_path):
    """打开（并在需要时迁移）知识库数据库。已是最新 schema 时不做 DDL。"""
    con = sqlite3.connect(db_path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver < SCHEMA_VERSION:
        with _MIGRATE_LOCK:
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            if ver < SCHEMA_VERSION:
                _migrate(con, ver)
    return con


def parse_dirs(directory):
    """把目录参数解析成绝对路径列表：支持列表，或用 ; / ； / 换行 分隔的多个路径。"""
    if isinstance(directory, (list, tuple)):
        parts = [str(d) for d in directory]
    else:
        parts = re.split(r"[;；\n]+", str(directory or ""))
    out = []
    for p in parts:
        p = p.strip().strip('"').strip("'").strip()
        if p:
            out.append(os.path.abspath(p))
    return out


def set_meta(con, directory):
    dirs = parse_dirs(directory)
    con.execute("INSERT INTO meta(key, value) VALUES('index_dir', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("; ".join(dirs),))
    con.execute("INSERT INTO meta(key, value) VALUES('index_dirs', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(dirs, ensure_ascii=False),))
    con.execute("INSERT INTO meta(key, value) VALUES('indexed_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (time.strftime("%Y-%m-%d %H:%M:%S"),))


def db_info(db_path):
    """返回知识库概况：索引目录（单个或多个）、索引时间、全部文件路径、片段数。"""
    con = connect(db_path)
    try:
        docs = [r[0] for r in con.execute("SELECT path FROM docs ORDER BY path")]
        chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
    finally:
        con.close()
    directory = meta.get("index_dir", "")
    dirs = []
    if meta.get("index_dirs"):
        try:
            dirs = [d for d in json.loads(meta["index_dirs"]) if d]
        except Exception:
            dirs = []
    if not dirs and directory:
        dirs = parse_dirs(directory)
    if not dirs and docs:
        try:
            dirs = [os.path.dirname(os.path.commonpath(docs))]
        except ValueError:
            dirs = []
    if dirs:
        directory = "; ".join(dirs)
    return {"dir": directory, "dirs": dirs, "indexed_at": meta.get("indexed_at", ""), "docs": docs, "chunks": chunks}


def load_chunks(con):
    rows = con.execute("""SELECT c.id, c.seq, c.heading, c.text, c.vec, d.path
                          FROM chunks c JOIN docs d ON d.id = c.doc_id""").fetchall()
    chunks = []
    for cid, seq, heading, text, blob, path in rows:
        a = array.array("f")
        a.frombytes(blob)
        chunks.append({"id": cid, "seq": seq, "heading": heading or "", "text": text, "vec": a, "path": path})
    return chunks


def chunks_sig(db_path, con):
    """索引内容签名：片段数 / 最大 id / 文档数 / 索引时间任一变化都会失效缓存。"""
    cnt, max_id = con.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM chunks").fetchone()
    docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    row = con.execute("SELECT value FROM meta WHERE key='indexed_at'").fetchone()
    return (os.path.abspath(db_path), cnt, max_id, docs, row[0] if row else "")


def find_doc(con, path):
    """按绝对路径、规范化路径或唯一文件名查找已索引文档，返回 (id, path) 或 None。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return None
    cand = os.path.abspath(raw)
    rows = con.execute("SELECT id, path FROM docs").fetchall()
    for did, p in rows:
        if os.path.normcase(p) == os.path.normcase(cand):
            return (did, p)
    base = os.path.basename(raw).lower()
    if base:
        hits = [(did, p) for did, p in rows if os.path.basename(p).lower() == base]
        if len(hits) == 1:
            return hits[0]
    return None


def remove_doc(con, doc_id):
    con.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    con.execute("DELETE FROM docs WHERE id=?", (doc_id,))
