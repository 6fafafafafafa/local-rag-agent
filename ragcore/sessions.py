# -*- coding: utf-8 -*-
"""会话持久化：会话列表、消息读写、重命名与删除（存于同一个 rag.db）。"""
import json
import time

from . import store

MAX_MESSAGES = 500
DEFAULT_TITLE = "新对话"


def list_sessions(db_path):
    con = store.connect(db_path)
    try:
        rows = con.execute(
            "SELECT s.id, s.title, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) "
            "FROM sessions s ORDER BY s.updated_at DESC").fetchall()
    finally:
        con.close()
    return [{"id": r[0], "title": r[1] or DEFAULT_TITLE, "created_at": r[2] or 0,
             "updated_at": r[3] or 0, "messages": r[4]} for r in rows]


def create_session(db_path, title=""):
    now = time.time()
    con = store.connect(db_path)
    try:
        cur = con.execute("INSERT INTO sessions(title, created_at, updated_at) VALUES(?,?,?)",
                          (str(title or DEFAULT_TITLE).strip()[:80] or DEFAULT_TITLE, now, now))
        con.commit()
        sid = cur.lastrowid
    finally:
        con.close()
    return {"id": sid, "title": str(title or DEFAULT_TITLE).strip()[:80] or DEFAULT_TITLE,
            "created_at": now, "updated_at": now, "messages": 0}


def session_exists(db_path, sid):
    con = store.connect(db_path)
    try:
        return con.execute("SELECT 1 FROM sessions WHERE id=?", (int(sid),)).fetchone() is not None
    except Exception:
        return False
    finally:
        con.close()


def get_session(db_path, sid):
    con = store.connect(db_path)
    try:
        row = con.execute("SELECT id, title, created_at, updated_at FROM sessions WHERE id=?", (int(sid),)).fetchone()
        if not row:
            return None
        msgs = con.execute(
            "SELECT role, content, sources, created_at FROM messages WHERE session_id=? ORDER BY id",
            (int(sid),)).fetchall()
    finally:
        con.close()
    out = []
    for role, content, sources, ts in msgs:
        src = []
        if sources:
            try:
                src = json.loads(sources)
            except Exception:
                src = []
        out.append({"role": role, "content": content, "sources": src, "created_at": ts or 0})
    return {"id": row[0], "title": row[1] or DEFAULT_TITLE, "created_at": row[2] or 0,
            "updated_at": row[3] or 0, "messages": out}


def add_message(db_path, sid, role, content, sources=None):
    """追加一条消息；首条用户消息会自动把默认标题改为问题摘要。返回是否成功。"""
    now = time.time()
    content = str(content or "")
    con = store.connect(db_path)
    try:
        if not con.execute("SELECT 1 FROM sessions WHERE id=?", (int(sid),)).fetchone():
            return False
        con.execute("INSERT INTO messages(session_id, role, content, sources, created_at) VALUES(?,?,?,?,?)",
                    (int(sid), str(role), content,
                     json.dumps(sources, ensure_ascii=False) if sources else "", now))
        if role == "user":
            row = con.execute("SELECT title FROM sessions WHERE id=?", (int(sid),)).fetchone()
            title = (row[0] if row else "") or ""
            if title in ("", DEFAULT_TITLE):
                t = " ".join(content.split())[:28] or DEFAULT_TITLE
                con.execute("UPDATE sessions SET title=?, updated_at=? WHERE id=?", (t, now, int(sid)))
            else:
                con.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, int(sid)))
        else:
            con.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, int(sid)))
        con.commit()
    finally:
        con.close()
    return True


def rename_session(db_path, sid, title):
    title = " ".join(str(title or "").split())[:80] or DEFAULT_TITLE
    con = store.connect(db_path)
    try:
        con.execute("UPDATE sessions SET title=? WHERE id=?", (title, int(sid)))
        con.commit()
    finally:
        con.close()
    return {"ok": True, "id": int(sid), "title": title}


def delete_session(db_path, sid):
    con = store.connect(db_path)
    try:
        con.execute("DELETE FROM messages WHERE session_id=?", (int(sid),))
        con.execute("DELETE FROM sessions WHERE id=?", (int(sid),))
        con.commit()
    finally:
        con.close()
    return {"ok": True}
