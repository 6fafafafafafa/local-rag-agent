# -*- coding: utf-8 -*-
"""文档解析与切块：多格式转纯文本、按标题分节、按段落/句子切块。"""
import hashlib
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

SUPPORTED_EXT = {".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx", ".pptx",
                 ".xls", ".csv", ".tsv", ".html", ".htm",
                 ".json", ".log", ".yaml", ".yml", ".ini", ".xml", ".conf"}

# 最近一次 read_text 失败的原因（供调用方读取）
parse_error = ""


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


_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
               "section", "article", "table", "ul", "ol", "pre", "blockquote"}


class _HTMLText(HTMLParser):
    """把 HTML 转成纯文本：跳过 script/style，块级标签换行。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            if self._skip:
                self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip and data:
            self.parts.append(data)


def _html_to_text(raw):
    p = _HTMLText()
    p.feed(raw)
    text = "".join(p.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def read_text(path):
    """解析文件为纯文本；失败返回 None，原因写入模块变量 parse_error。"""
    global parse_error
    parse_error = ""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".markdown", ".txt", ".json", ".log", ".yaml", ".yml", ".ini", ".xml", ".conf"):
        with open(path, "rb") as f:
            return _decode_text(f.read())
    if ext in (".csv", ".tsv"):
        with open(path, "rb") as f:
            text = _decode_text(f.read())
        return text.strip() or None
    if ext in (".html", ".htm"):
        with open(path, "rb") as f:
            text = _html_to_text(_decode_text(f.read()))
        if not text:
            parse_error = "HTML 中没有可提取的文字"
            return None
        return text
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
            parse_error = "DOCX 解析失败（%s）" % type(e).__name__
            return None
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            parse_error = "缺少 PDF 解析器 pypdf"
            return None
        try:
            reader = PdfReader(path)
            pages = [(pg.extract_text() or "").strip() for pg in reader.pages]
        except Exception as e:
            parse_error = "PDF 解析失败（可能已加密或损坏：%s）" % type(e).__name__
            return None
        parts = []
        for i, t in enumerate(pages, 1):
            if t:
                parts.append("## 第 %d 页\n\n%s" % (i, t))
        if not parts:
            parse_error = "PDF 没有可提取的文字（可能是扫描件，需 OCR）"
            return None
        return "\n\n".join(parts)
    if ext == ".xlsx":
        try:
            from openpyxl import load_workbook
        except ImportError:
            parse_error = "缺少 Excel 解析器 openpyxl"
            return None
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as e:
            parse_error = "XLSX 解析失败（%s）" % type(e).__name__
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
            parse_error = "XLSX 读取失败（%s）" % type(e).__name__
            return None
        finally:
            try:
                wb.close()
            except Exception:
                pass
        if not parts:
            parse_error = "XLSX 是空文件"
            return None
        return "\n\n".join(parts)
    if ext == ".xls":
        try:
            import xlrd
        except ImportError:
            parse_error = "缺少旧版 Excel 解析器 xlrd（可 pip install xlrd，或把文件另存为 .xlsx）"
            return None
        try:
            wb = xlrd.open_workbook(path)
            parts = []
            for sh in wb.sheets():
                rows = []
                for r in range(sh.nrows):
                    cells = [str(v).strip() for v in sh.row_values(r) if str(v).strip()]
                    if cells:
                        rows.append("\t".join(cells))
                if rows:
                    parts.append("## 工作表：%s\n\n%s" % (sh.name, "\n\n".join(rows)))
        except Exception as e:
            parse_error = "XLS 解析失败（%s）" % type(e).__name__
            return None
        if not parts:
            parse_error = "XLS 是空文件"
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
            parse_error = "PPTX 解析失败（%s）" % type(e).__name__
            return None
        if not parts:
            parse_error = "PPTX 中没有文字"
            return None
        return "\n\n".join(parts)
    parse_error = "不支持的文件类型"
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


def chunk_body(body, size=500, overlap=80):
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
