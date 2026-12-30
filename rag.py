#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机资料检索 Agent（最小可用版）

用法：
  python rag.py index [目录]     解析并索引目录下的资料（多个目录用 ; 分隔）
  python rag.py ask "问题"       检索 + 小模型带引用作答
  python rag.py search "问题"    只看召回片段，不调用生成模型（最快）
  python rag.py list             列出已索引的文件
  python rag.py lib list         多知识库：list / create / switch / rename / delete
  python rag.py backup|backups|restore   备份 / 列出备份 / 从备份恢复
  python rag.py cache [--clear]  查看或清空回答缓存
  python rag.py images 文件 [输出目录]   导出文档内嵌图片

支持格式：.txt / .md / .docx / .pdf（pypdf）/ .xlsx（openpyxl）/ .xls（xlrd）/ .pptx / .csv / .tsv / .html；txt 自动识别 UTF-8 与 GBK。
依赖：本机 Ollama 已安装 qwen3.5:4b（生成）与 bge-m3（向量）。
配置：同目录 config.json（首次运行自动生成）可改模型、召回数、分块、提示词等；可用 rag.update_config() 或界面“设置”热更新，无需重启。
所有数据都在同目录的 rag.db（SQLite 单文件）里；审计日志在 logs/audit.log。
"""
import argparse
import array
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import mcp_client
from ragcore import backup as _backup
from ragcore import cache as _cache
from ragcore import libraries as _libraries
from ragcore import parsing as _parsing
from ragcore import security as _security
from ragcore import sessions as _sessions
from ragcore import store as _store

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
_DEFAULT_DB_PATH = DB_PATH
CONFIG_PATH = os.environ.get("RAG_CONFIG") or os.path.join(HERE, "config.json")
LOG_DIR = os.path.join(HERE, "logs")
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
    "long_answer_chars": 400,
    "mcp_timeout": 30,
    "audit_log": True,
    "system_prompt": "",
    "agent_system_prompt": "",
    "chat_system_prompt": "",
    "route_mode": "hybrid",
    "route_sim_threshold": 0.52,
    "route_extra_doc_words": "",
    "route_extra_chat_words": "",
    "ignore_patterns": _security.DEFAULT_IGNORE_PATTERNS,
    "audit_max_bytes": 2000000,
    "audit_mask": True,
    "auto_index": True,
    "auto_index_interval": 300,
    "answer_cache": True,
    "answer_cache_ttl": 86400,
    "answer_cache_size": 128,
    "answer_cache_sim": 0.90,
    "cloud_fallback": False,
    "cloud_base_url": "",
    "cloud_api_key": "",
    "cloud_model": "gpt-4o-mini",
    "cloud_mode": "refusal",
    "cloud_timeout": 60,
}
_INT_RANGES = {
    "top_k": (1, 20),
    "chunk_size": (100, 2000),
    "chunk_overlap": (0, 500),
    "num_ctx": (1024, 32768),
    "num_predict": (64, 4096),
    "search_budget_chars": (200, 20000),
    "tool_result_chars": (200, 20000),
    "history_turns": (0, 10),
    "history_budget_chars": (0, 5000),
    "long_answer_chars": (100, 4000),
    "mcp_timeout": (5, 300),
    "audit_max_bytes": (10000, 100000000),
    "auto_index_interval": (30, 86400),
    "answer_cache_ttl": (60, 2592000),
    "answer_cache_size": (8, 1000),
    "cloud_timeout": (5, 300),
}
_FLOAT_RANGES = {"temperature": (0.0, 1.5), "route_sim_threshold": (0.3, 0.9),
                 "answer_cache_sim": (0.0, 0.99)}
_ROUTE_MODES = ("hybrid", "rules", "model")
_CLOUD_MODES = ("refusal", "long", "always")
_STR_KEYS = ("chat_model", "embed_model", "default_dir", "keep_alive", "system_prompt",
             "agent_system_prompt", "chat_system_prompt", "route_mode",
             "route_extra_doc_words", "route_extra_chat_words", "ignore_patterns",
             "cloud_base_url", "cloud_api_key", "cloud_model", "cloud_mode")
_BOOL_KEYS = ("audit_log", "audit_mask", "auto_index", "answer_cache", "cloud_fallback")
_ALLOW_EMPTY = ("ignore_patterns", "cloud_base_url", "cloud_api_key")   # 允许显式留空
_KEEP_ALIVE_RE = re.compile(r"^(-1|0|\d+[smh]?)$")
SUPPORTED_EXT = set(_parsing.SUPPORTED_EXT)


def load_config():
    """读取同目录 config.json（不存在时自动生成一份默认配置）；缺失项用默认值并回写补齐。"""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user = json.load(f)
            if isinstance(user, dict):
                for k, v in user.items():
                    if k in cfg and (v not in (None, "") or k in _ALLOW_EMPTY):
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


BUILTIN_SYSTEM_PROMPT = (
    "你是一个本地资料检索助手。只能依据用户给出的【资料片段】回答，不得使用片段以外的知识。"
    "每个结论后用 [编号] 标注来源，例如 [1][2]。只有所有片段都确实不涉及问题时才回答“资料库中没有找到相关内容”，不要编造；片段里有相关规定或数字就必须提取作答。"
    "回答简洁，使用中文。\n"
    "输出要求（纯文本，不要 Markdown）：\n"
    "1. 只输出普通文本，禁止使用任何 Markdown 记号：不要用 ** 加粗、* 或 - 做列表、# 做标题、` 代码、> 引用、| 做表格。\n"
    "2. 第一句直接给结论，不要用“根据资料片段”这类开场白。\n"
    "3. 需要分条时用「1、」「2、」「3、」开头，每条单独一行。\n"
    "4. 引用编号 [n] 紧跟在对应结论句末，不要单独占一行，也不要重复标注。\n"
    "5. 除用户要求展开外，整段回答控制在 120 字以内。\n"
    "示例：片段写“试用期为 3 个月[1]”，问“试用期多久？”→ 答“试用期为 3 个月[1]。”"
)

BUILTIN_AGENT_SYSTEM_PROMPT = (
    "你是一个本地资料检索助手，可以调用工具。\n"
    "规则：\n"
    "1. 凡是涉及公司制度、流程、规定、资料内容的问题，必须先调用 search_docs 工具检索，再依据返回的片段回答，不要凭记忆直接回答。\n"
    "2. 需要列文件清单时调用 list_files；片段不够完整、需要看整篇或某章节全文时调用 read_file；涉及当前日期、时间、星期或截止期限计算时调用 get_time；涉及员工信息等实时或业务数据时，调用名字以 mcp__ 开头的 MCP 工具。\n"
    "3. 涉及资料的问题只能依据工具返回的内容回答，每个结论后用 [编号] 标注来源（编号用 search_docs 返回的编号），例如 [1][2]；与资料库无关的问题不要标注 [编号]。\n"
    "4. 只有问题涉及资料库、且所有片段都确实不涉及问题时才回答“资料库中没有找到相关内容”，不要编造；片段里只要有相关规定或数字，就必须仔细读完并提取作答，不要轻易说没找到。\n"
    "5. 输出纯文本，不要使用任何 Markdown 记号（不要 ** 加粗、* 或 - 列表、# 标题、` 代码、| 表格）；需要分条时用「1、」「2、」开头，每条单独一行。\n"
    "6. 第一句直接给结论，不要用“根据资料片段”这类开场白；回答简洁，控制在 120 字以内。\n"
    "7. 问候、寒暄、闲聊、常识问答（如日期时间、算术、写作、翻译、解释概念）与资料库无关，直接自然回答即可：不要调用 search_docs，不要提“资料库”“片段”，也不要输出“资料库中没有找到”或引用编号。\n"
    "8. 结合上面的对话历史理解指代（如“那…呢”“刚才说的”）：问之前聊过什么、让你复述或改写上一轮回答时，直接根据历史回答，不要调用工具；需要检索时，把指代替换成历史里的具体对象再调用 search_docs。\n"
    "示例：问“试用期多久？”→ 先调用 search_docs(query=\"试用期\")，再答“试用期为 3 个月[1]。”"
)

BUILTIN_CHAT_SYSTEM_PROMPT = (
    "你是一个运行在用户本机的中文 AI 助手，正在和用户日常对话。直接、自然、简洁地回答，"
    "不要提“资料库”“片段”“引用编号”，也不要输出“资料库中没有找到”之类的话。\n"
    "输出纯文本，不要使用任何 Markdown 记号（不要 ** 加粗、* 或 - 列表、# 标题、` 代码、| 表格）；"
    "需要分条时用「1、」「2、」开头，每条单独一行。\n"
    "涉及日期、时间、星期时以给出的当前本机时间为准；一般回答控制在 150 字以内，用户要求展开时可适当放宽。"
)


def validate_config(user):
    """校验并规范化配置字典，返回 (规范化后的完整配置, 错误列表)。"""
    cfg = dict(DEFAULT_CONFIG)
    errs = []
    if not isinstance(user, dict):
        return cfg, ["配置必须是 JSON 对象"]
    for k, v in user.items():
        if k not in DEFAULT_CONFIG:
            continue
        if v is None:
            continue
        if k in _INT_RANGES:
            try:
                if isinstance(v, bool):
                    raise ValueError
                iv = int(float(str(v).strip()))
            except Exception:
                errs.append("%s 必须是整数" % k)
                continue
            lo, hi = _INT_RANGES[k]
            if not (lo <= iv <= hi):
                errs.append("%s 需在 %d~%d 之间" % (k, lo, hi))
                continue
            cfg[k] = iv
        elif k in _FLOAT_RANGES:
            try:
                if isinstance(v, bool):
                    raise ValueError
                fv = float(str(v).strip())
            except Exception:
                errs.append("%s 必须是数字" % k)
                continue
            lo, hi = _FLOAT_RANGES[k]
            if not (lo <= fv <= hi):
                errs.append("%s 需在 %s~%s 之间" % (k, lo, hi))
                continue
            cfg[k] = fv
        elif k in _BOOL_KEYS:
            if isinstance(v, str):
                cfg[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                cfg[k] = bool(v)
        elif k in _STR_KEYS:
            s = str(v).strip()
            if k in ("system_prompt", "agent_system_prompt", "chat_system_prompt",
                     "route_extra_doc_words", "route_extra_chat_words"):
                cfg[k] = str(v)
            elif k == "ignore_patterns":
                cfg[k] = str(v).strip()
            elif k in _ALLOW_EMPTY:
                cfg[k] = s
            elif k == "route_mode":
                if s.lower() not in _ROUTE_MODES:
                    errs.append("route_mode 只能是 hybrid / rules / model")
                    continue
                cfg[k] = s.lower()
            elif k == "cloud_mode":
                if s.lower() not in _CLOUD_MODES:
                    errs.append("cloud_mode 只能是 refusal / long / always")
                    continue
                cfg[k] = s.lower()
            elif k == "keep_alive":
                if not _KEEP_ALIVE_RE.match(s):
                    errs.append("keep_alive 格式应为 10m / 30s / 2h / 0 / -1")
                    continue
                cfg[k] = s
            else:
                if not s:
                    errs.append("%s 不能为空" % k)
                    continue
                cfg[k] = s
    if cfg["chunk_overlap"] >= cfg["chunk_size"]:
        errs.append("chunk_overlap 必须小于 chunk_size")
    return cfg, errs


def apply_config(cfg):
    """把配置字典应用到模块级常量（供热加载使用）。"""
    global CONFIG, CHAT_MODEL, EMBED_MODEL, CHAT_OPTIONS, CHUNK_SIZE, CHUNK_OVERLAP, TOP_K
    global KEEP_ALIVE, SEARCH_BUDGET_CHARS, TOOL_RESULT_CHARS, HISTORY_TURNS, HISTORY_BUDGET_CHARS
    global LONG_ANSWER_CHARS, MCP_TIMEOUT, AUDIT_LOG, SYSTEM_PROMPT, AGENT_SYSTEM_PROMPT, CHAT_SYSTEM_PROMPT
    global ROUTE_MODE, ROUTE_SIM_THRESHOLD, ROUTE_EXTRA_DOC_WORDS, ROUTE_EXTRA_CHAT_WORDS
    global IGNORE_PATTERNS, AUDIT_MAX_BYTES, AUDIT_MASK
    global AUTO_INDEX, AUTO_INDEX_INTERVAL, ANSWER_CACHE, ANSWER_CACHE_TTL, ANSWER_CACHE_SIZE, ANSWER_CACHE_SIM
    global CLOUD_FALLBACK, CLOUD_BASE_URL, CLOUD_API_KEY, CLOUD_MODEL, CLOUD_MODE, CLOUD_TIMEOUT
    CONFIG = dict(cfg)
    CHAT_MODEL = str(cfg["chat_model"])
    EMBED_MODEL = str(cfg["embed_model"])
    CHAT_OPTIONS = {"num_ctx": int(cfg["num_ctx"]), "num_predict": int(cfg["num_predict"]),
                    "temperature": float(cfg["temperature"])}
    CHUNK_SIZE = int(cfg["chunk_size"])
    CHUNK_OVERLAP = int(cfg["chunk_overlap"])
    TOP_K = int(cfg["top_k"])
    KEEP_ALIVE = str(cfg["keep_alive"])
    SEARCH_BUDGET_CHARS = int(cfg["search_budget_chars"])
    TOOL_RESULT_CHARS = int(cfg["tool_result_chars"])
    HISTORY_TURNS = int(cfg["history_turns"])
    HISTORY_BUDGET_CHARS = int(cfg["history_budget_chars"])
    LONG_ANSWER_CHARS = int(cfg["long_answer_chars"])
    MCP_TIMEOUT = int(cfg["mcp_timeout"])
    AUDIT_LOG = bool(cfg["audit_log"])
    SYSTEM_PROMPT = str(cfg["system_prompt"]) if cfg.get("system_prompt") else BUILTIN_SYSTEM_PROMPT
    AGENT_SYSTEM_PROMPT = (str(cfg["agent_system_prompt"]) if cfg.get("agent_system_prompt")
                           else BUILTIN_AGENT_SYSTEM_PROMPT)
    CHAT_SYSTEM_PROMPT = (str(cfg["chat_system_prompt"]) if cfg.get("chat_system_prompt")
                          else BUILTIN_CHAT_SYSTEM_PROMPT)
    ROUTE_MODE = str(cfg.get("route_mode") or "hybrid").lower()
    ROUTE_SIM_THRESHOLD = float(cfg.get("route_sim_threshold", 0.52))
    ROUTE_EXTRA_DOC_WORDS = str(cfg.get("route_extra_doc_words") or "")
    ROUTE_EXTRA_CHAT_WORDS = str(cfg.get("route_extra_chat_words") or "")
    IGNORE_PATTERNS = _security.parse_patterns(cfg.get("ignore_patterns", _security.DEFAULT_IGNORE_PATTERNS))
    AUDIT_MAX_BYTES = int(cfg.get("audit_max_bytes", 2000000))
    AUDIT_MASK = bool(cfg.get("audit_mask", True))
    AUTO_INDEX = bool(cfg.get("auto_index", True))
    AUTO_INDEX_INTERVAL = int(cfg.get("auto_index_interval", 300))
    ANSWER_CACHE = bool(cfg.get("answer_cache", True))
    ANSWER_CACHE_TTL = int(cfg.get("answer_cache_ttl", 86400))
    ANSWER_CACHE_SIZE = int(cfg.get("answer_cache_size", 128))
    ANSWER_CACHE_SIM = float(cfg.get("answer_cache_sim", 0.90))
    CLOUD_FALLBACK = bool(cfg.get("cloud_fallback", False))
    CLOUD_BASE_URL = str(cfg.get("cloud_base_url") or "").strip()
    CLOUD_API_KEY = str(cfg.get("cloud_api_key") or "").strip()
    CLOUD_MODEL = str(cfg.get("cloud_model") or "gpt-4o-mini").strip()
    CLOUD_MODE = str(cfg.get("cloud_mode") or "refusal").lower()
    CLOUD_TIMEOUT = int(cfg.get("cloud_timeout", 60))
    _QV_CACHE.clear()
    del _QV_CACHE_ORDER[:]


def update_config(patch):
    """更新 config.json 并立即热加载生效。返回 (ok, 配置字典 或 错误信息)。"""
    if not isinstance(patch, dict):
        return False, "参数必须是 JSON 对象"
    cur = dict(CONFIG)
    for k, v in patch.items():
        if k not in DEFAULT_CONFIG:
            return False, "未知配置项：%s" % k
        cur[k] = v
    cfg, errs = validate_config(cur)
    if errs:
        return False, "；".join(errs)
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写入 config.json 失败：%s" % e
    apply_config(cfg)
    return True, cfg


OLLAMA = "http://localhost:11434"
EMBED_BATCH = 16
_QV_CACHE = {}          # 查询向量缓存：key=(embed_model, query) -> 向量
_QV_CACHE_ORDER = []
apply_config(load_config())


def _init_library():
    """启动时按 libraries.json 的 active 选择知识库（默认库为 rag.db；RAG_DB 环境变量优先）。"""
    global DB_PATH
    if os.environ.get("RAG_DB"):
        return
    try:
        reg = _libraries.load_registry(HERE, _DEFAULT_DB_PATH)
        act = reg.get("active") or _libraries.DEFAULT_ID
        if act and act != _libraries.DEFAULT_ID:
            it = _libraries.find_item(reg, act, _DEFAULT_DB_PATH)
            if it:
                p = _libraries.library_path(HERE, it, _DEFAULT_DB_PATH)
                if os.path.isfile(p):
                    DB_PATH = p
    except Exception:
        pass


_init_library()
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
    except urllib.error.URLError as e:
        raise RuntimeError("无法连接 Ollama（%s）：请确认 Ollama 服务已启动。%s" % (OLLAMA, getattr(e, "reason", e)))


_ollama_cache = {"t": 0.0, "v": None}


def ollama_status(force=False):
    """检测 Ollama 是否可用、所需模型是否已拉取（结果缓存 10 秒）。"""
    now = time.time()
    cached = _ollama_cache.get("v")
    if not force and cached and now - _ollama_cache.get("t", 0) < 10:
        return cached
    try:
        with _opener.open(OLLAMA + "/api/tags", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m.get("name") or "" for m in (data.get("models") or [])]

        def has(name):
            for n in models:
                if n == name or n.startswith(name + ":") or name.startswith(n + ":"):
                    return True
            return False

        missing = [m for m in (CHAT_MODEL, EMBED_MODEL) if not has(m)]
        v = {"ok": True, "url": OLLAMA, "models": models, "missing": missing, "error": ""}
    except Exception as e:
        v = {"ok": False, "url": OLLAMA, "models": [], "missing": [CHAT_MODEL, EMBED_MODEL],
             "error": "无法连接 Ollama（%s）：请先启动 Ollama 服务。%s" % (OLLAMA, getattr(e, "reason", e))}
    _ollama_cache.update(t=now, v=v)
    return v


class IndexCancelled(Exception):
    """索引任务被用户取消。"""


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


def embed(texts, keep_alive="10m", evict_chat=False, progress=None, cancel=None):
    """批量向量化。evict_chat=True 时先卸载生成模型（索引阶段），避免两个模型同时占显存。
    progress(done, total) 用于回报进度；cancel 为 threading.Event 时可中途取消（抛 IndexCancelled）。"""
    out = []
    with _ollama_lock:
        if evict_chat:
            unload_if_loaded(CHAT_MODEL)
        for i in range(0, len(texts), EMBED_BATCH):
            if cancel is not None and cancel.is_set():
                raise IndexCancelled()
            batch = texts[i:i + EMBED_BATCH]
            r = None
            for attempt in range(3):
                try:
                    r = post("/api/embed", {"model": EMBED_MODEL, "input": batch, "keep_alive": keep_alive}, timeout=180)
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(1.5 * (attempt + 1))
            embs = r.get("embeddings")
            if not embs or len(embs) != len(batch):
                raise RuntimeError("embedding 返回异常: " + str(r)[:200])
            out.extend(embs)
            done = min(i + EMBED_BATCH, len(texts))
            if progress is not None:
                try:
                    progress(done, len(texts))
                except Exception:
                    pass
            else:
                print("  向量化 %d/%d" % (done, len(texts)), flush=True)
    return out


# ---------- 解析（实现见 ragcore/parsing.py，这里保留兼容门面） ----------

_parse_error = ""


def read_text(path):
    """解析文件为纯文本；失败返回 None，原因写入 _parse_error。"""
    global _parse_error
    text = _parsing.read_text(path)
    _parse_error = _parsing.parse_error
    return text


split_sections = _parsing.split_sections
sha1_file = _parsing.sha1_file
rows_to_text = _parsing.rows_to_text
clean_pdf_pages = _parsing.clean_pdf_pages
plain_heading = _parsing.plain_heading


def extract_images(path, out_dir=None):
    """导出文档内嵌图片（docx/pptx/xlsx/pdf）到 extracted_images/<文件名>/，返回保存路径列表。"""
    p = os.path.abspath(str(path or "").strip().strip('"'))
    if not os.path.isfile(p):
        return []
    if not out_dir:
        stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", os.path.splitext(os.path.basename(p))[0])[:60] or "doc"
        out_dir = os.path.join(HERE, "extracted_images", stem)
    return _parsing.extract_images(p, out_dir)


def chunk_body(body, size=None, overlap=None):
    """按段落切块（默认参数取运行时配置，支持配置快照显式传入）。"""
    return _parsing.chunk_body(body, CHUNK_SIZE if size is None else size,
                               CHUNK_OVERLAP if overlap is None else overlap)


def is_ignored(name):
    """文件名是否命中敏感文件忽略规则（config.ignore_patterns）。"""
    return _security.is_ignored(name, IGNORE_PATTERNS)


# ---------- 存储（实现见 ragcore/store.py） ----------

def connect():
    return _store.connect(DB_PATH)


def parse_dirs(directory):
    return _store.parse_dirs(directory)


def set_meta(con, directory):
    return _store.set_meta(con, directory)


def db_info():
    return _store.db_info(DB_PATH)


def load_chunks(con):
    return _store.load_chunks(con)


def pending_changes(info=None, detail=False):
    """对比索引库与磁盘：返回新增 / 修改 / 删除的文件数量（只看 mtime 与文件清单，很快）。
    detail=True 时额外返回 added_paths / modified_paths / removed_paths 列表。"""
    empty = {"added": 0, "modified": 0, "removed": 0, "total": 0}
    if detail:
        empty.update({"added_paths": [], "modified_paths": [], "removed_paths": []})
    try:
        info = info or db_info()
        dirs = info.get("dirs") or []
        if not dirs:
            return empty
        con = connect()
        stored = {p: (m, s) for p, m, s in con.execute("SELECT path, mtime, COALESCE(size, 0) FROM docs")}
        disk = set()
        for d in dirs:
            if not os.path.isdir(d):
                continue
            for root, sub, names in os.walk(d):
                sub[:] = [x for x in sub if not x.startswith(".") and x not in ("__pycache__", "node_modules")]
                for n in names:
                    if os.path.splitext(n)[1].lower() in SUPPORTED_EXT and not is_ignored(n):
                        disk.add(os.path.join(root, n))
        added = [p for p in disk if p not in stored]
        removed = [p for p in stored if p not in disk]
        modified = []
        for p in disk & set(stored):
            try:
                st = os.stat(p)
                old_m, old_s = stored[p]
                if abs(st.st_mtime - (old_m or 0)) > 1 or (old_s and st.st_size != old_s):
                    modified.append(p)
            except OSError:
                continue
        res = {"added": len(added), "modified": len(modified), "removed": len(removed),
               "total": len(added) + len(modified) + len(removed)}
        if detail:
            res.update({"added_paths": sorted(added), "modified_paths": sorted(modified),
                        "removed_paths": sorted(removed)})
        return res
    except Exception:
        return empty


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


def audit(event, **fields):
    """追加一条 JSONL 审计日志到 logs/audit.log（受 config.audit_log 控制；
    超过 audit_max_bytes 自动轮转为 audit.log.1；audit_mask=True 时对问题/消息里的手机号、身份证、token 脱敏）。"""
    _security.audit_write(LOG_DIR, event, fields, enabled=AUDIT_LOG, mask=AUDIT_MASK, max_bytes=AUDIT_MAX_BYTES)


# ---------- 命令 ----------

def index_dir(directory, progress=None, cancel=None, log=print):
    """索引目录（可多目录），支持进度回调与取消。
    progress(stage, done, total, message)；cancel 为 threading.Event（可选）。
    返回 {"ok", "added", "removed", "skipped", "files", "chunks", "cancelled", "error"}。"""
    def say(msg):
        if log:
            try:
                log(msg)
            except Exception:
                pass

    def report(stage, done, total, message):
        if progress:
            try:
                progress(stage, done, total, message)
            except Exception:
                pass

    dirs = parse_dirs(directory)
    result = {"ok": False, "added": 0, "removed": 0, "skipped": [], "files": 0, "chunks": 0,
              "cancelled": False, "error": ""}
    if not dirs:
        result["error"] = "没有指定索引目录"
        return result
    for d in dirs:
        if not os.path.isdir(d):
            result["error"] = "目录不存在: " + d
            return result
    if cancel is not None and cancel.is_set():
        result["cancelled"] = True
        return result
    # 配置快照：任务启动后即使用户在设置面板改分块参数，本任务全程仍用启动时的值（避免同一批文档被两套参数切块）
    snap_size, snap_overlap = CHUNK_SIZE, CHUNK_OVERLAP

    report("scan", 0, 1, "扫描文件…")
    con = connect()
    files = []
    for directory in dirs:
        for root, sub, names in os.walk(directory):
            sub[:] = sorted(d for d in sub if not d.startswith(".") and d not in ("__pycache__", "node_modules"))
            for n in sorted(names):
                if os.path.splitext(n)[1].lower() in SUPPORTED_EXT and not is_ignored(n):
                    files.append(os.path.join(root, n))
    files = sorted(set(files))

    existing = {p: (did, sha, mt, sz)
                for p, did, sha, mt, sz in con.execute(
                    "SELECT path, id, sha, mtime, COALESCE(size, 0) FROM docs")}
    seen, todo = set(), []
    for i, f in enumerate(files, 1):
        if cancel is not None and cancel.is_set():
            con.close()
            result["cancelled"] = True
            return result
        report("scan", i, len(files), "检查文件 %d/%d" % (i, len(files)))
        seen.add(f)
        try:
            st = os.stat(f)
            mtime, size = st.st_mtime, st.st_size
        except OSError:
            continue
        old = existing.get(f)
        # 快速路径：mtime 与 size 都没变（且旧记录有 size）→ 不读文件、不算 SHA1，直接跳过
        if old and old[1] and old[3] and abs(mtime - (old[2] or 0)) <= 1 and size == old[3]:
            continue
        sha = sha1_file(f)
        if old and old[1] == sha:
            # 内容未变（只是时间戳/大小记录缺失或变动）：补记 mtime/size，后续扫描即可走快速路径
            con.execute("UPDATE docs SET mtime=?, size=? WHERE id=?", (mtime, size, old[0]))
            continue
        todo.append((f, sha, mtime, size))
    for p in [p for p in existing if p not in seen]:
        did = existing[p][0]
        _store.remove_doc(con, did)
        result["removed"] += 1
        say("移除: " + rel(p))
    if not todo:
        set_meta(con, dirs)
        con.commit()
        report("done", 1, 1, "索引已是最新")
        say("索引已是最新，无需更新。")
        result.update(ok=True, files=len(files),
                      chunks=con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        return result

    items, parsed = [], {}
    for i, (f, sha, mtime, size) in enumerate(todo, 1):
        if cancel is not None and cancel.is_set():
            con.rollback()
            result["cancelled"] = True
            return result
        report("parse", i, len(todo), "解析 %d/%d：%s" % (i, len(todo), os.path.basename(f)))
        text = read_text(f)
        if text is None:
            result["skipped"].append("%s（%s）" % (rel(f), _parse_error or "无法解析"))
            say("跳过（%s）: %s" % (_parse_error or "无法解析", rel(f)))
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        n = 0
        for heading, body in split_sections(text):
            for c in chunk_body(body, snap_size, snap_overlap):
                items.append((f, sha, heading, c))
                n += 1
        parsed[f] = (sha, n, mtime, size)
        say("解析 %s: %d 个片段" % (rel(f), n))
    if not items:
        set_meta(con, dirs)
        con.commit()
        clear_cache()
        report("done", 1, 1, "没有可索引的内容")
        say("没有可索引的内容。")
        result.update(ok=True, files=len(files),
                      chunks=con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        return result

    say("开始向量化 %d 个片段（%s，首次加载约 8 秒）..." % (len(items), EMBED_MODEL))
    report("embed", 0, len(items), "向量化 0/%d" % len(items))
    t0 = time.time()
    try:
        with _ollama_lock:
            vecs = embed([it[3] for it in items], evict_chat=True, cancel=cancel,
                         progress=lambda d, t: report("embed", d, t, "向量化 %d/%d" % (d, t)))
            unload(EMBED_MODEL)
    except IndexCancelled:
        try:
            con.rollback()   # 回滚未提交的删除，释放写锁
            con.close()
        except Exception:
            pass
        say("已取消索引（知识库未改动）")
        result["cancelled"] = True
        return result
    say("向量化完成，用时 %.1fs，卸载 %s 释放显存" % (time.time() - t0, EMBED_MODEL))

    for f, (sha, n, mtime, size) in parsed.items():
        row = con.execute("SELECT id FROM docs WHERE path=?", (f,)).fetchone()
        if row:
            did = row[0]
            con.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            con.execute("UPDATE docs SET mtime=?, sha=?, chunk_count=?, size=? WHERE id=?",
                        (mtime, sha, n, size, did))
        else:
            cur = con.execute("INSERT INTO docs(path, mtime, sha, chunk_count, size) VALUES(?,?,?,?,?)",
                              (f, mtime, sha, n, size))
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
    clear_cache()
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    report("done", 1, 1, "索引完成：%d 个文件，共 %d 个片段" % (len(parsed), total))
    say("索引完成：%d 个文件，共 %d 个片段，库文件 %s" % (len(parsed), total, rel(DB_PATH)))
    result.update(ok=True, added=len(parsed), files=len(parsed), chunks=total)
    return result


def cmd_index(directory):
    res = index_dir(directory)
    if res.get("error"):
        sys.exit(res["error"])
    if res.get("cancelled"):
        sys.exit("索引已取消")


def cmd_list():
    con = connect()
    rows = con.execute("SELECT path, chunk_count, mtime FROM docs ORDER BY path").fetchall()
    if not rows:
        print("索引为空，先运行: python rag.py index")
        return
    print("共 %d 个文件：" % len(rows))
    for p, n, m in rows:
        print("  %s  (%d 片段, 修改于 %s)" % (rel(p), n, time.strftime("%Y-%m-%d %H:%M", time.localtime(m))))


def cmd_pending():
    """对比磁盘与索引库，列出待索引的新增 / 修改 / 删除文件。"""
    info = db_info()
    res = pending_changes(info, detail=True)
    print("索引目录：%s" % (info["dir"] or "（未记录）"))
    print("已索引 %d 个文件、%d 个片段；待处理变化 %d 项。" % (len(info["docs"]), info["chunks"], res["total"]))
    if not res["total"]:
        print("索引已是最新，无需重建。")
        return
    for key, label in (("added_paths", "新增"), ("modified_paths", "修改"), ("removed_paths", "已删除")):
        paths = res.get(key) or []
        if paths:
            print("\n%s（%d）：" % (label, len(paths)))
            for p in paths[:50]:
                print("  - " + rel(p))
            if len(paths) > 50:
                print("  … 其余 %d 个未显示" % (len(paths) - 50))
    print("\n运行 python rag.py index \"%s\" 可增量更新索引。" % (info["dir"] or "目录"))


def cmd_remove(path):
    res = remove_doc(path)
    if not res.get("ok"):
        sys.exit(res.get("error") or "移除失败")
    print("已从知识库移除：%s（磁盘文件未删除）" % rel(res["path"]))


def cmd_reindex(path):
    res = reindex_file(path)
    if not res.get("ok"):
        sys.exit(res.get("error") or "重索引失败")
    print("已重新索引：%s（%d 个片段）" % (rel(res["path"]), res["chunks"]))


def cmd_doctor():
    """体检：配置文件、索引、待处理变化、Ollama 与模型、MCP 工具、审计日志。"""
    print("=== 本机资料检索 Agent 体检 ===")
    print("程序目录：%s" % HERE)
    print("配置文件：%s（%s）" % (CONFIG_PATH, "存在" if os.path.exists(CONFIG_PATH) else "不存在，使用默认值"))
    print("数据库  ：%s（%s）" % (DB_PATH, "存在" if os.path.exists(DB_PATH) else "不存在"))
    print("模型配置：生成=%s  向量=%s  top_k=%d  num_ctx=%d  keep_alive=%s" % (
        CHAT_MODEL, EMBED_MODEL, TOP_K, CHAT_OPTIONS.get("num_ctx", 0), KEEP_ALIVE))
    print("可用内存：约 %.0f MB（低于 %d MB 时查询向量化会先卸载生成模型再加载向量模型）" % (
        _available_phys_mb(), _EMBED_NEED_FREE_MB))
    info = db_info()
    print("索引目录：%s" % (info["dir"] or "（未记录）"))
    print("索引概况：%d 个文件、%d 个片段，最近索引 %s" % (
        len(info["docs"]), info["chunks"], info["indexed_at"] or "（未知）"))
    if not info["docs"]:
        print("  [警告] 索引为空：请先运行 python rag.py index \"资料目录\" 或在界面点“重建索引”")
    else:
        pend = pending_changes(info)
        if pend["total"]:
            print("  [提示] 资料有变化：新增 %d、修改 %d、删除 %d（运行 python rag.py pending 查看，或重建索引）"
                  % (pend["added"], pend["modified"], pend["removed"]))
        else:
            print("  [正常] 索引与磁盘一致")
    st = ollama_status(force=True)
    if st["ok"]:
        print("Ollama  ：可用（%s），已安装模型 %d 个" % (st["url"], len(st["models"])))
        if st["missing"]:
            print("  [警告] 缺少模型：%s（请执行 ollama pull 模型名）" % ", ".join(st["missing"]))
        else:
            print("  [正常] 所需模型均已安装：%s、%s" % (CHAT_MODEL, EMBED_MODEL))
    else:
        print("Ollama  ：[警告] %s" % st["error"])
    try:
        mcp = get_mcp()
        specs = mcp.tool_specs()
        print("MCP 工具：%d 个（%s）" % (len(specs), "、".join(
            s["function"]["name"] for s in specs[:8]) + ("…" if len(specs) > 8 else "")))
        for err in (mcp.errors or [])[:5]:
            print("  [警告] " + str(err))
    except Exception as e:
        print("MCP 工具：[警告] 初始化失败：%s" % e)
    print("本地工具：%s" % "、".join(t["function"]["name"] for t in LOCAL_TOOLS))
    print("审计日志：%s（%s）" % (os.path.join(LOG_DIR, "audit.log"),
                              "已开启" if AUDIT_LOG else "已关闭（config.json 中 audit_log）"))


def cosine(a, b):
    if hasattr(math, "sumprod"):
        dot = math.sumprod(a, b)
        na = math.sqrt(math.sumprod(a, a))
        nb = math.sqrt(math.sumprod(b, b))
    else:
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


def kw_score(query, heading, text):
    """关键词得分：查询词覆盖率，标题命中与含数字关键词命中各加权 0.5。"""
    qt = tokenize(query)
    if not qt:
        return 0.0
    tt = tokenize(text)
    ht = tokenize(heading or "")
    qnum = {t for t in qt if any(ch.isdigit() for ch in t)}   # 含数字的词（金额/比例/天数/时限）
    return (len(qt & tt) + 0.5 * len(qt & ht) + 0.5 * len(qnum & tt)) / len(qt)


_EMBED_NEED_FREE_MB = 2500   # 可用内存低于该值时，向量化前先卸载生成模型（避免两个模型同时驻留 OOM）


def _available_phys_mb():
    """当前可用物理内存（MB）。获取失败返回 0（按内存紧张处理，走保守路径）。"""
    try:
        if os.name == "nt":
            import ctypes

            class _MEMSTAT(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = _MEMSTAT()
            st.dwLength = ctypes.sizeof(st)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return float(st.ullAvailPhys) / (1024.0 * 1024.0)
        else:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for ln in f:
                    if ln.startswith("MemAvailable:"):
                        return float(ln.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def _embed_query(query):
    """查询向量化（带 LRU 缓存）：同一问题在分流判断与正式检索之间只向量化一次。
    可用内存充足时允许生成模型与向量模型共存（快）；内存紧张时先卸载生成模型再向量化（稳）。"""
    key = (EMBED_MODEL, query)
    v = _QV_CACHE.get(key)
    if v is None:
        low_mem = _available_phys_mb() < _EMBED_NEED_FREE_MB
        try:
            v = embed([query], keep_alive="1m", evict_chat=low_mem, progress=lambda d, t: None)[0]
        except Exception:
            if low_mem:
                raise
            # 共存失败（Ollama 报内存不足等）：退回“先卸载生成模型再向量化”的保守路径重试一次
            v = embed([query], keep_alive="1m", evict_chat=True, progress=lambda d, t: None)[0]
        _QV_CACHE[key] = v
        _QV_CACHE_ORDER.append(key)
        while len(_QV_CACHE_ORDER) > 64:
            _QV_CACHE.pop(_QV_CACHE_ORDER.pop(0), None)
    return v


# ---------- 内存索引缓存（向量 + 词项倒排） ----------
# 每次提问不再从 SQLite 全量加载并重新分词：首次加载时预计算每段的词项集合、向量模长与
# token -> 片段下标 的倒排表；索引内容签名变化（重建 / 重索引 / 删除）后自动失效。

_CHUNK_CACHE = {"sig": None, "chunks": [], "inv": {}, "mat": None, "dim": 0, "idmap": {}, "fts": False}
_CHUNK_CACHE_LOCK = threading.Lock()


def clear_cache():
    """清空片段 / 倒排 / 向量矩阵缓存（索引、单文件重索引、删除或切换知识库后调用）。"""
    with _CHUNK_CACHE_LOCK:
        _CHUNK_CACHE.update(sig=None, chunks=[], inv={}, mat=None, dim=0, idmap={}, fts=False)


def _fts_tokens(text):
    return " ".join(sorted(tokenize(text)))


def _ensure_fts(con, sig):
    """确保 FTS5 表与当前片段一致（签名变化时整体重建）。返回是否可用。"""
    if not _store.has_fts(con):
        return False
    sig_s = "|".join(str(x) for x in sig)
    if _store.get_meta(con, "fts_sig", "") == sig_s:
        try:
            cnt = con.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
            total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            if cnt == total:
                return True
        except Exception:
            pass
    rows = con.execute("SELECT c.id, c.heading, c.text FROM chunks c").fetchall()
    ok = _store.rebuild_fts(con, [(cid, _fts_tokens((h or "") + "\n" + t)) for cid, h, t in rows])
    if ok:
        _store.set_meta_kv(con, "fts_sig", sig_s)
        con.commit()
    return bool(ok)


def _cached_index(con):
    """返回 (chunks, inv)。chunks 每项带 _norm / _off（在扁平向量矩阵中的偏移）预计算字段。
    FTS5 可用时关键词候选走全文索引（不建内存倒排，省内存）；不可用时退回 token -> 下标 倒排表。"""
    sig = _store.chunks_sig(DB_PATH, con)
    with _CHUNK_CACHE_LOCK:
        if _CHUNK_CACHE["sig"] == sig and _CHUNK_CACHE["chunks"]:
            return _CHUNK_CACHE["chunks"], _CHUNK_CACHE["inv"]
    chunks = load_chunks(con)
    inv = {}
    mat = array.array("f")
    idmap = {}
    use_sp = hasattr(math, "sumprod")
    fts = _ensure_fts(con, sig)
    for i, c in enumerate(chunks):
        v = c["vec"]
        c["_off"] = len(mat)
        mat.extend(v)
        c["_norm"] = math.sqrt(math.sumprod(v, v) if use_sp else sum(x * x for x in v))
        idmap[c["id"]] = i
        if not fts:
            for t in tokenize(c["heading"] + "\n" + c["text"]):
                inv.setdefault(t, []).append(i)
    with _CHUNK_CACHE_LOCK:
        _CHUNK_CACHE.update(sig=sig, chunks=chunks, inv=inv, mat=mat,
                            dim=len(chunks[0]["vec"]) if chunks else 0, idmap=idmap, fts=fts)
    return chunks, inv


def _public_chunk(c):
    return {k: v for k, v in c.items() if not k.startswith("_")}


def _fts_match_expr(qt):
    """把查询词项转成 FTS5 MATCH 表达式（每个词项加引号，OR 连接）。"""
    parts = []
    for t in sorted(qt):
        t2 = str(t).replace('"', '""')
        if t2:
            parts.append('"%s"' % t2)
    return " OR ".join(parts)


def _vec_scores(qv, chunks, mat, dim, idxs):
    """计算 idxs 中各片段与查询向量的余弦相似度，返回 {下标: 分数}。
    向量存于一个扁平 array，逐段 memoryview 切片用 math.sumprod 点积，避免为每段建临时数组。"""
    out = {}
    use_sp = hasattr(math, "sumprod")
    qn = math.sqrt(math.sumprod(qv, qv) if use_sp else sum(x * x for x in qv))
    if not qn or not dim or mat is None:
        return {i: 0.0 for i in idxs}
    mv = memoryview(mat)
    for i in idxs:
        c = chunks[i]
        norm = c["_norm"]
        if not norm:
            out[i] = 0.0
            continue
        off = c["_off"]
        seg = mv[off:off + dim]
        dot = math.sumprod(qv, seg) if use_sp else sum(x * y for x, y in zip(qv, seg))
        out[i] = dot / (qn * norm)
    return out


def retrieve(query, k=None, scope=None):
    k = TOP_K if k is None else k
    con = connect()
    try:
        chunks, inv = _cached_index(con)
        if scope:
            s = str(scope).strip().lower()
            idxs = [i for i, c in enumerate(chunks) if s in c["path"].lower()]
        else:
            idxs = list(range(len(chunks)))
        if not idxs:
            if scope:
                return []
            raise RuntimeError("索引为空，请先索引资料（python rag.py index 目录 或界面点“重建索引”）")
        qv = array.array("f", _embed_query(query))
        qt = tokenize(query)
        qnum = {t for t in qt if any(ch.isdigit() for ch in t)}
        fts = bool(_CHUNK_CACHE.get("fts"))
        idmap = _CHUNK_CACHE.get("idmap") or {}
        cand = set()
        if fts and qt:
            ids = _store.fts_search(con, _fts_match_expr(qt), limit=max(4000, len(chunks)))
            if ids is None:
                fts = False
            else:
                cand = {idmap[cid] for cid in ids if cid in idmap}
        if not fts:
            for t in qt:
                cand.update(inv.get(t, ()))
    finally:
        con.close()
    mat = _CHUNK_CACHE.get("mat")
    dim = _CHUNK_CACHE.get("dim") or 0
    vs = _vec_scores(qv, chunks, mat, dim, idxs)
    ks = {}
    for i in idxs:
        c = chunks[i]
        if qt and i in cand:
            toks = c.get("_toks")
            if toks is None:
                toks = tokenize(c["heading"] + "\n" + c["text"])
                c["_toks"] = toks
                c["_htoks"] = tokenize(c["heading"] or "")
            htoks = c.get("_htoks") or set()
            ks[i] = (len(qt & toks) + 0.5 * len(qt & htoks) + 0.5 * len(qnum & toks)) / len(qt)
        else:
            ks[i] = 0.0
    by_vec = sorted(idxs, key=lambda i: (-vs[i], i))
    by_kw = sorted(idxs, key=lambda i: (-ks[i], -vs[i], i))
    rrf = {}
    for r, i in enumerate(by_vec):
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (60 + r + 1)
    for r, i in enumerate(by_kw):
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (60 + r + 1)
    top = sorted(rrf, key=lambda i: -rrf[i])[:k]
    out = []
    for i in top:
        c = _public_chunk(chunks[i])
        c["vec_score"] = vs[i]
        c["kw_score"] = ks[i]
        c["rrf"] = rrf[i]
        out.append(c)
    return out


# ---------- 单文件维护：删除 / 重索引 ----------

def list_docs():
    """列出已索引文件（供界面“文件”面板使用）。"""
    con = connect()
    try:
        rows = con.execute("SELECT path, chunk_count, mtime, COALESCE(size, 0) FROM docs ORDER BY path").fetchall()
    finally:
        con.close()
    return [{"path": p, "file": rel(p), "chunks": n or 0, "mtime": m or 0, "size": s or 0}
            for p, n, m, s in rows]


def remove_doc(path):
    """从知识库移除一个已索引文件（只删索引，不删磁盘文件）。返回 {ok, path} 或 {ok:False, error}。"""
    con = connect()
    try:
        hit = _store.find_doc(con, path)
        if not hit:
            return {"ok": False, "error": "知识库里没有找到该文件：%s" % path}
        did, p = hit
        _store.remove_doc(con, did)
        con.execute("INSERT INTO meta(key, value) VALUES('indexed_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (time.strftime("%Y-%m-%d %H:%M:%S"),))
        con.commit()
    finally:
        con.close()
    clear_cache()
    audit("doc_remove", path=rel(p))
    return {"ok": True, "path": p}


def reindex_file(path, progress=None):
    """重新解析并向量化单个文件，替换它在知识库中的片段（文件可以是新文件）。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return {"ok": False, "error": "缺少文件路径"}
    f = os.path.abspath(raw)
    if not os.path.isfile(f):
        return {"ok": False, "error": "文件不存在：%s" % f}
    if os.path.splitext(f)[1].lower() not in SUPPORTED_EXT:
        return {"ok": False, "error": "不支持的文件类型：%s" % os.path.splitext(f)[1]}
    if is_ignored(f):
        return {"ok": False, "error": "该文件命中敏感文件忽略规则（config.ignore_patterns），不索引"}
    text = read_text(f)
    if text is None:
        return {"ok": False, "error": _parse_error or "无法解析"}
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    snap_size, snap_overlap = CHUNK_SIZE, CHUNK_OVERLAP   # 配置快照
    items = []
    for heading, body in split_sections(text):
        for c in chunk_body(body, snap_size, snap_overlap):
            items.append((heading, c))
    if not items:
        return {"ok": False, "error": "没有可索引的内容"}
    with _ollama_lock:
        vecs = embed([t for _, t in items], evict_chat=True, progress=progress)
        unload(EMBED_MODEL)
    sha = sha1_file(f)
    st = os.stat(f)
    con = connect()
    try:
        row = con.execute("SELECT id FROM docs WHERE path=?", (f,)).fetchone()
        if row:
            did = row[0]
            con.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            con.execute("UPDATE docs SET mtime=?, sha=?, chunk_count=?, size=? WHERE id=?",
                        (st.st_mtime, sha, len(items), st.st_size, did))
        else:
            cur = con.execute("INSERT INTO docs(path, mtime, sha, chunk_count, size) VALUES(?,?,?,?,?)",
                              (f, st.st_mtime, sha, len(items), st.st_size))
            did = cur.lastrowid
        for seq, ((heading, text), vec) in enumerate(zip(items, vecs)):
            con.execute("INSERT INTO chunks(doc_id, seq, heading, text, vec) VALUES(?,?,?,?,?)",
                        (did, seq, heading, text, array.array("f", vec).tobytes()))
        con.execute("INSERT INTO meta(key, value) VALUES('indexed_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (time.strftime("%Y-%m-%d %H:%M:%S"),))
        con.commit()
    finally:
        con.close()
    clear_cache()
    audit("doc_reindex", path=rel(f), chunks=len(items))
    return {"ok": True, "path": f, "chunks": len(items)}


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


_PRONOUN_RE = re.compile(r"^(那|那么|这|它|他|她|这个|那个|这些|那些|上述|前面|上面|刚才|刚刚)"
                         r"|它|这个|那个|上述|这种|那种")
_LONG_RE = re.compile(r"展开|详细|具体(说|讲|说明)|分步骤|逐步|对比|比较(一下|两者|区别)?|全面|逐一|举例|细说|多说")


def rewrite_query(question, history):
    """把依赖上下文的追问改写成可独立检索的查询：在问题后补上上一轮用户问题。"""
    q = str(question or "").strip()
    if not q or not history:
        return q
    last_user = ""
    for m in reversed(history):
        if isinstance(m, dict) and m.get("role") == "user" and str(m.get("content") or "").strip():
            last_user = str(m["content"]).strip()
            break
    if not last_user:
        return q
    need = (bool(_FOLLOWUP_RE.search(q)) or bool(_PRONOUN_RE.search(q))
            or (len(q) <= 8 and q.endswith(("呢", "呢？", "呢?"))))
    if not need:
        return q
    return (q + " " + last_user[:80]).strip()


def _scope_ok(scope, query):
    """scope 只有在查询文本里确实出现时才生效，避免小模型凭空限定到无关目录导致漏召回。"""
    s = str(scope or "").strip().lower()
    return bool(s) and s in str(query or "").lower()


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


def cmd_search(query, k=None):
    t0 = time.time()
    try:
        top = retrieve(query, k)
    except RuntimeError as e:
        print(str(e))
        return
    print("召回 %d 个片段（%.1fs）：" % (len(top), time.time() - t0))
    for i, c in enumerate(top, 1):
        print("\n[%d] %s | %s | 片段#%d" % (i, rel(c["path"]), c["heading"] or "正文", c["seq"]))
        print("    向量=%.3f 关键词=%.2f" % (c["vec_score"], c["kw_score"]))
        preview = c["text"][:120].replace("\n", " ")
        print("    " + preview + ("..." if len(c["text"]) > 120 else ""))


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


def build_messages(question, top, long_answer=False, strict=False, no_evidence=False):
    parts = []
    for i, c in enumerate(top, 1):
        parts.append("[%d] 文件：%s｜章节：%s\n%s" % (i, rel(c["path"]), c["heading"] or "正文", c["text"]))
    user = "【资料片段】\n" + "\n\n".join(parts) + "\n\n【问题】" + question
    sys_prompt = SYSTEM_PROMPT + "\n" + _now_context()
    if long_answer:
        sys_prompt += "\n6. 用户明确要求展开说明，可以放宽到 %d 字以内，按「1、」「2、」分条逐项说明。" % LONG_ANSWER_CHARS
    if strict:
        sys_prompt += ("\n7. 注意：上面的【资料片段】中已经包含与问题直接相关的规定或数字，请逐条仔细阅读每个片段，"
                       "直接提取原文作答并标注 [编号]；不要回答“没有找到/未找到”。")
    if no_evidence:
        sys_prompt += ("\n7. 注意：【资料片段】中可能没有与问题直接相关的规定或数字。请逐条核对每个片段："
                       "如果确实没有任何片段提及该问题，只回答“资料库中没有找到相关内容”，不要用常识或猜测作答；"
                       "如果片段里确实有相关规定或数字，请提取作答并标注 [编号]。")
    return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]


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
    if not top:
        return answer, 0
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


