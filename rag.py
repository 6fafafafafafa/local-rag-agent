#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机资料检索 Agent（最小可用版）

用法：
  python rag.py index [目录]     解析并索引目录下的资料（多个目录用 ; 分隔）
  python rag.py ask "问题"       检索 + 小模型带引用作答
  python rag.py search "问题"    只看召回片段，不调用生成模型（最快）
  python rag.py list             列出已索引的文件

支持格式：.txt / .md / .docx / .pdf（pypdf）/ .xlsx（openpyxl）/ .pptx；txt 自动识别 UTF-8 与 GBK。
依赖：本机 Ollama 已安装 qwen3.5:4b（生成）与 bge-m3（向量）。
配置：同目录 config.json（首次运行自动生成）可改模型、召回数、分块、提示词等，改完重启生效。
所有数据都在同目录的 rag.db（SQLite 单文件）里。
"""
import argparse
import array
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

import mcp_client

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

if getattr(sys, "frozen", False):
    HERE = os.path.dirname(sys.executable)          # 打包成 exe 后：数据放在 exe 同目录
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("RAG_DB") or os.path.join(HERE, "rag.db")
CONFIG_PATH = os.path.join(HERE, "config.json")
DEFAULT_CONFIG = {
    "chat_model": "qwen3.5:4b",
    "embed_model": "bge-m3",
    "top_k": 5,
    "chunk_size": 500,
    "chunk_overlap": 80,
    "num_ctx": 4096,
    "num_predict": 384,
    "temperature": 0.2,
    "default_dir": "D:\\dataindex",
    "keep_alive": "10m",
    "search_budget_chars": 2500,
    "tool_result_chars": 1800,
    "history_turns": 2,
    "history_budget_chars": 900,
    "system_prompt": "",
    "agent_system_prompt": "",
}


def load_config():
    """读取同目录 config.json（不存在时自动生成一份默认配置）；缺失项用默认值并回写补齐。"""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user = json.load(f)
            if isinstance(user, dict):
                for k, v in user.items():
                    if k in cfg and v not in (None, ""):
                        cfg[k] = v
                if any(k not in user for k in cfg):
                    try:
                        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                            json.dump(cfg, f, ensure_ascii=False, indent=2)
                    except Exception:
                        pass
        except Exception as e:
            print("读取 config.json 失败，使用默认配置: %s" % e)
    else:
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return cfg


CONFIG = load_config()
OLLAMA = "http://localhost:11434"
CHAT_MODEL = str(CONFIG["chat_model"])
EMBED_MODEL = str(CONFIG["embed_model"])
CHAT_OPTIONS = {"num_ctx": int(CONFIG["num_ctx"]), "num_predict": int(CONFIG["num_predict"]),
                "temperature": float(CONFIG["temperature"])}
EMBED_BATCH = 16
CHUNK_SIZE = int(CONFIG["chunk_size"])
CHUNK_OVERLAP = int(CONFIG["chunk_overlap"])
TOP_K = int(CONFIG["top_k"])
KEEP_ALIVE = str(CONFIG["keep_alive"])                 # 生成模型驻留时间（原来 30m，缩短以省显存）
SEARCH_BUDGET_CHARS = int(CONFIG["search_budget_chars"])   # search_docs 返回片段的总字数上限
TOOL_RESULT_CHARS = int(CONFIG["tool_result_chars"])       # 单条工具结果的字数上限
HISTORY_TURNS = int(CONFIG["history_turns"])               # 多轮对话保留最近几轮问答
HISTORY_BUDGET_CHARS = int(CONFIG["history_budget_chars"])  # 历史消息总字数上限
SUPPORTED_EXT = {".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx", ".pptx"}
_ollama_lock = threading.RLock()   # 串行化 embed 与 chat，避免两个模型同时驻留显存

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, payload, timeout=900):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(OLLAMA + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError("Ollama %s 返回 %s: %s" % (path, e.code, body))


def loaded_models():
    """返回当前驻留在 Ollama 里的模型名列表。"""
    try:
        with _opener.open(OLLAMA + "/api/ps", timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [m.get("name") or m.get("model") or "" for m in (data.get("models") or [])]
    except Exception:
        return []


def unload(model):
    try:
        post("/api/generate", {"model": model, "keep_alive": 0}, timeout=60)
    except Exception:
        pass


def unload_if_loaded(model):
    """只卸载当前确实驻留的模型，避免对未加载的模型触发无谓的加载再卸载。"""
    for name in loaded_models():
        if name == model or name.startswith(model + ":") or model.startswith(name + ":"):
            unload(model)
            return True
    return False


def embed(texts, keep_alive="10m", evict_chat=False):
    """批量向量化。evict_chat=True 时先卸载生成模型（索引阶段），避免两个模型同时占显存。"""
    out = []
    with _ollama_lock:
        if evict_chat:
            unload_if_loaded(CHAT_MODEL)
        for i in range(0, len(texts), EMBED_BATCH):
            batch = texts[i:i + EMBED_BATCH]
            r = None
            for attempt in range(3):
                try:
                    r = post("/api/embed", {"model": EMBED_MODEL, "input": batch, "keep_alive": keep_alive})
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(1.5 * (attempt + 1))
            embs = r.get("embeddings")
            if not embs or len(embs) != len(batch):
                raise RuntimeError("embedding 返回异常: " + str(r)[:200])
            out.extend(embs)
            print("  向量化 %d/%d" % (min(i + EMBED_BATCH, len(texts)), len(texts)), flush=True)
    return out


# ---------- 解析 ----------

def _decode_text(raw):
    """txt/md 解码：优先 UTF-8（含 BOM），失败再按 GB18030（兼容 GBK/GB2312）。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace")
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


