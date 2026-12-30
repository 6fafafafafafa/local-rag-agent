# -*- coding: utf-8 -*-
"""文档解析与切块：多格式转纯文本（表格保留列名语义、PDF 去页眉页脚）、按标题分节、按段落/句子切块、图片导出。"""
import csv
import hashlib
import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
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


# ---------- 表格：保留“列名：值”的行列语义 ----------

_NUM_CELL_RE = re.compile(r"^[-+]?\d+(\.\d+)?%?$")


def rows_to_text(rows, max_rows=2000):
    """把二维表格转成对检索友好的文本：每行输出“列名：值；列名：值”，首行作为表头。"""
    norm = [[("" if c is None else str(c)).strip() for c in r] for r in (rows or [])]
    norm = [r for r in norm if any(r)]
    if not norm:
        return ""
    header, data = None, norm
    first = norm[0]
    nonempty = [c for c in first if c]
    # 首行至少两个非空单元格，且不是纯数字行，才当作表头
    if len(nonempty) >= 2 and not all(_NUM_CELL_RE.match(c) for c in nonempty):
        header, data = first, norm[1:]
    out = []
    if header:
        if not data:
            out.append("；".join(c for c in header if c))
        for r in data[:max_rows]:
            pairs = []
            for i, v in enumerate(r):
                if v:
                    name = header[i] if i < len(header) and header[i] else "列%d" % (i + 1)
                    pairs.append("%s：%s" % (name, v))
            if pairs:
                out.append("；".join(pairs))
        if len(data) > max_rows:
            out.append("（表格较大，仅保留前 %d 行，共 %d 行）" % (max_rows, len(data)))
    else:
        for r in data[:max_rows]:
            out.append(" ".join(c for c in r if c))
        if len(data) > max_rows:
            out.append("（表格较大，仅保留前 %d 行，共 %d 行）" % (max_rows, len(data)))
    return "\n".join(out)


def _csv_to_text(raw):
    text = _decode_text(raw)
    if not text.strip():
        return ""
    first = text.splitlines()[0] if text.splitlines() else ""
    delim = "\t" if first.count("\t") > first.count(",") else ","
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except Exception:
        rows = [ln.split(delim) for ln in text.splitlines()]
    return rows_to_text(rows)


# ---------- PDF：去掉页码与跨页重复的页眉页脚 ----------

_PAGE_NUM_RES = (
    re.compile(r"^\s*[-—–]?\s*\d{1,4}\s*[-—–]?\s*$"),
    re.compile(r"^\s*第\s*\d+\s*页(?:\s*[,，/]?\s*共\s*\d+\s*页)?\s*$"),
    re.compile(r"^\s*\d+\s*/\s*\d+\s*$"),
)


def is_page_number(line):
    s = str(line or "").strip()
    return bool(s) and any(r.match(s) for r in _PAGE_NUM_RES)


def clean_pdf_pages(pages):
    """清理 PDF 各页文本：去掉纯页码行，以及出现在多数页面首行/尾行的重复页眉页脚。"""
    lines_per_page = []
    for t in pages:
        lines = [ln.strip() for ln in str(t or "").splitlines()]
        lines = [ln for ln in lines if ln and not is_page_number(ln)]
        lines_per_page.append(lines)
    n = len(lines_per_page)
    if n >= 3:
        repeated = []
        for idx in (0, -1):
            cnt = Counter()
            for lines in lines_per_page:
                if len(lines) >= 2:
                    cnt[lines[idx]] += 1
            for line, c in cnt.items():
                if line and c >= max(2, int(n * 0.6)):
                    repeated.append((idx, line))
        for idx, line in repeated:
            for lines in lines_per_page:
                if len(lines) < 2:
                    continue
                if idx == 0:
                    while len(lines) >= 2 and lines[0] == line:
                        lines.pop(0)
                else:
                    while len(lines) >= 2 and lines[-1] == line:
                        lines.pop()
    return ["\n".join(l) for l in lines_per_page]


# ---------- 文档内嵌图片导出 ----------

_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tiff", ".emf", ".wmf"}