LOCAL_TOOLS = [
    {"type": "function", "function": {
        "name": "search_docs",
        "description": "在本地资料库中检索与问题相关的片段，返回带全局编号的片段（含文件名、章节）。凡是涉及资料内容的问题都必须先调用本工具。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "检索问题或关键词"},
            "scope": {"type": "string", "description": "可选：仅当用户问题明确限定在某个目录或文件（如“差旅”“运维”）时才填写该目录名/文件名关键词；不确定时不要填"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "list_files",
        "description": "列出资料库里已索引的全部文件，按文件夹分组。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "读取资料库中某个文件的正文（可按章节名筛选），用于检索片段不够完整、需要查看整篇或某章节原文时。",
        "parameters": {"type": "object", "properties": {
            "file": {"type": "string", "description": "文件名或相对路径（可用 list_files 查看）"},
            "section": {"type": "string", "description": "可选：章节名关键词，只返回标题包含该词的章节"}},
            "required": ["file"]}}},
    {"type": "function", "function": {
        "name": "get_time",
        "description": "获取本机当前日期、时间、星期。用于回答“今天几号/星期几/现在几点”，或计算截止日期、是否逾期等。",
        "parameters": {"type": "object", "properties": {}}}},
]

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def _now_text():
    t = time.localtime()
    return time.strftime("%Y-%m-%d %H:%M", t) + " " + _WEEKDAYS[t.tm_wday]


def _now_context():
    return "当前本机时间：%s（涉及今天/本周/截止日期时以此为准，需要时也可调用 get_time）。" % _now_text()

_CHITCHAT_RE = re.compile(r"^(你好|您好|hi|hello|嗨|哈喽|在吗|你是谁|谢谢|多谢)", re.I)
_FOLLOWUP_RE = re.compile(r"刚才|刚刚|之前(问|说|聊)|上面(说|提|讲|的)|上一(个|条|轮|句|次|题)|我问的|你说的|复述|我问了什么|我说了什么")

# —— 问题分流：问候寒暄、日期时间、通用对话不进资料库检索，避免日常交流被扯到资料库上 ——
# 注意：问候与时间只在“整句就是问候/时间问句”时本地秒回；带其他请求的复合句（如“今天星期几，帮我翻译一下这句话”）
# 不拦截，交给后面的通用对话/检索流程，避免把后半句请求吞掉。
_SMALLTALK_TAIL = r"\s*(?:[!！。.？?~～\s]|呢|呀|啊|吗|啦|了|嘛)*$"
_SMALLTALK_RE = re.compile(
    r"^(你好|您好|hi|hello|嗨|哈喽|早上好|上午好|中午好|下午好|晚上好|早安|晚安|早|在吗|在不在|"
    r"你是谁|你叫什么|你是什么|你能做什么|你会什么|你可以做什么|你有什么功能|怎么用你|"
    r"谢谢|多谢|感谢|再见|拜拜|好的|好吧|嗯|哦|哈哈|呵呵|吃了吗|最近怎么样|你好吗|你在干嘛)"
    + _SMALLTALK_TAIL, re.I)
_TIME_Q_RE = re.compile(
    r"^(?:(?:请问)?\s*(?:现在|当前|此刻|目前|今天)\s*(?:是|已经|大概)?\s*"
    r"(?:几点|几号|几月几号|几月几日|星期几|周几|礼拜几|什么时间|什么日期|什么日子|几月|几年|哪年|哪一年|多少号)"
    r"|(?:请问)?\s*(?:现在|今天|当前|此刻)\s*(?:时间|日期|星期|周几|几号|几点)"
    r"|(?:请问)?\s*今年\s*(?:是)?\s*(?:哪年|哪一年|几几年|什么年)"
    r"|(?:请问)?\s*(?:今天|今日)\s*(?:星期几|周几|礼拜几|几号|几月几号|几月几日|是什么日子|什么日子))"
    + _SMALLTALK_TAIL)
# 含时间疑问词但整句不是纯时间问句时（复合句），只要没有资料域词与其他工具词，就交给通用对话（提示词已注入当前时间）
_TIME_WORD_RE = re.compile(r"星期几|周几|礼拜几|几号|几点|几月几号|几月几日|哪年|哪一年|什么时间|什么日期|什么日子|今年是")
_NON_TIME_TOOL_RE = re.compile(r"天气|气温|下雨|温度|员工|E\d{3,}|余额|查一下|查询")
_DOC_DOMAIN_RE = re.compile(
    r"制度|规定|流程|标准|手册|指南|办法|细则|通知|公告|政策|规范|"
    r"报销|差旅|住宿|补贴|餐补|夜宵|加班|请假|年假|病假|事假|调休|考勤|迟到|打卡|"
    r"薪资|工资|绩效|试用期|入职|离职|转正|培训|必修课|服务期|认证|"
    r"合同|采购|付款|发票|财务|预算|限额|上限|办公|打印纸|显示器|配发|"
    r"运维|服务器|数据库|备份|故障|告警|回滚|灰度|发布|工单|值班|权限|账号|设备|日志|磁盘|流量|"
    r"员工|部门|岗位|职级|公司|集团|会议室|班车|体检|团建|年会|福利|社保|公积金|"
    r"客户|项目|产品|需求评审|合并请求|资料|文档|文件|索引|目录|清单|笔记")
_TOOL_Q_RE = re.compile(r"天气|气温|下雨|温度|员工|E\d{3,}|查一下|查询|余额|几点|日期|星期几|周几|几号|哪天|哪一天|哪年|哪月|哪日")
_GENERIC_Q_RE = re.compile(r"多少|几天|多久|哪一天|哪天|如何|怎么|怎样|哪些|哪个|谁负责|什么时候|是否|能不能|可以吗|时限")


def _extra_words(text):
    """把“逗号/顿号/分号/空格分隔”的自定义关键词串拆成列表（小写）。"""
    return [w.strip().lower() for w in re.split(r"[,，、;；\s]+", text or "") if w.strip()]


def classify_question(question, mode=None):
    """判断问题类型：time（日期时间，本地直接答）/ smalltalk（问候寒暄，本地直接答）/
    general（通用对话，不检索、不带工具）/ rag（资料或工具类问题，走检索与工具）。

    time / smalltalk 只在整句就是纯时间问句或纯问候时生效（整句匹配），带其他请求的复合句
    不拦截，避免吞掉后半句；其余规则命中（资料域/工具词/自定义词）优先；规则判不了的模糊问题
    按 route_mode 处理：hybrid（默认）看资料库里有没有足够相似的片段，rules 直接按通用对话，
    model 让小模型二选一。"""
    q = (question or "").strip()
    if not q:
        return "rag"
    if _FOLLOWUP_RE.search(q):
        return "rag"
    if _SMALLTALK_RE.match(q):
        return "smalltalk"
    core = re.sub(r"^(你好|您好|嗨|hi|hello)[，,。.!\s]+", "", q, flags=re.I).strip() or q
    if _TIME_Q_RE.match(core):
        return "time"
    low = core.lower()
    if any(w in low for w in _extra_words(ROUTE_EXTRA_CHAT_WORDS)):
        return "general"
    if any(w in low for w in _extra_words(ROUTE_EXTRA_DOC_WORDS)):
        return "rag"
    if (_TIME_WORD_RE.search(core) and not _DOC_DOMAIN_RE.search(core)
            and not _NON_TIME_TOOL_RE.search(core)):
        # 复合句里的时间词（如“今天星期几，帮我翻译一下这句话”）：不是纯时间问句，交给通用对话，
        # 由注入的当前时间与模型一起处理，避免只答时间吞掉后半句
        return "general"
    if _DOC_DOMAIN_RE.search(core) or _TOOL_Q_RE.search(core):
        return "rag"
    m = (mode or ROUTE_MODE or "hybrid").lower()
    if m == "rules":
        return "general"
    if m == "model":
        return _route_by_model(core)
    return _route_by_retrieval(core)


def _route_top(query):
    """返回 (资料库中最相似片段的向量相似度, 相似度前 3 片段里的最高关键词得分)。"""
    con = connect()
    chunks, _inv = _cached_index(con)
    if not chunks:
        return 0.0, 0.0
    qv = array.array("f", _embed_query(query))
    scored = [(cosine(qv, c["vec"]), c) for c in chunks]
    scored.sort(key=lambda x: -x[0])
    best_sim = scored[0][0]
    best_kw = max(kw_score(query, c["heading"], c["text"]) for _, c in scored[:3])
    return best_sim, best_kw


def _route_by_retrieval(query):
    """模糊问题：资料库里存在足够相似的片段就按资料问题处理，否则按通用对话。
    相似度达到阈值，或接近阈值且关键词有命中（如“什么是 RAG”命中 RAG 笔记标题）即走检索。"""
    try:
        sim, kw = _route_top(query)
    except Exception:
        return "general"
    if sim >= ROUTE_SIM_THRESHOLD:
        return "rag"
    if sim >= ROUTE_SIM_THRESHOLD - 0.08 and kw >= 0.3:
        return "rag"
    return "general"


def _route_by_model(question):
    """模糊问题交给小模型二选一（资料 / 闲聊），失败或回答无法识别时回退到检索相似度判断。"""
    sys_p = ("判断用户的问题是否需要查询本地资料库（公司制度、流程、规定、业务数据）。"
             "需要只回答“资料”，不需要（问候、闲聊、写作、翻译、算术、常识）只回答“闲聊”。")
    payload = {"model": CHAT_MODEL, "messages": [{"role": "system", "content": sys_p},
               {"role": "user", "content": question}], "stream": False, "think": False,
               "keep_alive": KEEP_ALIVE, "options": dict(CHAT_OPTIONS, num_predict=8, temperature=0)}
    try:
        with _ollama_lock:
            unload_if_loaded(EMBED_MODEL)
            r = post("/api/chat", payload)
        ans = ((r.get("message") or {}).get("content") or "").strip()
        if "资料" in ans:
            return "rag"
        if "闲聊" in ans:
            return "general"
    except Exception:
        pass
    return _route_by_retrieval(question)


def _looks_like_doc_question(question):
    """模型没调用工具时，判断问题是否“本来就需要检索资料库”（决定是否走固定检索兜底）。"""
    q = (question or "").strip()
    if not q:
        return False
    return bool(_DOC_DOMAIN_RE.search(q) or _TOOL_Q_RE.search(q) or _GENERIC_Q_RE.search(q))


def _time_reply():
    t = time.localtime()
    return "现在是 %s（%s），%d 点 %02d 分。" % (
        time.strftime("%Y-%m-%d %H:%M", t), _WEEKDAYS[t.tm_wday], t.tm_hour, t.tm_min)


def _smalltalk_reply(question):
    q = (question or "").strip()
    if re.match(r"^(谢谢|多谢|感谢)", q):
        return "不客气，还有其他想查的随时问我。"
    if re.match(r"^(再见|拜拜)", q):
        return "再见，需要时再叫我。"
    if re.search(r"你是谁|你叫什么|你是什么|你能做什么|你会什么|你可以做什么|你有什么功能|怎么用你", q):
        return "我是本机资料检索助手：可以检索本地资料库回答制度、流程类问题，也能查时间、天气、员工信息等，所有资料只在本机处理。"
    if re.match(r"^(好的|好吧|嗯|哦|哈哈|呵呵)", q):
        return "嗯，有需要随时问我。"
    m = re.match(r"^(你好|您好|hi|hello|嗨|哈喽|早上好|上午好|中午好|下午好|晚上好|早安|晚安|早|在吗|在不在|吃了吗|最近怎么样|你好吗|你在干嘛)", q, re.I)
    greet = m.group(1) if m else "你好"
    return "%s！我是本机资料检索助手，可以查资料库里的制度流程，也能查时间、天气。想了解什么直接问。" % greet


def _general_stream(question, hist, long_answer=False):
    """通用对话（闲聊、写作、翻译、算术、常识等非资料问题）：不检索、不带工具，直接回答。"""
    t0 = time.time()
    system_prompt = CHAT_SYSTEM_PROMPT + "\n" + _now_context()
    if long_answer:
        system_prompt += "\n用户明确要求展开说明，可以适当放宽字数，按「1、」「2、」分条说明。"
    messages = [{"role": "system", "content": system_prompt}] + hist + [{"role": "user", "content": question}]
    payload = {"model": CHAT_MODEL, "messages": _trim_history(messages), "stream": True, "think": False,
               "keep_alive": KEEP_ALIVE, "options": CHAT_OPTIONS}
    req = urllib.request.Request(OLLAMA + "/api/chat", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    yield {"type": "status", "message": "正在回答…"}
    content = ""
    with _ollama_lock:
        unload_if_loaded(EMBED_MODEL)
        try:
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
                    piece = (obj.get("message") or {}).get("content") or ""
                    if piece:
                        content += piece
                        yield {"type": "delta", "text": piece}
                    if obj.get("done"):
                        break
        except urllib.error.URLError as e:
            raise RuntimeError("无法连接 Ollama（%s）：请确认 Ollama 服务已启动。%s" % (OLLAMA, getattr(e, "reason", e)))
    answer = tidy_answer(content)
    if not answer.strip():
        yield {"type": "error", "message": "模型没有返回内容"}
        return
    elapsed = round(time.time() - t0, 1)
    yield {"type": "final", "answer": answer, "fixes": 0, "elapsed": elapsed, "hint": ""}
    audit("ask", question=question[:200], elapsed=elapsed, tools=[], mode="chat", sources=0)
    yield {"type": "done"}

_MCP = None


def get_mcp():
    global _MCP
    if _MCP is None:
        try:
            _MCP = mcp_client.MCPManager(os.path.join(HERE, "mcp_servers.json"), timeout=MCP_TIMEOUT)
        except Exception as e:
            _MCP = mcp_client.MCPManager(None, timeout=MCP_TIMEOUT)
            _MCP.errors.append(str(e))
    return _MCP


def _source_dicts(sources):
    return [{"n": i + 1, "file": os.path.basename(c["path"]), "path": c["path"], "heading": c["heading"] or "正文",
             "seq": c["seq"], "score": round(c.get("vec_score", 0.0), 3), "kw": round(c.get("kw_score", 0.0), 2),
             "text": c["text"]} for i, c in enumerate(sources)]


def _refusal_hint(text):
    s = (text or "").strip()
    if len(s) > 120 or re.search(r"\[\d+\]", s):
        return ""   # 带引用或较长的回答视为正常作答，避免正文里出现“找不到”等词被误判
    if any(k in s for k in ("资料库中没有找到", "没有找到相关内容", "未找到", "找不到", "没有提到",
                            "资料中没有", "没有相关信息", "没有相关记录")):
        info = db_info()
        return "没有在资料库里找到相关内容。当前索引目录 %s（%d 个文件）；如需补充资料，请放入该目录后点“重建索引”。" % (
            info["dir"] or "（未记录）", len(info["docs"]))
    return ""


_REFUSAL_MARKS = ("没有找到", "未找到", "没有提到", "资料中没有", "没有相关信息", "没有相关记录",
                  "无法回答", "找不到相关", "找不到该")


def _is_refusal(text):
    """回答是否为“没找到”类拒答（短文本且含拒答词，允许带引用编号）。"""
    s = (text or "").strip()
    return len(s) <= 160 and any(k in s for k in _REFUSAL_MARKS)


def _strong_evidence(question, chunks, threshold=0.6):
    """问题关键词在某个片段中的覆盖率 ≥ threshold 且该片段含数字时，返回该片段下标；否则返回 None。
    用于识别“片段里明明有答案，小模型却误拒答”的情况，作为重试一次的依据。"""
    qt = tokenize(question)
    if len(qt) < 3 or not chunks:
        return None
    best, best_i = 0.0, -1
    for i, c in enumerate(chunks):
        text = (c.get("heading") or "") + "\n" + (c.get("text") or "")
        tt = tokenize(text)
        if not tt:
            continue
        cov = len(qt & tt) / len(qt)
        if cov > best:
            best, best_i = cov, i
    if best_i >= 0 and best >= threshold and re.search(r"\d", chunks[best_i].get("text") or ""):
        return best_i
    return None


def _fixed_answer(question, top, long_answer=False, strict=False, no_evidence=False):
    with _ollama_lock:
        unload_if_loaded(EMBED_MODEL)
        r = post("/api/chat", {"model": CHAT_MODEL,
                               "messages": build_messages(question, top, long_answer=long_answer, strict=strict,
                                                          no_evidence=no_evidence),
                               "stream": False, "think": False, "keep_alive": KEEP_ALIVE, "options": CHAT_OPTIONS})
    if "error" in r:
        raise RuntimeError(str(r["error"]))
    return ((r.get("message") or {}).get("content") or "").strip()


# ---------- 回答缓存 ----------

def cache_sig():
    """回答缓存指纹：索引内容签名 + 生成/向量模型 + 召回数 + 分流模式；索引或模型变化后旧缓存自动失效。"""
    con = connect()
    try:
        sig = _store.chunks_sig(DB_PATH, con)
    finally:
        con.close()
    raw = json.dumps([sig, CHAT_MODEL, EMBED_MODEL, TOP_K, ROUTE_MODE, SEARCH_BUDGET_CHARS], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cache_lookup(question):
    if not ANSWER_CACHE:
        return None
    try:
        sig = cache_sig()
    except Exception:
        return None
    embed_fn = _embed_query if (ANSWER_CACHE_SIM and ANSWER_CACHE_SIM > 0) else None
    try:
        return _cache.cache_get(DB_PATH, question, sig, ttl=ANSWER_CACHE_TTL,
                                embed_fn=embed_fn, sim=ANSWER_CACHE_SIM)
    except Exception:
        return None


def _cache_store(question, answer, sources, tools):
    if not ANSWER_CACHE:
        return False
    try:
        sig = cache_sig()
        emb = _QV_CACHE.get((EMBED_MODEL, question))
        if emb is None and ANSWER_CACHE_SIM and ANSWER_CACHE_SIM > 0:
            # 工具调用里的检索词可能被模型改写过，原始问题的向量未必在缓存里；补算一次供“相似问”复用
            try:
                emb = _embed_query(question)
            except Exception:
                emb = None
        return _cache.cache_put(DB_PATH, question, answer, sources, tools, sig,
                                embedding=emb, max_size=ANSWER_CACHE_SIZE)
    except Exception:
        return False


def answer_cache_stats():
    try:
        return _cache.cache_stats(DB_PATH)
    except Exception:
        return {"count": 0, "hits": 0, "latest": 0}


def clear_answer_cache():
    try:
        n = _cache.cache_clear(DB_PATH)
    except Exception:
        n = 0
    audit("cache_clear", removed=n)
    return n


# ---------- 云端模型兜底（OpenAI 兼容接口，默认关闭） ----------

def cloud_configured():
    return bool(CLOUD_FALLBACK and CLOUD_BASE_URL and CLOUD_MODEL)


def _should_cloud(question, fixed, sources, long_answer=False):
    """判断是否把本次回答交给云端模型兜底（仅对资料类问题；需显式开启 cloud_fallback）。"""
    if not cloud_configured():
        return False
    if CLOUD_MODE == "always":
        return True
    if not sources:
        return False   # 没有检索到片段时不让云端凭空回答（always 模式除外）
    bad = (not fixed) or _is_refusal(fixed) or (bool(sources) and not re.search(r"\[\d+\]", fixed))
    if CLOUD_MODE == "refusal":
        return bad
    if CLOUD_MODE == "long":
        return bad or bool(long_answer)
    return False


def _cloud_messages(question, top, hist=None, long_answer=False):
    parts = []
    for i, c in enumerate(top or [], 1):
        parts.append("[%d] 文件：%s｜章节：%s\n%s" % (i, rel(c["path"]), c.get("heading") or "正文", c["text"]))
    sys_p = ("你是一个本地资料检索助手。只能依据用户给出的【资料片段】回答，不得使用片段以外的知识。"
             "每个结论后用 [编号] 标注来源，例如 [1][2]；只有所有片段都确实不涉及问题时才回答“资料库中没有找到相关内容”。"
             "输出纯文本，不要使用 Markdown 记号；回答简洁，使用中文。")
    if long_answer:
        sys_p += "用户要求展开说明，可适当放宽字数并分条说明。"
    user = ""
    if parts:
        user += "【资料片段】\n" + "\n\n".join(parts) + "\n\n"
    user += "【问题】" + question
    msgs = [{"role": "system", "content": sys_p}]
    for m in (hist or [])[-4:]:
        msgs.append({"role": m.get("role", "user"), "content": str(m.get("content") or "")[:800]})
    msgs.append({"role": "user", "content": user})
    return msgs


def cloud_chat(question, top, hist=None, long_answer=False):
    """调用 OpenAI 兼容的 /chat/completions 接口，返回回答文本；失败抛出异常。"""
    if not cloud_configured():
        raise RuntimeError("未配置云端模型（cloud_fallback / cloud_base_url / cloud_model）")
    url = CLOUD_BASE_URL.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = {"model": CLOUD_MODEL, "messages": _cloud_messages(question, top, hist, long_answer),
               "temperature": 0.2, "stream": False}
    headers = {"Content-Type": "application/json"}
    if CLOUD_API_KEY:
        headers["Authorization"] = "Bearer " + CLOUD_API_KEY
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=CLOUD_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise RuntimeError("云端接口返回 HTTP %s %s" % (e.code, detail))
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError("云端接口错误：%s" % str(data["error"])[:200])
    try:
        content = data["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("云端接口返回格式无法识别")
    return str(content or "").strip()


# ---------- 多知识库 ----------

def library_info():
    try:
        reg = _libraries.load_registry(HERE, _DEFAULT_DB_PATH)
        cur_path = os.path.normcase(os.path.abspath(DB_PATH))
        for it in reg.get("items", []):
            p = _libraries.library_path(HERE, it, _DEFAULT_DB_PATH)
            if os.path.normcase(os.path.abspath(p)) == cur_path:
                return {"id": it["id"], "name": it.get("name") or it["id"], "path": p}
    except Exception:
        pass
    return {"id": _libraries.DEFAULT_ID, "name": _libraries.DEFAULT_NAME, "path": DB_PATH}


def list_libraries():
    cur = library_info()
    try:
        items = _libraries.list_libraries(HERE, _DEFAULT_DB_PATH, cur.get("id"))
    except Exception:
        items = []
    return {"current": cur, "libraries": items}


def create_library(name, switch=False):
    res = _libraries.create_library(HERE, name, _DEFAULT_DB_PATH)
    if res.get("ok"):
        audit("library_create", name=name)
        if switch:
            sw = switch_library(res["library"]["id"])
            res["switched"] = bool(sw.get("ok"))
    return res


def switch_library(ident):
    """切换当前知识库：更新 DB_PATH、清空片段缓存（会话与缓存随库切换）。"""
    global DB_PATH
    res = _libraries.switch_library(HERE, ident, _DEFAULT_DB_PATH)
    if not res.get("ok"):
        return res
    DB_PATH = res["library"]["path"]
    clear_cache()
    audit("library_switch", id=res["library"]["id"], name=res["library"]["name"])
    return res


def rename_library(ident, new_name):
    res = _libraries.rename_library(HERE, ident, new_name, _DEFAULT_DB_PATH)
    if res.get("ok"):
        audit("library_rename", id=res["library"]["id"], name=new_name)
    return res


def delete_library(ident):
    cur = library_info()
    res = _libraries.delete_library(HERE, ident, _DEFAULT_DB_PATH, cur.get("id"))
    if res.get("ok"):
        audit("library_delete", id=res.get("deleted"), name=res.get("name", ""))
    return res


# ---------- 备份 / 恢复 ----------

def create_backup():
    res = _backup.create_backup(HERE, DB_PATH, CONFIG_PATH, LOG_DIR, os.path.join(HERE, "mcp_servers.json"))
    if res.get("ok"):
        audit("backup_create", name=res.get("name"), size=res.get("size"))
    return res


def list_backups():
    return _backup.list_backups(HERE)


def restore_backup(zip_path, restore_config=True):
    res = _backup.restore_backup(HERE, DB_PATH, CONFIG_PATH, zip_path, restore_config=restore_config)
    if res.get("ok"):
        clear_cache()
        if res.get("restored_config"):
            try:
                apply_config(load_config())
            except Exception:
                pass
        audit("backup_restore", name=os.path.basename(str(res.get("from") or "")),
              docs=res.get("docs"), chunks=res.get("chunks"))
    return res


def agent_stream(question, top_k=None, max_rounds=4, history=None):
    """带工具调用（本地工具 + MCP 工具）的问答主循环，产出与网页 SSE 相同结构的事件字典：
    status / tool / tool_result / delta / reset / sources / final / done / error
    history: 可选的多轮历史 [{"role": "user"|"assistant", "content": ...}]，只保留最近几轮并计入上下文预算。"""
    top_k = TOP_K if top_k is None else top_k
    t0 = time.time()
    hist = _prepare_history(history)
    hit = route_question(question)
    if hit:
        yield {"type": "status", "message": "目录/清单类问题：直接由索引库回答，不调用生成模型"}
        yield {"type": "final", "answer": hit[1], "fixes": 0, "elapsed": round(time.time() - t0, 1), "hint": ""}
        audit("ask", question=question[:200], elapsed=round(time.time() - t0, 1), route=hit[0], tools=[])
        yield {"type": "done"}
        return

    long_answer = bool(_LONG_RE.search(question))
    kind = classify_question(question)
    if kind in ("time", "smalltalk"):
        # 日期时间、问候寒暄：本地直接答，不调模型、不检索，秒回
        answer = _time_reply() if kind == "time" else _smalltalk_reply(question)
        elapsed = round(time.time() - t0, 1)
        yield {"type": "final", "answer": answer, "fixes": 0, "elapsed": elapsed, "hint": ""}
        audit("ask", question=question[:200], elapsed=elapsed, tools=[], mode=kind, sources=0)
        yield {"type": "done"}
        return
    if kind == "general":
        # 通用对话（闲聊/写作/翻译/算术/常识等）：不检索、不带工具，直接回答
        for ev in _general_stream(question, hist, long_answer=long_answer):
            yield ev
        return

    # 回答缓存：仅对资料类问题且无多轮历史时生效（相同/相似问直接复用上次回答）
    use_cache = bool(ANSWER_CACHE) and not hist
    if use_cache:
        hit = _cache_lookup(question)
        if hit:
            elapsed = round(time.time() - t0, 1)
            if hit.get("exact"):
                yield {"type": "status", "message": "命中回答缓存（相同问题，秒回）"}
            else:
                yield {"type": "status", "message": "命中回答缓存（相似问 %.2f，秒回）" % hit.get("sim", 0)}
            srcs = hit.get("sources") or []
            if srcs:
                yield {"type": "sources", "sources": srcs, "elapsed": elapsed, "cached": True}
            yield {"type": "final", "answer": hit.get("answer", ""), "fixes": 0, "elapsed": elapsed,
                   "hint": "", "cached": True, "cache_sim": hit.get("sim", 1.0),
                   "cache_exact": bool(hit.get("exact"))}
            audit("ask", question=question[:200], elapsed=elapsed, tools=hit.get("tools") or [],
                  cached=True, sources=len(srcs))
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
            scope = str((args or {}).get("scope") or "").strip()
            if not q:
                return "错误：query 不能为空", "参数缺失"
            q2 = rewrite_query(q, hist)
            # 小模型有时会凭空给出无关 scope（如问“食堂补贴”却限定“差旅”），导致漏召回；
            # 只有 scope 确实出现在查询里才生效，否则忽略。
            scope_ok = _scope_ok(scope, q2)
            top = retrieve(q2, top_k, scope=scope if scope_ok else None)
            if not top:
                if scope_ok:
                    return "（没有在 scope=%s 限定的文档中找到相关片段，可去掉 scope 再试）" % scope, "召回 0 个片段"
                return "（没有找到相关片段）", "召回 0 个片段"
            note = "召回 %d 个片段" % len(top)
            if q2 != q:
                note += "（已结合上文补全查询）"
            if scope and not scope_ok:
                note += "（scope 与问题无关，已忽略）"
            return add_sources(top), note
        if name == "list_files":
            info = db_info()
            return clip_text(list_text(info), TOOL_RESULT_CHARS), "列出 %d 个文件" % len(info["docs"])
        if name == "read_file":
            fname = str((args or {}).get("file") or "").strip()
            section = str((args or {}).get("section") or "").strip()
            if not fname:
                return "错误：file 不能为空", "参数缺失"
            info = db_info()
            low = fname.lower().replace("/", "\\")
            cands = [p for p in info["docs"]
                     if os.path.basename(p).lower() == low or p.lower().replace("/", "\\").endswith(low)]
            if not cands:
                cands = [p for p in info["docs"] if low in p.lower().replace("/", "\\")]
            if not cands:
                return "错误：资料库中没有文件 %s（可先调用 list_files 查看文件名）" % fname, "未找到文件"
            if len(cands) > 1:
                return "匹配到多个文件，请用更完整的文件名重试：\n" + "\n".join("- " + rel(p) for p in cands[:10]), "匹配到多个文件"
            path = cands[0]
            text = read_text(path)
            if text is None:
                return "读取失败：%s" % (_parse_error or "无法解析"), "读取失败"
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            secs = split_sections(text)
            if section:
                secs = [(h, b) for h, b in secs if section.lower() in (h or "").lower()]
                if not secs:
                    return "文件 %s 中没有标题包含“%s”的章节" % (os.path.basename(path), section), "无匹配章节"
            body = "\n\n".join("【%s】\n%s" % (h or "正文", b) for h, b in secs) or text
            budget = max(200, min(TOOL_RESULT_CHARS, budget_left[0]))
            clipped = clip_text(body, budget)
            budget_left[0] -= min(len(body), budget)
            return ("文件：%s（正文 %d 字）\n%s\n（read_file 的结果不参与 [n] 编号；引用请使用 search_docs 返回的编号）"
                    % (rel(path), len(body), clipped)), "读取 %s（%d 字）" % (os.path.basename(path), len(body))
        if name == "get_time":
            return "当前本机时间：%s" % _now_text(), "当前时间"
        if name.startswith("mcp__"):
            try:
                text = mcp.call(name, args or {})
            except Exception as e:
                return "工具调用失败：%s" % e, "调用失败"
            clipped = clip_text(text, TOOL_RESULT_CHARS)
            note = "返回 %d 字" % len(text) + ("（已截断）" if len(clipped) != len(text) else "")
            return clipped, note
        return "未知工具：%s" % name, "未知工具"

    system_prompt = AGENT_SYSTEM_PROMPT + "\n" + _now_context()
    if long_answer:
        system_prompt += ("\n9. 用户明确要求展开说明：可以放宽到 %d 字以内，按「1、」「2、」分条逐项说明，每条仍标注引用编号。"
                          % LONG_ANSWER_CHARS)
    messages = [{"role": "system", "content": system_prompt}] + hist + [{"role": "user", "content": question}]
    used_tool, answer, used_tools = False, "", []
    for rnd in range(max_rounds):
        yield {"type": "status", "message": "正在理解问题…" if rnd == 0 else "正在根据工具结果整理回答…"}
        payload = {"model": CHAT_MODEL, "messages": _trim_history(messages), "stream": True, "think": False,
                   "keep_alive": KEEP_ALIVE, "options": CHAT_OPTIONS, "tools": tools}
        req = urllib.request.Request(OLLAMA + "/api/chat", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        content, calls = "", []
        with _ollama_lock:
            unload_if_loaded(EMBED_MODEL)   # 生成前释放向量模型，避免两个模型同时驻留显存
            try:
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
            except urllib.error.URLError as e:
                raise RuntimeError("无法连接 Ollama（%s）：请确认 Ollama 服务已启动。%s" % (OLLAMA, getattr(e, "reason", e)))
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
                used_tools.append(name)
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
    need_doc = _looks_like_doc_question(question) or kind == "rag"
    if need_doc and ((not used_tool and not ((_CHITCHAT_RE.search(question.strip()) or followup_ok) and answer.strip())) or not answer.strip()):
        yield {"type": "status", "message": "改用固定检索兜底…"}
        if answer:
            yield {"type": "reset"}
        try:
            top = retrieve(rewrite_query(question, hist), top_k)
        except Exception as e:
            yield {"type": "error", "message": str(e)}
            return
        sources = top
        answer = _fixed_answer(question, top, long_answer=long_answer)
    if not answer.strip():
        yield {"type": "error", "message": "模型没有返回内容"}
        return
    if (not sources) and (not need_doc) and _is_refusal(answer):
        # 非资料类问题被小模型误拒答：改用通用对话重新回答，不要把话题扯到资料库
        yield {"type": "reset"}
        for ev in _general_stream(question, hist, long_answer=long_answer):
            yield ev
        return

    fixed, fixes = fix_citations(answer, sources)
    fixed = tidy_answer(fixed)
    if _is_refusal(fixed) and sources:
        idx = _strong_evidence(question, sources)
        if idx is not None:
            # 片段里明显有答案却拒答：用更严格的提示再生成一次，成功则替换
            yield {"type": "status", "message": "片段中已有直接相关内容，正在重新提取答案…"}
            retry_ok = False
            try:
                ans2 = _fixed_answer(question, sources[:max(top_k, 3)], long_answer=long_answer, strict=True)
                if ans2 and not _is_refusal(ans2):
                    fixed, fixes = fix_citations(ans2, sources)
                    fixed = tidy_answer(fixed)
                    retry_ok = True
            except Exception:
                pass
            audit("refusal_retry", question=question[:200], chunk=idx + 1, ok=retry_ok)
    if (sources and need_doc and not _is_refusal(fixed)
            and not re.search(r"\[\d+\]", fixed)):
        # 资料类问题却给出不带任何引用编号的回答：可能是模型用常识猜测（如“年会通常在 12 月”）。
        # 按片段里是否有较强证据分别处理：有证据→严格提取并要求带引用；无证据→提示按片段核对、没有就拒答。
        yield {"type": "status", "message": "回答缺少来源依据，正在核对资料片段…"}
        retry_ok, ans2 = False, ""
        strong = _strong_evidence(question, sources) is not None
        try:
            ans2 = _fixed_answer(question, sources[:max(top_k, 3)], long_answer=long_answer,
                                 strict=strong, no_evidence=not strong)
            if ans2.strip():
                if strong:
                    if re.search(r"\[\d+\]", ans2) and not _is_refusal(ans2):
                        fixed, fixes = fix_citations(ans2, sources)
                        fixed = tidy_answer(fixed)
                        retry_ok = True
                else:
                    if _is_refusal(ans2) or re.search(r"\[\d+\]", ans2):
                        fixed, fixes = fix_citations(ans2, sources)
                        fixed = tidy_answer(fixed)
                        retry_ok = True
        except Exception:
            pass
        audit("evidence_retry", question=question[:200], strong=strong, ok=retry_ok)
    hint = _refusal_hint(fixed)
    cloud_used = False
    if _should_cloud(question, fixed, sources, long_answer=long_answer):
        yield {"type": "status", "message": "本地模型未能给出可靠回答，正在调用云端模型…"}
        try:
            ans_c = cloud_chat(question, sources, hist=hist, long_answer=long_answer)
            if ans_c.strip():
                fixed, fixes = fix_citations(ans_c, sources)
                fixed = tidy_answer(fixed)
                cloud_used = True
                hint = _refusal_hint(fixed)
                audit("cloud_fallback", question=question[:200], ok=True, chars=len(fixed))
            else:
                audit("cloud_fallback", question=question[:200], ok=False, error="empty")
        except Exception as e:
            audit("cloud_fallback", question=question[:200], ok=False, error=str(e)[:120])
    if use_cache and fixed and not _is_refusal(fixed) and len(fixed) <= 2000:
        _cache_store(question, fixed, _source_dicts(sources), used_tools)
    if sources:
        yield {"type": "sources", "sources": _source_dicts(sources), "elapsed": round(time.time() - t0, 1)}
    elapsed = round(time.time() - t0, 1)
    yield {"type": "final", "answer": fixed, "fixes": fixes, "elapsed": elapsed, "hint": hint,
           "cloud": cloud_used}
    audit("ask", question=question[:200], elapsed=elapsed, tools=used_tools, fixes=fixes,
          refused=bool(hint), sources=len(sources), cached=False, cloud=cloud_used)
    yield {"type": "done"}


def cmd_ask(question, k=None):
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


def cmd_lib(action, name="", new_name=""):
    if action == "list":
        info = list_libraries()
        print("当前知识库：%s（%s）" % (info["current"]["name"], info["current"]["path"]))
        for it in info["libraries"]:
            mark = "*" if it.get("current") else " "
            print(" %s %-14s [%s] %d 个文件 / %d 个片段  %s" % (
                mark, it["name"], it["id"], it.get("docs", 0), it.get("chunks", 0), it["path"]))
    elif action == "create":
        res = create_library(name)
        print(("已创建知识库：%s" % name) if res.get("ok") else ("创建失败：" + res.get("error", "")))
    elif action == "switch":
        res = switch_library(name)
        print(("已切换到知识库：%s" % res["library"]["name"]) if res.get("ok") else ("切换失败：" + res.get("error", "")))
    elif action == "rename":
        res = rename_library(name, new_name)
        print(("已重命名为：%s" % new_name) if res.get("ok") else ("重命名失败：" + res.get("error", "")))
    elif action == "delete":
        res = delete_library(name)
        print(("已删除知识库：%s" % res.get("name", name)) if res.get("ok") else ("删除失败：" + res.get("error", "")))


def cmd_backup():
    res = create_backup()
    if res.get("ok"):
        print("已备份到：%s（%.1f KB，%d 个文件 / %d 个片段）" % (
            res["path"], res.get("size", 0) / 1024.0,
            (res.get("manifest") or {}).get("docs", 0), (res.get("manifest") or {}).get("chunks", 0)))
    else:
        print("备份失败：" + res.get("error", "未知错误"))


def cmd_backups():
    items = list_backups()
    if not items:
        print("还没有备份（先运行 python rag.py backup）")
        return
    for it in items:
        print("%s  %.1f KB  %s  %d 文件 / %d 片段" % (
            it["name"], it["size"] / 1024.0, it.get("created_at") or "", it.get("docs", 0), it.get("chunks", 0)))


def cmd_restore(path, restore_config=True):
    res = restore_backup(path, restore_config=restore_config)
    if res.get("ok"):
        print("已恢复知识库：%d 个文件 / %d 个片段%s" % (
            res.get("docs", 0), res.get("chunks", 0), "（含 config.json）" if res.get("restored_config") else ""))
    else:
        print("恢复失败：" + res.get("error", "未知错误"))


def cmd_cache(clear=False):
    if clear:
        n = clear_answer_cache()
        print("已清空回答缓存（%d 条）" % n)
        return
    st = answer_cache_stats()
    print("回答缓存：%d 条，累计命中 %d 次" % (st.get("count", 0), st.get("hits", 0)))
    print("缓存开关：%s  相似问阈值：%.2f  TTL：%d 秒  条数上限：%d" % (
        "开" if ANSWER_CACHE else "关", ANSWER_CACHE_SIM, ANSWER_CACHE_TTL, ANSWER_CACHE_SIZE))


def cmd_images(path, out_dir=None):
    saved = extract_images(path, out_dir)
    if not saved:
        print("没有导出图片（仅支持 docx / pptx / xlsx / pdf，且文档内需有内嵌图片）")
        return
    print("已导出 %d 张图片到：%s" % (len(saved), os.path.dirname(saved[0])))
    for p in saved:
        print("  " + p)


def main():
    ap = argparse.ArgumentParser(description="本机资料检索 Agent（最小可用版）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("index", help="解析并索引目录")
    p.add_argument("directory", nargs="?", default=os.path.join(HERE, "sample_docs"))
    p = sub.add_parser("ask", help="检索并回答")
    p.add_argument("question")
    p.add_argument("-k", type=int, default=None)
    p = sub.add_parser("search", help="只召回不生成")
    p.add_argument("question")
    p.add_argument("-k", type=int, default=None)
    sub.add_parser("list", help="列出已索引文件")
    sub.add_parser("pending", help="查看待索引的新增/修改/删除文件")
    p = sub.add_parser("remove", help="从知识库移除某个文件（不删磁盘文件）")
    p.add_argument("path")
    p = sub.add_parser("reindex", help="重新解析并向量化单个文件")
    p.add_argument("path")
    sub.add_parser("doctor", help="体检：配置、索引、Ollama、MCP 工具")
    p = sub.add_parser("lib", help="多知识库：list / create / switch / delete / rename")
    p.add_argument("action", choices=["list", "create", "switch", "delete", "rename"])
    p.add_argument("name", nargs="?", default="")
    p.add_argument("new_name", nargs="?", default="")
    sub.add_parser("backup", help="备份知识库、配置、审计日志为 zip（backups/ 目录）")
    sub.add_parser("backups", help="列出已有备份")
    p = sub.add_parser("restore", help="从备份 zip 恢复知识库（可选同时恢复配置）")
    p.add_argument("path")
    p.add_argument("--no-config", action="store_true", help="只恢复知识库，不恢复 config.json")
    p = sub.add_parser("cache", help="查看回答缓存统计")
    p.add_argument("--clear", action="store_true", help="清空回答缓存")
    p = sub.add_parser("images", help="导出文档内嵌图片（docx / pptx / xlsx / pdf）")
    p.add_argument("path")
    p.add_argument("out_dir", nargs="?", default=None)
    args = ap.parse_args()
    if args.cmd == "index":
        cmd_index(args.directory)
    elif args.cmd == "ask":
        cmd_ask(args.question, args.k)
    elif args.cmd == "search":
        cmd_search(args.question, args.k)
    elif args.cmd == "list":
        cmd_list()
    elif args.cmd == "pending":
        cmd_pending()
    elif args.cmd == "remove":
        cmd_remove(args.path)
    elif args.cmd == "reindex":
        cmd_reindex(args.path)
    elif args.cmd == "doctor":
        cmd_doctor()
    elif args.cmd == "lib":
        cmd_lib(args.action, args.name, args.new_name)
    elif args.cmd == "backup":
        cmd_backup()
    elif args.cmd == "backups":
        cmd_backups()
    elif args.cmd == "restore":
        cmd_restore(args.path, restore_config=not args.no_config)
    elif args.cmd == "cache":
        cmd_cache(clear=args.clear)
    elif args.cmd == "images":
        cmd_images(args.path, args.out_dir)


if __name__ == "__main__":
    main()
