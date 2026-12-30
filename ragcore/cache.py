# -*- coding: utf-8 -*-
"""回答缓存：相同问题精确命中 + 相似问题按查询向量相似度复用。

存在知识库同一个 SQLite 的 answer_cache 表里（schema v3）。
每条记录带 sig（索引内容签名 + 模型/参数指纹）：索引或模型变化后旧缓存自动失效。
"""
import array
import json
import math
import re
import time

from . import store

_PUNCT_RE = re.compile(r"[\s，。？！?!,.;；:：、\"'“”‘’（）()\[\]【】<>《》]+")


def norm_question(q):
    """归一化问题：去空白与标点、转小写，用于精确匹配。"""
    return _PUNCT_RE.sub("", str(q or "").strip().lower())


def _cos(a, b):
    if hasattr(math, "sumprod"):
        dot = math.sumprod(a, b)
        na = math.sqrt(math.sumprod(a, a))
        nb = math.sqrt(math.sumprod(b, b))
    else:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _loads(text, default):
    try:
        v = json.loads(text) if text else default
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def cache_stats(db_path):
    """返回缓存条目数、累计命中次数、最近写入时间。"""
    con = store.connect(db_path)
    try:
        row = con.execute("SELECT COUNT(*), COALESCE(SUM(hits), 0), COALESCE(MAX(created_at), 0) "
                          "FROM answer_cache").fetchone()
    finally:
        con.close()
    return {"count": int(row[0] or 0), "hits": int(row[1] or 0), "latest": row[2] or 0}


def cache_clear(db_path):
    """清空回答缓存，返回删除条数。"""
    con = store.connect(db_path)
    try:
        n = con.execute("SELECT COUNT(*) FROM answer_cache").fetchone()[0]
        con.execute("DELETE FROM answer_cache")
        con.commit()
    finally:
        con.close()
    return int(n or 0)


def cache_get(db_path, question, sig, ttl=86400, embed_fn=None, sim=0.0):
    """查询缓存。返回 {answer, sources, tools, exact, sim, age} 或 None。

    - 先按归一化问题精确匹配（不调用 embed_fn，毫秒级）；
    - 未命中且 sim>0 且提供 embed_fn 时，再与同 sig 的缓存问题比向量相似度，取最高且 >= sim 的一条。
    """
    norm = norm_question(question)
    if not norm:
        return None
    cutoff = time.time() - max(1, int(ttl or 0))
    con = store.connect(db_path)
    try:
        row = con.execute("SELECT id, answer, sources, tools, created_at FROM answer_cache "
                          "WHERE norm=? AND sig=? AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                          (norm, sig, cutoff)).fetchone()
        if row:
            con.execute("UPDATE answer_cache SET hits=hits+1 WHERE id=?", (row[0],))
            con.commit()
            return {"answer": row[1], "sources": _loads(row[2], []), "tools": _loads(row[3], []),
                    "exact": True, "sim": 1.0, "age": round(time.time() - (row[4] or 0), 1)}
        if not (sim and sim > 0 and embed_fn):
            return None
        rows = con.execute("SELECT id, question, answer, sources, tools, created_at, embedding "
                           "FROM answer_cache WHERE sig=? AND created_at>=? AND embedding IS NOT NULL",
                           (sig, cutoff)).fetchall()
    finally:
        con.close()
    if not rows:
        return None
    try:
        qv = array.array("f", embed_fn(question))
    except Exception:
        return None
    best = None
    for r in rows:
        try:
            a = array.array("f")
            a.frombytes(r[6])
        except Exception:
            continue
        s = _cos(qv, a)
        if best is None or s > best[0]:
            best = (s, r)
    if not best or best[0] < sim:
        return None
    r = best[1]
    con = store.connect(db_path)
    try:
        con.execute("UPDATE answer_cache SET hits=hits+1 WHERE id=?", (r[0],))
        con.commit()
    finally:
        con.close()
    return {"answer": r[2], "sources": _loads(r[3], []), "tools": _loads(r[4], []),
            "exact": False, "sim": round(best[0], 3), "matched": r[1],
            "age": round(time.time() - (r[5] or 0), 1)}


def cache_put(db_path, question, answer, sources, tools, sig, embedding=None, max_size=128):
    """写入一条回答缓存（同问题同 sig 覆盖旧值），并按条数上限裁剪最旧记录。"""
    norm = norm_question(question)
    answer = str(answer or "").strip()
    if not norm or not answer:
        return False
    blob = None
    if embedding is not None:
        try:
            blob = array.array("f", embedding).tobytes()
        except Exception:
            blob = None
    con = store.connect(db_path)
    try:
        con.execute("DELETE FROM answer_cache WHERE norm=? AND sig=?", (norm, sig))
        con.execute("INSERT INTO answer_cache(norm, question, answer, sources, tools, sig, created_at, hits, embedding) "
                    "VALUES(?,?,?,?,?,?,?,0,?)",
                    (norm, str(question).strip()[:500], answer,
                     json.dumps(sources or [], ensure_ascii=False),
                     json.dumps(tools or [], ensure_ascii=False), sig, time.time(), blob))
        ids = [r[0] for r in con.execute(
            "SELECT id FROM answer_cache ORDER BY created_at DESC, id DESC").fetchall()]
        if max_size and len(ids) > int(max_size):
            old = ids[int(max_size):]
            con.executemany("DELETE FROM answer_cache WHERE id=?", [(i,) for i in old])
        con.commit()
        return True
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        return False
    finally:
        con.close()