def extract_images(path, out_dir):
    """把 docx / pptx / xlsx / pdf 中的内嵌图片导出到 out_dir，返回保存的文件路径列表。"""
    ext = os.path.splitext(path)[1].lower()
    os.makedirs(out_dir, exist_ok=True)
    saved = []
    if ext in (".docx", ".pptx", ".xlsx"):
        prefix = {".docx": "word/media/", ".pptx": "ppt/media/", ".xlsx": "xl/media/"}[ext]
        try:
            with zipfile.ZipFile(path) as z:
                names = sorted(n for n in z.namelist()
                               if n.startswith(prefix) and os.path.splitext(n)[1].lower() in _IMG_EXT)
                for i, n in enumerate(names, 1):
                    out = os.path.join(out_dir, "img_%03d%s" % (i, os.path.splitext(n)[1].lower()))
                    with open(out, "wb") as f:
                        f.write(z.read(n))
                    saved.append(out)
        except Exception:
            return saved
        return saved
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(path)
            k = 0
            for pi, page in enumerate(reader.pages, 1):
                try:
                    for img in page.images:
                        k += 1
                        ext2 = os.path.splitext(getattr(img, "name", "") or "")[1].lower()
                        if ext2 not in _IMG_EXT:
                            ext2 = ".png"
                        out = os.path.join(out_dir, "p%03d_img_%03d%s" % (pi, k, ext2))
                        with open(out, "wb") as f:
                            f.write(img.data)
                        saved.append(out)
                except Exception:
                    continue
        except Exception:
            return saved
    return saved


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
            text = _csv_to_text(f.read())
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
            body = root.find(ns + "body")
            blocks = []
            if body is not None:
                for child in body:
                    if child.tag == ns + "p":
                        t = "".join(n.text or "" for n in child.iter(ns + "t")).strip()
                        if t:
                            blocks.append(t)
                    elif child.tag == ns + "tbl":
                        rows = []
                        for tr in child.findall(ns + "tr"):
                            cells = ["".join(n.text or "" for n in tc.iter(ns + "t")).strip()
                                     for tc in tr.findall(ns + "tc")]
                            rows.append(cells)
                        tt = rows_to_text(rows)
                        if tt:
                            blocks.append(tt)
            if not blocks:
                for p in root.iter(ns + "p"):
                    t = "".join(n.text or "" for n in p.iter(ns + "t")).strip()
                    if t:
                        blocks.append(t)
            return "\n\n".join(blocks) or None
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
            pages = [pg.extract_text() or "" for pg in reader.pages]
        except Exception as e:
            parse_error = "PDF 解析失败（可能已加密或损坏：%s）" % type(e).__name__
            return None
        pages = clean_pdf_pages(pages)
        parts = []
        for i, t in enumerate(pages, 1):
            t = t.strip()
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
                    cells = ["" if c is None else str(c).strip() for c in row]
                    if any(cells):
                        rows.append(cells)
                tt = rows_to_text(rows)
                if tt:
                    parts.append("## 工作表：%s\n\n%s" % (ws.title, tt))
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
                    cells = [str(v).strip() for v in sh.row_values(r)]
                    if any(cells):
                        rows.append(cells)
                tt = rows_to_text(rows)
                if tt:
                    parts.append("## 工作表：%s\n\n%s" % (sh.name, tt))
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


_CN_HEAD_RES = (
    (re.compile(r"^第[一二三四五六七八九十百零〇\d]+[章篇]"), 1),
    (re.compile(r"^第[一二三四五六七八九十百零〇\d]+节"), 2),
    (re.compile(r"^[一二三四五六七八九十]+、"), 2),
    (re.compile(r"^\d+(\.\d+)+[\s、.．]"), 3),
)
_HEAD_END_PUNCT = ("。", "；", ";", "，", ",", "：", ":", "？", "?", "！", "!")


def plain_heading(line):
    """识别纯文本里的中文编号标题（第一章 / 第一节 / 一、 / 1.1 ），返回标题层级或 None。
    仅当行较短且不以句末标点结尾时生效，避免把正文列表误当标题。"""
    s = str(line or "").strip()
    if not s or len(s) > 30 or s.endswith(_HEAD_END_PUNCT):
        return None
    for pat, lvl in _CN_HEAD_RES:
        if pat.match(s):
            return lvl
    return None


def split_sections(text):
    """按 Markdown 标题或中文编号标题切段，返回 [(标题路径, 正文)]。"""
    sections = []
    stack = []
    buf = []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append((" > ".join(t for _, t in stack), body))

    for ln in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        lvl, title = None, ""
        if m:
            lvl, title = len(m.group(1)), m.group(2).strip()
        else:
            pl = plain_heading(ln)
            if pl:
                lvl, title = pl, ln.strip()
        if lvl:
            flush()
            buf = []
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
