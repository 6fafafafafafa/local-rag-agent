# -*- coding: utf-8 -*-
"""安全辅助：敏感文件忽略规则、审计日志脱敏与轮转。"""
import fnmatch
import json
import os
import re
import time

DEFAULT_IGNORE_PATTERNS = ("*.key,*.pem,*.p12,*.pfx,*.env,.env*,*.kdbx,*.keystore,"
                           "id_rsa*,*secret*,*password*,*credential*")

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_TOKEN_RE = re.compile(r"(github_pat_[A-Za-z0-9_]+|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{16,})")
_SECRET_KV_RE = re.compile(r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key)\s*[:=]\s*\S+")
_MASK_KEYS = ("question", "q", "text", "message", "content", "query")


def parse_patterns(spec):
    """把配置里的逗号/分号/换行分隔的忽略规则解析成小写模式列表。"""
    parts = re.split(r"[,;，；\n]+", str(spec or ""))
    return [p.strip().lower() for p in parts if p.strip()]


def is_ignored(name, patterns):
    """文件名（不含目录）是否命中敏感文件忽略规则。patterns 为 parse_patterns 的结果。"""
    if not patterns:
        return False
    base = os.path.basename(str(name or "")).lower()
    if not base:
        return False
    for pat in patterns:
        if fnmatch.fnmatch(base, pat):
            return True
    return False


def mask_text(text):
    """把文本中的手机号、身份证号、常见 token 与 password=xxx 替换为 ***。"""
    s = str(text or "")
    if not s:
        return s
    s = _TOKEN_RE.sub("***", s)
    s = _SECRET_KV_RE.sub(lambda m: m.group(1) + "=***", s)
    s = _PHONE_RE.sub("***", s)
    s = _IDCARD_RE.sub("***", s)
    return s


def mask_fields(fields):
    """对审计记录里的自由文本字段做脱敏（只处理常见文本键，其余保持原样）。"""
    out = {}
    for k, v in (fields or {}).items():
        if isinstance(v, str) and (k in _MASK_KEYS or k.endswith("_text")):
            out[k] = mask_text(v)
        else:
            out[k] = v
    return out


def audit_write(log_dir, event, fields, enabled=True, mask=True, max_bytes=2_000_000):
    """追加一条 JSONL 审计日志；超过 max_bytes 时轮转为 audit.log.1 再写新文件。"""
    if not enabled:
        return
    try:
        os.makedirs(log_dir, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event}
        rec.update(mask_fields(fields) if mask else (fields or {}))
        path = os.path.join(log_dir, "audit.log")
        if max_bytes and max_bytes > 0:
            try:
                if os.path.exists(path) and os.path.getsize(path) >= max_bytes:
                    backup = path + ".1"
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(path, backup)
            except Exception:
                pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