_parse_error = ""


def read_text(path):
    """解析文件为纯文本；失败返回 None，原因写入 _parse_error。"""
    global _parse_error
    _parse_error = ""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".markdown", ".txt"):
        with open(path, "rb") as f:
            return _decode_text(f.read())
    if ext == ".docx":
        try:
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml")
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            root = ET.fromstring(xml)
            paras = []
            for p in root.iter(ns + "p"):
                t = "".join(n.text or "" for n in p.iter(ns + "t"))
                if t.strip():
                    paras.append(t.strip())
            return "\n\n".join(paras) or None
        except Exception as e:
            _parse_error = "DOCX 解析失败（%s）" % type(e).__name__
            return None
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            _parse_error = "缺少 PDF 解析器 pypdf"
            return None
        try:
            reader = PdfReader(path)
            pages = [(pg.extract_text() or "").strip() for pg in reader.pages]
        except Exception as e:
            _parse_error = "PDF 解析失败（可能已加密或损坏：%s）" % type(e).__name__
            return None
        parts = []
        for i, t in enumerate(pages, 1):
            if t:
                parts.append("## 第 %d 页\n\n%s" % (i, t))
        if not parts:
            _parse_error = "PDF 没有可提取的文字（可能是扫描件，需 OCR）"
            return None
        return "\n\n".join(parts)
    if ext == ".xlsx":
        try:
            from openpyxl import load_workbook
        except ImportError:
            _parse_error = "缺少 Excel 解析器 openpyxl"
            return None
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as e:
            _parse_error = "XLSX 解析失败（%s）" % type(e).__name__
            return None
        parts = []
        try:
            for ws in wb.worksheets:
                rows = []
                for row in ws.iter_rows(values_only=True):
                    cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                    if cells:
                        rows.append("\t".join(cells))
                if rows:
                    parts.append("## 工作表：%s\n\n%s" % (ws.title, "\n\n".join(rows)))
        except Exception as e:
            _parse_error = "XLSX 读取失败（%s）" % type(e).__name__
            return None
        finally:
            try:
                wb.close()
            except Exception:
                pass
        if not parts:
            _parse_error = "XLSX 是空文件"
            return None
        return "\n\n".join(parts)
    if ext == ".pptx":
        try:
            a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
            parts = []
            with zipfile.ZipFile(path) as z:
                slides = []
                for n in z.namelist():
                    m = re.match(r"ppt/slides/slide(\d+)\.xml$", n)
                    if m:
                        slides.append((int(m.group(1)), n))
                for num, n in sorted(slides):
                    root = ET.fromstring(z.read(n))
                    paras = []
                    for p in root.iter(a + "p"):
                        t = "".join(x.text or "" for x in p.iter(a + "t"))
                        if t.strip():
                            paras.append(t.strip())
                    if paras:
                        parts.append("## 第 %d 页\n\n%s" % (num, "\n\n".join(paras)))
        except Exception as e:
            _parse_error = "PPTX 解析失败（%s）" % type(e).__name__
            return None
        if not parts:
            _parse_error = "PPTX 中没有文字"
            return None
        return "\n\n".join(parts)
    _parse_error = "不支持的文件类型"
    return None


def split_sections(text):
    """按 Markdown 标题切段，返回 [(标题路径, 正文)]。"""
    sections = []
    stack = []
    buf = []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append((" > ".join(t for _, t in stack), body))

    for ln in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            flush()
            buf = []
            lvl, title = len(m.group(1)), m.group(2).strip()
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            stack.append((lvl, title))
        else:
            buf.append(ln)
    flush()
    return sections


def chunk_body(body, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """按段落切块，超长段落按句切，相邻块保留尾部重叠。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    units = []
    for p in paras:
        if len(p) <= size:
            units.append(p)
        else:
            buf = ""
            for s in re.split(r"(?<=[。！？!?；;])", p):
                s = s.strip()
                if not s:
                    continue
                if len(buf) + len(s) <= size:
                    buf += s
                else:
                    if buf:
                        units.append(buf)
                    buf = s
            if buf:
                units.append(buf)
    chunks, cur = [], ""
    for u in units:
        if not cur:
            cur = u
        elif len(cur) + len(u) + 1 <= size:
            cur = cur + "\n" + u
        else:
            chunks.append(cur)
            tail = cur[-overlap:] if overlap and len(cur) > overlap else ""
            cur = (tail + "\n" + u).strip() if tail else u
    if cur:
        chunks.append(cur)
    return chunks


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------- 存储 ----------

def connect():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS docs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT UNIQUE NOT NULL,
        mtime REAL, sha TEXT, chunk_count INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS chunks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        doc_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        heading TEXT, text TEXT NOT NULL, vec BLOB NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)")
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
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


def db_info():
    """返回知识库概况：索引目录（单个或多个）、索引时间、全部文件路径、片段数。"""
    con = connect()
    docs = [r[0] for r in con.execute("SELECT path FROM docs ORDER BY path")]
    chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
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


_DIR_RE = re.compile(r"(检索|索引|搜索|知识库|资料库).{0,10}(目录|路径|位置|地址|文件夹)"
                     r"|(目录|路径).{0,6}(是哪里|在哪|是什么|哪里|哪个)|索引.{0,4}(哪个|什么)目录")
_LIST_RE = re.compile(r"(列出|列一下|罗列|显示|查看|看看).{0,8}(资料|文件|文档|清单|列表)"
                      r"|(全部|所有|整个).{0,6}(资料|文件|文档)|(资料|文件|文档)(列表|清单|目录)"
                      r"|有哪些(资料|文件|文档)|多少(个)?(文件|资料|文档)")
_CONTENT_RE = re.compile(r"怎么|如何|为什么|多少元|标准|规定|需要|应该|流程|条件|时限|多久|几点")


def _owner_dir(path, dirs):
    """返回 path 所属的索引根目录（最长前缀匹配），不属于任何根目录时返回空串。"""
    for d in sorted(dirs, key=len, reverse=True):
        try:
            if os.path.commonpath([path, d]) == d:
                return d
        except ValueError:
            continue
    return ""


def list_text(info=None):
    """把已索引文件按文件夹分组列成纯文本清单。"""
    info = info or db_info()
    dirs = info.get("dirs") or ([info["dir"]] if info.get("dir") else [])
    groups = {}
    for p in info["docs"]:
        owner = _owner_dir(p, dirs)
        if len(dirs) > 1 and owner:
            # 多目录：按根目录分组，文件名显示相对该目录的路径
            key = os.path.basename(owner.rstrip("\\/")) or owner
            groups.setdefault(key, []).append(os.path.relpath(p, owner))
        else:
            base = owner or (dirs[0] if dirs else "")
            rp = os.path.relpath(p, base) if base else os.path.basename(p)
            parts = rp.split(os.sep)
            key = parts[0] if len(parts) > 1 else "（根目录）"
            groups.setdefault(key, []).append(os.path.basename(p) if len(parts) > 1 else rp)
    if len(dirs) > 1:
        head = "当前索引目录（%d 个）：\n%s" % (len(dirs), "\n".join("  - " + d for d in dirs))
    else:
        head = "当前索引目录：%s" % (info["dir"] or "（未记录）")
    lines = [head,
             "共 %d 个文件、%d 个片段：" % (len(info["docs"]), info["chunks"])]
    for key in sorted(groups):
        lines.append("")
        lines.append("%s（%d 个）" % (key, len(groups[key])))
        for i, name in enumerate(sorted(groups[key]), 1):
            lines.append("%d、%s" % (i, name))
    return "\n".join(lines)


def route_question(question):
    """目录 / 清单 / 统计类问题直接用索引库回答，不走向量检索和小模型。
    命中返回 (类型, 回答文本)，否则返回 None。"""
    q = question.strip()
    info = db_info()
    if not info["docs"]:
        return None
    if _DIR_RE.search(q):
        text = "当前索引目录：%s\n共 %d 个文件、%d 个片段" % (info["dir"] or "（未记录）", len(info["docs"]), info["chunks"])
        if info["indexed_at"]:
            text += "，最近索引时间 " + info["indexed_at"]
        return ("dir", text + "。")
    if _LIST_RE.search(q) and not _CONTENT_RE.search(q):
        return ("list", list_text(info))
    return None


def rel(path):
    try:
        r = os.path.relpath(path, HERE)
    except ValueError:
        return path
    return path if r.startswith("..") else r


# ---------- 命令 ----------

def cmd_index(directory):
    dirs = parse_dirs(directory)
    if not dirs:
        sys.exit("没有指定索引目录")
    for d in dirs:
        if not os.path.isdir(d):
            sys.exit("目录不存在: " + d)
    con = connect()
    files = []
    for directory in dirs:
        for root, sub, names in os.walk(directory):
            sub[:] = sorted(d for d in sub if not d.startswith(".") and d not in ("__pycache__", "node_modules"))
            for n in sorted(names):
                if os.path.splitext(n)[1].lower() in SUPPORTED_EXT:
                    files.append(os.path.join(root, n))
    files = sorted(set(files))

    existing = {p: (did, sha) for p, did, sha in con.execute("SELECT path, id, sha FROM docs")}
    seen, todo = set(), []
    for f in files:
        seen.add(f)
        sha = sha1_file(f)
        if f in existing and existing[f][1] == sha:
            continue
        todo.append((f, sha))
    for p in [p for p in existing if p not in seen]:
        did = existing[p][0]
        con.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
        con.execute("DELETE FROM docs WHERE id=?", (did,))
        print("移除: " + rel(p))
    if not todo:
        set_meta(con, dirs)
        con.commit()
        print("索引已是最新，无需更新。")
        return

    items, parsed = [], {}
    for f, sha in todo:
        text = read_text(f)
        if text is None:
            print("跳过（%s）: %s" % (_parse_error or "无法解析", rel(f)))
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        n = 0
        for heading, body in split_sections(text):
            for c in chunk_body(body):
                items.append((f, sha, heading, c))
                n += 1
        parsed[f] = (sha, n)
        print("解析 %s: %d 个片段" % (rel(f), n))
    if not items:
        set_meta(con, dirs)
        con.commit()
        print("没有可索引的内容。")
        return

    print("开始向量化 %d 个片段（%s，首次加载约 8 秒）..." % (len(items), EMBED_MODEL))
    t0 = time.time()
    with _ollama_lock:
        vecs = embed([it[3] for it in items], evict_chat=True)
        unload(EMBED_MODEL)
    print("向量化完成，用时 %.1fs，卸载 %s 释放显存" % (time.time() - t0, EMBED_MODEL))

    for f, (sha, n) in parsed.items():
        row = con.execute("SELECT id FROM docs WHERE path=?", (f,)).fetchone()
        if row:
            did = row[0]
            con.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            con.execute("UPDATE docs SET mtime=?, sha=?, chunk_count=? WHERE id=?",
                        (os.path.getmtime(f), sha, n, did))
        else:
            cur = con.execute("INSERT INTO docs(path, mtime, sha, chunk_count) VALUES(?,?,?,?)",
                              (f, os.path.getmtime(f), sha, n))
            did = cur.lastrowid
        seq = 0
        for (ff, _, heading, text), vec in zip(items, vecs):
            if ff != f:
                continue
            con.execute("INSERT INTO chunks(doc_id, seq, heading, text, vec) VALUES(?,?,?,?,?)",
                        (did, seq, heading, text, array.array("f", vec).tobytes()))
            seq += 1
    con.commit()
    set_meta(con, dirs)
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print("索引完成：%d 个文件，共 %d 个片段，库文件 %s" % (len(parsed), total, rel(DB_PATH)))


def cmd_list():
    con = connect()
    rows = con.execute("SELECT path, chunk_count, mtime FROM docs ORDER BY path").fetchall()
    if not rows:
        print("索引为空，先运行: python rag.py index")
        return
    print("共 %d 个文件：" % len(rows))
    for p, n, m in rows:
        print("  %s  (%d 片段, 修改于 %s)" % (rel(p), n, time.strftime("%Y-%m-%d %H:%M", time.localtime(m))))


def load_chunks(con):
    rows = con.execute("""SELECT c.id, c.seq, c.heading, c.text, c.vec, d.path
                          FROM chunks c JOIN docs d ON d.id = c.doc_id""").fetchall()
    chunks = []
    for cid, seq, heading, text, blob, path in rows:
        a = array.array("f")
        a.frombytes(blob)
        chunks.append({"id": cid, "seq": seq, "heading": heading or "", "text": text, "vec": a, "path": path})
    return chunks


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def tokenize(s):
    s = s.lower()
    words = re.findall(r"[a-z0-9_]+", s)
    cjk = re.findall(r"[\u4e00-\u9fff]", s)
    grams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)] or cjk
    return set(words) | set(grams)


def retrieve(query, k=TOP_K):
    con = connect()
    chunks = load_chunks(con)
    if not chunks:
        sys.exit("索引为空，先运行: python rag.py index")
    qv = array.array("f", embed([query], keep_alive="1m")[0])
    qt = tokenize(query)
    for c in chunks:
        c["vec_score"] = cosine(qv, c["vec"])
        tt = tokenize(c["heading"] + "\n" + c["text"])
        c["kw_score"] = (len(qt & tt) / len(qt)) if qt else 0.0
    by_vec = sorted(range(len(chunks)), key=lambda i: -chunks[i]["vec_score"])
    by_kw = sorted(range(len(chunks)), key=lambda i: -chunks[i]["kw_score"])
    rrf = {}
    for r, i in enumerate(by_vec):
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (60 + r + 1)
    for r, i in enumerate(by_kw):
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (60 + r + 1)
    top = sorted(rrf, key=lambda i: -rrf[i])[:k]
    out = []
    for i in top:
        c = dict(chunks[i])
        c["rrf"] = rrf[i]
        out.append(c)
    return out


def clip_text(text, limit):
    """把工具结果截断到 limit 字符以内，避免撑爆小模型上下文。"""
    if text is None:
        return ""
    text = str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + "\n…（结果过长已截断，其余 %d 字未显示）" % (len(text) - limit)


def format_sources(chunks, sources, seen, budget=None, max_n=10):
    """把召回片段拼成带全局编号的文本（受总字符预算约束），就地更新 sources / seen。"""
    budget = SEARCH_BUDGET_CHARS if budget is None else budget
    lines, used, shown = [], 0, 0
    for c in chunks:
        key = (c["path"], c["seq"])
        if key in seen:
            n = seen[key]
        elif len(sources) >= max_n:
            continue
        else:
            n = len(sources) + 1
        text = c.get("text") or ""
        head = "[%d] 文件：%s｜章节：%s" % (n, rel(c["path"]), c["heading"] or "正文")
        room = budget - used - len(head) - 1
        if room < 80:
            break
        if key not in seen:
            sources.append(c)
            seen[key] = n
        if len(text) > room:
            text = text[:room] + "…"
        block = head + "\n" + text
        lines.append(block)
        used += len(block) + 2
        shown += 1
    if not lines:
        return "（没有找到相关片段）"
    out = "\n\n".join(lines)
    if shown < len(chunks):
        out += "\n\n（共检索到 %d 个片段，受上下文预算限制仅提供前 %d 个）" % (len(chunks), shown)
    return out


def _trim_history(messages, keep_recent=2, old_limit=300):
    """多轮工具调用时压缩较早的 tool 结果，避免累计超出小模型上下文。"""
    out = list(messages)
    idx = [i for i, m in enumerate(out) if m.get("role") == "tool"]
    for i in (idx[:-keep_recent] if keep_recent > 0 else idx):
        c = out[i].get("content") or ""
        if len(c) > old_limit:
            m = dict(out[i])
            m["content"] = c[:old_limit] + "\n…（较早的工具结果已压缩，原文 %d 字）" % len(c)
            out[i] = m
    return out


def _prepare_history(history, max_turns=None, max_chars=None):
    """清洗多轮历史：只保留最近 max_turns 轮，截断单条长度并控制总字数，去掉旧引用编号。"""
    max_turns = HISTORY_TURNS if max_turns is None else max_turns
    max_chars = HISTORY_BUDGET_CHARS if max_chars is None else max_chars
    if not isinstance(history, (list, tuple)) or max_turns <= 0:
        return []
    out = []
    for m in history:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if role == "assistant":
            content = re.sub(r"\[\d+\]", "", content).strip()
            content = content[:300]
        else:
            content = content[:200]
        if content:
            out.append({"role": role, "content": content})
    out = out[-max_turns * 2:]
    while out and out[0]["role"] != "user":
        out.pop(0)
    while out and sum(len(m["content"]) for m in out) > max_chars:
        out.pop(0)
        while out and out[0]["role"] != "user":
            out.pop(0)
    return out


def cmd_search(query, k=TOP_K):
    t0 = time.time()
    top = retrieve(query, k)
    print("召回 %d 个片段（%.1fs）：" % (len(top), time.time() - t0))
    for i, c in enumerate(top, 1):
        print("\n[%d] %s | %s | 片段#%d" % (i, rel(c["path"]), c["heading"] or "正文", c["seq"]))
        print("    向量=%.3f 关键词=%.2f" % (c["vec_score"], c["kw_score"]))
        preview = c["text"][:120].replace("\n", " ")
        print("    " + preview + ("..." if len(c["text"]) > 120 else ""))


SYSTEM_PROMPT = (
    "你是一个本地资料检索助手。只能依据用户给出的【资料片段】回答，不得使用片段以外的知识。"
    "每个结论后用 [编号] 标注来源，例如 [1][2]。如果片段里找不到答案，直接回答“资料库中没有找到相关内容”，不要编造。"
    "回答简洁，使用中文。\n"
    "输出要求（纯文本，不要 Markdown）：\n"
    "1. 只输出普通文本，禁止使用任何 Markdown 记号：不要用 ** 加粗、* 或 - 做列表、# 做标题、` 代码、> 引用、| 做表格。\n"
    "2. 第一句直接给结论，不要用“根据资料片段”这类开场白。\n"
    "3. 需要分条时用「1、」「2、」「3、」开头，每条单独一行。\n"
    "4. 引用编号 [n] 紧跟在对应结论句末，不要单独占一行，也不要重复标注。\n"
    "5. 除用户要求展开外，整段回答控制在 120 字以内。"
)
if CONFIG.get("system_prompt"):
    SYSTEM_PROMPT = str(CONFIG["system_prompt"])


def strip_md(text):
    """把模型可能残留的 Markdown 记号清成普通文本（提示词已禁止，这里兜底）。"""
    lines = []
    for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = ln.strip()
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^[-*+•]\s+", "· ", s)
        s = re.sub(r"^(\d+)[.)]\s+", r"\1、", s)
        s = re.sub(r"^>\s?", "", s)
        if re.fullmatch(r"\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{0,}:?\s*\|?", s):
            continue
        if s.startswith("|") and s.endswith("|"):
            s = " ｜ ".join(c.strip() for c in s.strip("|").split("|"))
        lines.append(s)
    out = "\n".join(lines)
    out = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", out)
    out = re.sub(r"__([^_\n]+)__", r"\1", out)
    out = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", out)
    out = re.sub(r"`([^`\n]+)`", r"\1", out)
    out = re.sub(r"^\s*([-*_]\s*){3,}$", "", out, flags=re.M)
    return out.replace("**", "").replace("`", "")


def tidy_answer(text):
    """清理模型输出：清 Markdown 记号、去掉单独成行的引用编号、压缩多余空行。"""
    text = strip_md(text)
    kept = []
    for ln in text.split("\n"):
        if re.fullmatch(r"\s*(\[\d+\]\s*)+[。；;，,、]?\s*", ln):
            continue
        kept.append(ln.rstrip())
    out = "\n".join(kept)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def build_messages(question, top):
    parts = []
    for i, c in enumerate(top, 1):
        parts.append("[%d] 文件：%s｜章节：%s\n%s" % (i, rel(c["path"]), c["heading"] or "正文", c["text"]))
    user = "【资料片段】\n" + "\n\n".join(parts) + "\n\n【问题】" + question
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _claim_tokens(text):
    text = re.sub(r"\[\d+(?:[,\s]*\d+)*\]", " ", text)
    toks = set(re.findall(r"\d+(?::\d+)?%?", text))
    toks |= {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]+", text)}
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    toks |= {cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)}
    return toks


def _evidence_score(toks, chunk_text):
    ct = chunk_text.lower()
    score = 0.0
    for t in toks:
        if t in ct:
            score += 2.0 if t[0].isdigit() else 1.0
    return score


def fix_citations(answer, top):
    """按内容证据校验并回填引用编号：
    - 每句话按证据重合度找出最匹配的片段；
    - 剔除证据明显不足的引用（低于最高分 0.35 倍）；
    - 全部引用都不成立、或原引用远弱于最佳片段（<1/1.6）时，改写为最佳片段编号。
    返回 (修正后的答案, 修正处数)。"""
    chunk_texts = [c["heading"] + "\n" + c["text"] for c in top]
    parts = re.split(r"(?<=[。！？；\n])", answer)
    out, fixes = [], 0
    marker_re = re.compile(r"\[(\d+(?:[,\s]*\d+)*)\]")
    for seg in parts:
        groups = marker_re.findall(seg)
        if not groups:
            out.append(seg)
            continue
        toks = _claim_tokens(seg)
        if not toks:
            out.append(seg)
            continue
        scores = [_evidence_score(toks, t) for t in chunk_texts]
        best = max(range(len(chunk_texts)), key=lambda i: scores[i])
        best_score = scores[best]
        cited = []
        for g in groups:
            cited.extend(int(x) for x in re.findall(r"\d+", g))
        cited = list(dict.fromkeys(c for c in cited if 1 <= c <= len(chunk_texts)))
        if best_score > 0 and cited:
            keep = [c for c in cited if scores[c - 1] >= 0.35 * best_score]
            if not keep:
                keep = [best + 1]
            elif (best + 1) not in keep and best_score > 1.6 * max(scores[c - 1] for c in keep):
                keep = [best + 1]
        else:
            keep = cited
        if not keep:
            out.append(seg)
            continue
        new_marker = "".join("[%d]" % c for c in keep)
        old_marker = "".join("[%s]" % g.replace(" ", "") for g in groups)
        if new_marker != old_marker:
            first = marker_re.search(seg)
            rest = marker_re.sub("", seg[first.end():])
            seg = seg[:first.start()] + new_marker + rest
            fixes += 1
        out.append(seg)
    return "".join(out), fixes


AGENT_SYSTEM_PROMPT = (
    "你是一个本地资料检索助手，可以调用工具。\n"
    "规则：\n"
    "1. 凡是涉及公司制度、流程、规定、资料内容的问题，必须先调用 search_docs 工具检索，再依据返回的片段回答，不要凭记忆直接回答。\n"
    "2. 需要列文件清单时调用 list_files；涉及当前时间、员工信息等实时或业务数据时，调用名字以 mcp__ 开头的 MCP 工具。\n"
    "3. 只能依据工具返回的内容回答，不得使用工具结果以外的知识。每个结论后用 [编号] 标注来源（编号用 search_docs 返回的编号），例如 [1][2]。\n"
    "4. 工具结果里找不到答案时，直接回答“资料库中没有找到相关内容”，不要编造。\n"
    "5. 输出纯文本，不要使用任何 Markdown 记号（不要 ** 加粗、* 或 - 列表、# 标题、` 代码、| 表格）；需要分条时用「1、」「2、」开头，每条单独一行。\n"
    "6. 第一句直接给结论，不要用“根据资料片段”这类开场白；回答简洁，控制在 120 字以内。\n"
    "7. 问候、闲聊类问题不需要调用工具，直接简短回答。\n"
    "8. 结合上面的对话历史理解指代（如“那…呢”“刚才说的”）：问之前聊过什么、让你复述或改写上一轮回答时，直接根据历史回答，不要调用工具；需要检索时，把指代替换成历史里的具体对象再调用 search_docs。"
)
if CONFIG.get("agent_system_prompt"):
    AGENT_SYSTEM_PROMPT = str(CONFIG["agent_system_prompt"])

LOCAL_TOOLS = [
    {"type": "function", "function": {
        "name": "search_docs",
        "description": "在本地资料库中检索与问题相关的片段，返回带全局编号的片段（含文件名、章节）。凡是涉及资料内容的问题都必须先调用本工具。",
        "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "检索问题或关键词"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "list_files",
        "description": "列出资料库里已索引的全部文件，按文件夹分组。",
        "parameters": {"type": "object", "properties": {}}}},
]

_CHITCHAT_RE = re.compile(r"^(你好|您好|hi|hello|嗨|哈喽|在吗|你是谁|谢谢|多谢)", re.I)
_FOLLOWUP_RE = re.compile(r"刚才|刚刚|之前(问|说|聊)|上面(说|提|讲|的)|上一(个|条|轮|句|次|题)|我问的|你说的|复述|我问了什么|我说了什么")

_MCP = None


def get_mcp():
    global _MCP
    if _MCP is None:
        try:
            _MCP = mcp_client.MCPManager(os.path.join(HERE, "mcp_servers.json"))
        except Exception as e:
            _MCP = mcp_client.MCPManager(None)
            _MCP.errors.append(str(e))
    return _MCP


def _source_dicts(sources):
    return [{"n": i + 1, "file": os.path.basename(c["path"]), "path": c["path"], "heading": c["heading"] or "正文",
             "seq": c["seq"], "score": round(c.get("vec_score", 0.0), 3), "kw": round(c.get("kw_score", 0.0), 2),
             "text": c["text"]} for i, c in enumerate(sources)]


def _refusal_hint(text):
    if any(k in text for k in ("资料库中没有找到", "没有找到相关内容", "没有提到", "资料中没有")):
        info = db_info()
        return "没有在资料库里找到相关内容。当前索引目录 %s（%d 个文件）；如需补充资料，请放入该目录后点“重建索引”。" % (
            info["dir"] or "（未记录）", len(info["docs"]))
    return ""


def _fixed_answer(question, top):
    with _ollama_lock:
        unload_if_loaded(EMBED_MODEL)
        r = post("/api/chat", {"model": CHAT_MODEL, "messages": build_messages(question, top), "stream": False,
                               "think": False, "keep_alive": KEEP_ALIVE, "options": CHAT_OPTIONS})
    if "error" in r:
        raise RuntimeError(str(r["error"]))
    return ((r.get("message") or {}).get("content") or "").strip()


def agent_stream(question, top_k=TOP_K, max_rounds=4, history=None):
    """带工具调用（本地工具 + MCP 工具）的问答主循环，产出与网页 SSE 相同结构的事件字典：
    status / tool / tool_result / delta / reset / sources / final / done / error
    history: 可选的多轮历史 [{"role": "user"|"assistant", "content": ...}]，只保留最近几轮并计入上下文预算。"""
    t0 = time.time()
    hist = _prepare_history(history)
    hit = route_question(question)
    if hit:
        yield {"type": "status", "message": "目录/清单类问题：直接由索引库回答，不调用生成模型"}
        yield {"type": "final", "answer": hit[1], "fixes": 0, "elapsed": round(time.time() - t0, 1), "hint": ""}
        yield {"type": "done"}
        return

    mcp = get_mcp()
    tools = LOCAL_TOOLS + mcp.tool_specs()
    sources, seen = [], {}

    budget_left = [max(600, SEARCH_BUDGET_CHARS - sum(len(m["content"]) for m in hist))]

    def add_sources(chunks):
        # 单次 search_docs 与多次工具调用合计都不超过上下文预算
        if budget_left[0] < 80:
            return "（上下文预算已用完，不再提供更多片段）"
        text = format_sources(chunks, sources, seen, budget=budget_left[0])
        budget_left[0] -= len(text)
        return text

    def exec_tool(name, args):
        if name == "search_docs":
            q = str((args or {}).get("query") or "").strip()
            if not q:
                return "错误：query 不能为空", "参数缺失"
            top = retrieve(q, top_k)
            return add_sources(top), "召回 %d 个片段" % len(top)
        if name == "list_files":
            info = db_info()
            return clip_text(list_text(info), TOOL_RESULT_CHARS), "列出 %d 个文件" % len(info["docs"])
        if name.startswith("mcp__"):
            try:
                text = mcp.call(name, args or {})
            except Exception as e:
                return "工具调用失败：%s" % e, "调用失败"
            clipped = clip_text(text, TOOL_RESULT_CHARS)
            note = "返回 %d 字" % len(text) + ("（已截断）" if len(clipped) != len(text) else "")
            return clipped, note
        return "未知工具：%s" % name, "未知工具"

    messages = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}] + hist + [{"role": "user", "content": question}]
    used_tool, answer = False, ""
    for rnd in range(max_rounds):
        yield {"type": "status", "message": "正在理解问题…" if rnd == 0 else "正在根据工具结果整理回答…"}
        payload = {"model": CHAT_MODEL, "messages": _trim_history(messages), "stream": True, "think": False,
                   "keep_alive": KEEP_ALIVE, "options": CHAT_OPTIONS, "tools": tools}
        req = urllib.request.Request(OLLAMA + "/api/chat", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        content, calls = "", []
        with _ollama_lock:
            unload_if_loaded(EMBED_MODEL)   # 生成前释放向量模型，避免两个模型同时驻留显存
            with _opener.open(req, timeout=900) as resp:
                for raw in resp:
                    raw = raw.decode("utf-8", "replace").strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if obj.get("error"):
                        raise RuntimeError(str(obj["error"]))
                    m = obj.get("message") or {}
                    piece = m.get("content") or ""
                    if piece:
                        content += piece
                        yield {"type": "delta", "text": piece}
                    if m.get("tool_calls"):
                        calls = m["tool_calls"]
                    if obj.get("done"):
                        break
        if calls:
            used_tool = True
            if content:
                yield {"type": "reset"}
            messages.append({"role": "assistant", "content": content,
                             "tool_calls": [{"function": {"name": c["function"]["name"],
                                                          "arguments": c["function"].get("arguments") or {}}} for c in calls]})
            for c in calls:
                fn = c["function"]
                name = fn.get("name") or ""
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                yield {"type": "tool", "name": name, "args": args}
                try:
                    result, summary = exec_tool(name, args)
                except Exception as e:
                    result, summary = "工具执行失败：%s" % e, "失败：%s" % str(e)[:60]
                yield {"type": "tool_result", "name": name, "summary": summary}
                messages.append({"role": "tool", "content": result, "tool_name": name})
            continue
        answer = content
        break

    followup_ok = bool(hist) and bool(_FOLLOWUP_RE.search(question.strip()))
    if (not used_tool and not ((_CHITCHAT_RE.search(question.strip()) or followup_ok) and answer.strip())) or not answer.strip():
        yield {"type": "status", "message": "改用固定检索兜底…"}
        if answer:
            yield {"type": "reset"}
        top = retrieve(question, top_k)
        sources = top
        answer = _fixed_answer(question, top)
    if not answer.strip():
        yield {"type": "error", "message": "模型没有返回内容"}
        return

    fixed, fixes = fix_citations(answer, sources)
    fixed = tidy_answer(fixed)
    if sources:
        yield {"type": "sources", "sources": _source_dicts(sources), "elapsed": round(time.time() - t0, 1)}
    yield {"type": "final", "answer": fixed, "fixes": fixes, "elapsed": round(time.time() - t0, 1),
           "hint": _refusal_hint(fixed)}
    yield {"type": "done"}


def cmd_ask(question, k=TOP_K):
    for ev in agent_stream(question, top_k=k):
        t = ev["type"]
        if t == "status":
            print("… " + ev["message"])
        elif t == "tool":
            print("  [工具] 调用 %s(%s)" % (ev["name"], json.dumps(ev["args"], ensure_ascii=False)))
        elif t == "tool_result":
            print("  [工具] %s → %s" % (ev["name"], ev["summary"]))
        elif t == "sources":
            print("\n=== 来源 ===")
            for s in ev["sources"]:
                print("[%d] %s | %s | 片段#%d | 相似度 %.3f" % (s["n"], rel(s["path"]), s["heading"], s["seq"], s["score"]))
        elif t == "final":
            print("\n=== 回答（%.1fs）===\n%s\n" % (ev["elapsed"], ev["answer"]))
            if ev.get("fixes"):
                print("（已自动修正 %d 处引用编号）\n" % ev["fixes"])
            if ev.get("hint"):
                print("提示：" + ev["hint"] + "\n")
        elif t == "error":
            print("出错：" + ev["message"])


def main():
    ap = argparse.ArgumentParser(description="本机资料检索 Agent（最小可用版）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("index", help="解析并索引目录")
    p.add_argument("directory", nargs="?", default=os.path.join(HERE, "sample_docs"))
    p = sub.add_parser("ask", help="检索并回答")
    p.add_argument("question")
    p.add_argument("-k", type=int, default=TOP_K)
    p = sub.add_parser("search", help="只召回不生成")
    p.add_argument("question")
    p.add_argument("-k", type=int, default=TOP_K)
    sub.add_parser("list", help="列出已索引文件")
    args = ap.parse_args()
    if args.cmd == "index":
        cmd_index(args.directory)
    elif args.cmd == "ask":
        cmd_ask(args.question, args.k)
    elif args.cmd == "search":
        cmd_search(args.question, args.k)
    elif args.cmd == "list":
        cmd_list()


if __name__ == "__main__":
    main()
