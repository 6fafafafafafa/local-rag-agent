# -*- coding: utf-8 -*-
"""离线单元测试（不依赖 Ollama）：python -m unittest discover -s tests -v

覆盖：配置校验与热更新、解析（txt/GBK/csv/html）、切块与章节、检索结果预算裁剪、
历史清洗与查询改写、引用修正、路由、增量索引与取消、MCP 结果扁平化等。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="rag_unit_")
os.environ["RAG_DB"] = os.path.join(_TMP, "unit.db")
os.environ["RAG_CONFIG"] = os.path.join(_TMP, "config.json")
os.environ["RAG_NO_AUTO_INDEX"] = "1"
with open(os.environ["RAG_CONFIG"], "w", encoding="utf-8") as _f:
    json.dump({}, _f)

import rag  # noqa: E402
import mcp_client  # noqa: E402


def _fake_embed(texts, keep_alive="10m", evict_chat=False, progress=None, cancel=None):
    if cancel is not None and cancel.is_set():
        raise rag.IndexCancelled()
    out = []
    for t in texts:
        n = float(len(t) % 7 + 1)
        out.append([n, 1.0, 0.5, 0.25])
    if progress:
        progress(len(texts), len(texts))
    return out


class ConfigTest(unittest.TestCase):
    def test_validate_and_update(self):
        ok, err = rag.validate_config({"top_k": "8", "temperature": "0.5", "chunk_overlap": 80, "chunk_size": 500})
        self.assertEqual(err, [])
        self.assertEqual(ok["top_k"], 8)
        self.assertAlmostEqual(ok["temperature"], 0.5)
        _, err = rag.validate_config({"top_k": 0})
        self.assertTrue(any("top_k" in e for e in err))
        _, err = rag.validate_config({"chunk_overlap": 600, "chunk_size": 500})
        self.assertTrue(any("chunk_overlap" in e for e in err))
        _, err = rag.validate_config({"keep_alive": "abc"})
        self.assertTrue(any("keep_alive" in e for e in err))
        old = rag.TOP_K
        ok, res = rag.update_config({"top_k": 7, "audit_log": False})
        self.assertTrue(ok)
        self.assertEqual(rag.TOP_K, 7)
        self.assertFalse(rag.AUDIT_LOG)
        ok, err = rag.update_config({"unknown_key": 1})
        self.assertFalse(ok)
        self.assertIn("未知配置项", err)
        ok, _ = rag.update_config({"top_k": old, "audit_log": True})
        self.assertTrue(ok)
        with open(rag.CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["top_k"], old)
        self.assertIn("long_answer_chars", saved)

    def test_prompt_override(self):
        ok, _ = rag.update_config({"system_prompt": "自定义提示词"})
        self.assertTrue(ok)
        self.assertEqual(rag.SYSTEM_PROMPT, "自定义提示词")
        ok, _ = rag.update_config({"system_prompt": ""})
        self.assertTrue(ok)
        self.assertEqual(rag.SYSTEM_PROMPT, rag.BUILTIN_SYSTEM_PROMPT)


class ParseTest(unittest.TestCase):
    def test_parse_dirs(self):
        self.assertEqual(rag.parse_dirs(r"D:\a; E:\b；F:\c"), [os.path.abspath(r"D:\a"), os.path.abspath(r"E:\b"), os.path.abspath(r"F:\c")])
        self.assertEqual(rag.parse_dirs(["x"]), [os.path.abspath("x")])
        self.assertEqual(rag.parse_dirs("  "), [])

    def test_read_text_formats(self):
        d = tempfile.mkdtemp(dir=_TMP)
        p = os.path.join(d, "gbk.txt")
        with open(p, "wb") as f:
            f.write("中文 GBK 内容：试用期三个月".encode("gbk"))
        self.assertIn("试用期三个月", rag.read_text(p))
        p = os.path.join(d, "bom.md")
        with open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf" + "# 标题\n正文".encode("utf-8"))
        self.assertTrue(rag.read_text(p).startswith("# 标题"))
        p = os.path.join(d, "a.html")
        with open(p, "w", encoding="utf-8") as f:
            f.write("<html><head><style>x{}</style><script>bad()</script></head><body><h1>通知</h1><p>放假 7 天</p></body></html>")
        t = rag.read_text(p)
        self.assertIn("通知", t)
        self.assertIn("放假 7 天", t)
        self.assertNotIn("bad()", t)
        p = os.path.join(d, "a.csv")
        with open(p, "w", encoding="utf-8") as f:
            f.write("城市,住宿上限\n北京,650\n上海,600\n")
        t = rag.read_text(p)
        self.assertIn("城市：北京；住宿上限：650", t)
        self.assertIn("城市：上海；住宿上限：600", t)
        p = os.path.join(d, "conf.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"住宿上限": 650}')
        self.assertIn("住宿上限", rag.read_text(p))
        self.assertIn(".json", rag.SUPPORTED_EXT)
        self.assertIn(".yaml", rag.SUPPORTED_EXT)

    def test_table_pdf_and_heading_enhancements(self):
        # 表格：首行表头 + 每行“列名：值”
        rows = [["城市", "住宿上限", "餐补"], ["北京", "650", "120"], ["上海", "", "100"]]
        out = rag.rows_to_text(rows)
        self.assertIn("城市：北京；住宿上限：650；餐补：120", out)
        self.assertIn("城市：上海；餐补：100", out)
        self.assertNotIn("城市：城市", out)
        # 无表头的单列数据原样输出
        self.assertEqual(rag.rows_to_text([["a"], ["b"]]), "a\nb")
        # PDF：去掉页码与跨页重复页眉页脚
        pages = ["公司制度汇编\n第一章 总则\n正文一\n- 1 -",
                 "公司制度汇编\n第二章 考勤\n正文二\n- 2 -",
                 "公司制度汇编\n第三章 报销\n正文三\n- 3 -"]
        cleaned = rag.clean_pdf_pages(pages)
        self.assertTrue(all("公司制度汇编" not in t for t in cleaned))
        self.assertTrue(all("- 1 -" not in t and "- 2 -" not in t for t in cleaned))
        self.assertIn("第二章 考勤", cleaned[1])
        # 中文编号标题识别
        secs = rag.split_sections("第一章 总则\n\n内容A\n\n一、适用范围\n\n内容B\n\n1.1 细则\n\n内容C\n\n这是正文。\n不是标题")
        self.assertEqual([h for h, _ in secs],
                         ["第一章 总则", "第一章 总则 > 一、适用范围", "第一章 总则 > 一、适用范围 > 1.1 细则"])
        self.assertIsNone(rag.plain_heading("这是正文。"))
        # 内嵌图片导出（docx 的 word/media 下图片）
        d = tempfile.mkdtemp(dir=_TMP)
        import zipfile
        p = os.path.join(d, "t.docx")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("word/document.xml", "<w:document/>")
            z.writestr("word/media/image1.png", b"\x89PNG\r\n\x1a\nfake")
        out_dir = os.path.join(d, "imgs")
        saved = rag.extract_images(p, out_dir)
        self.assertEqual(len(saved), 1)
        self.assertTrue(os.path.isfile(saved[0]))
        self.assertTrue(saved[0].endswith("img_001.png"))

    def test_sections_and_chunks(self):
        text = "# 总则\n\n## 范围\n\n第一段。\n\n## 标准\n\n第二段。"
        secs = rag.split_sections(text)
        self.assertEqual([h for h, _ in secs], ["总则 > 范围", "总则 > 标准"])
        long_para = "句子一。句子二。句子三。句子四。"
        chunks = rag.chunk_body(long_para, size=10, overlap=3)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 20 for c in chunks))


class BudgetTest(unittest.TestCase):
    def test_clip_text(self):
        self.assertEqual(rag.clip_text("abc", 10), "abc")
        out = rag.clip_text("字" * 100, 20)
        self.assertIn("已截断", out)
        self.assertLess(len(out), 100)

    def test_format_sources_budget(self):
        chunks = [{"path": "/x/f%d.md" % i, "seq": i, "heading": "章节", "text": "内容" * 100} for i in range(8)]
        sources, seen = [], {}
        out = rag.format_sources(chunks, sources, seen, budget=600)
        self.assertLessEqual(len(out), 680)  # 预算 600 + 尾部说明
        self.assertLessEqual(len(sources), 8)
        self.assertIn("受上下文预算限制", out)
        # 同一片段重复出现时复用编号
        out2 = rag.format_sources(chunks[:1], sources, seen, budget=600)
        self.assertIn("[1]", out2)

    def test_trim_history(self):
        msgs = [{"role": "user", "content": "q"}] + [
            {"role": "tool", "content": "长" * 800, "tool_name": "t%d" % i} for i in range(3)]
        out = rag._trim_history(msgs, keep_recent=2, old_limit=100)
        self.assertIn("已压缩", out[1]["content"])
        self.assertEqual(len(out[2]["content"]), 800)
        self.assertEqual(len(msgs[1]["content"]), 800)  # 原列表未被修改

    def test_prepare_history(self):
        hist = [
            {"role": "user", "content": "问1" * 150},
            {"role": "assistant", "content": "答1[1][2]" + "x" * 400},
            {"role": "user", "content": "问2"},
            {"role": "assistant", "content": "答2 [3]"},
            {"role": "user", "content": "问3"},
            {"role": "assistant", "content": "答3"},
        ]
        out = rag._prepare_history(hist, max_turns=2, max_chars=900)
        self.assertLessEqual(len(out), 4)
        self.assertEqual(out[0]["role"], "user")
        for m in out:
            if m["role"] == "assistant":
                self.assertNotIn("[3]", m["content"])
        self.assertEqual(rag._prepare_history(None), [])
        self.assertEqual(rag._prepare_history(hist, max_turns=0), [])

    def test_rewrite_query(self):
        hist = [{"role": "user", "content": "新员工试用期是几个月？"}, {"role": "assistant", "content": "3 个月"}]
        self.assertIn("新员工试用期", rag.rewrite_query("那需要上哪些必修课？", hist))
        self.assertEqual(rag.rewrite_query("住宿标准是多少？", hist), "住宿标准是多少？")
        self.assertEqual(rag.rewrite_query("那呢？", []), "那呢？")

    def test_kw_score_boost(self):
        # 标题命中加权：同样正文，标题包含查询词的得分更高
        s_head = rag.kw_score("住宿标准", "住宿标准", "正文内容")
        s_plain = rag.kw_score("住宿标准", "其他", "正文内容")
        self.assertGreater(s_head, s_plain)
        # 数字关键词命中加权
        s_num = rag.kw_score("上限 650", "其他", "每晚上限 650 元")
        s_no = rag.kw_score("上限 650", "其他", "每晚上限 700 元")
        self.assertGreater(s_num, s_no)
        self.assertEqual(rag.kw_score("", "h", "t"), 0.0)

    def test_scope_ok(self):
        self.assertTrue(rag._scope_ok("差旅", "差旅报销标准是多少"))
        self.assertTrue(rag._scope_ok("运维", "那运维手册里的值班要求呢"))
        self.assertFalse(rag._scope_ok("差旅", "食堂午餐补贴每人每天多少元"))
        self.assertFalse(rag._scope_ok("", "食堂午餐补贴"))


class AnswerTest(unittest.TestCase):
    def test_strip_md_and_tidy(self):
        raw = "## 标题\n**重点** 内容\n- 项目一\n1. 第一\n[1]\n> 引用\n`code`"
        out = rag.tidy_answer(raw)
        self.assertNotIn("**", out)
        self.assertNotIn("#", out)
        self.assertIn("· 项目一", out)
        self.assertIn("1、第一", out)
        self.assertNotIn("[1]\n", out + "\n")

    def test_fix_citations(self):
        top = [
            {"path": "a.md", "seq": 0, "heading": "住宿", "text": "一线城市住宿每晚上限 600 元。"},
            {"path": "b.md", "seq": 0, "heading": "备份", "text": "数据库每天 01:30 做全量备份。"},
        ]
        ans, fixes = rag.fix_citations("一线城市住宿上限 600 元[2]。", top)
        self.assertIn("[1]", ans)
        self.assertNotIn("[2]", ans)
        self.assertEqual(fixes, 1)
        ans2, fixes2 = rag.fix_citations("一线城市住宿上限 600 元[1]。", top)
        self.assertEqual(ans2, "一线城市住宿上限 600 元[1]。")
        self.assertEqual(fixes2, 0)
        # 没有来源片段时（纯历史追问）不应报错
        self.assertEqual(rag.fix_citations("您刚才问的是试用期[1]。", []), ("您刚才问的是试用期[1]。", 0))

    def test_build_messages_long(self):
        top = [{"path": "a.md", "seq": 0, "heading": "h", "text": "t"}]
        m = rag.build_messages("问题", top)
        self.assertIn("120 字", m[0]["content"])
        m2 = rag.build_messages("问题", top, long_answer=True)
        self.assertIn(str(rag.LONG_ANSWER_CHARS), m2[0]["content"])
        self.assertIn("当前本机时间", m[0]["content"])
        m3 = rag.build_messages("问题", top, no_evidence=True)
        self.assertIn("不要用常识", m3[0]["content"])
        self.assertIn("资料库中没有找到相关内容", m3[0]["content"])

    def test_now_and_tools(self):
        now = rag._now_text()
        self.assertRegex(now, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} 星期[一二三四五六日]$")
        names = [t["function"]["name"] for t in rag.LOCAL_TOOLS]
        for n in ("search_docs", "list_files", "read_file", "get_time"):
            self.assertIn(n, names)
        props = rag.LOCAL_TOOLS[0]["function"]["parameters"]["properties"]
        self.assertIn("scope", props)

    def test_refusal_guard(self):
        # 拒答识别：允许带引用的短拒答；正常带引用的回答不算拒答
        self.assertTrue(rag._is_refusal("资料库中未找到关于食堂午餐补贴的金额信息（每人每天90元）[1]。"))
        self.assertTrue(rag._is_refusal("资料库中没有找到相关内容。"))
        self.assertFalse(rag._is_refusal("食堂午餐补贴为每人每天 37 元 [1]。"))
        self.assertFalse(rag._is_refusal("找不到发票的不予报销 [1]。"))
        # 强证据判定：问题关键词在片段中覆盖率高且片段含数字
        chunks = [
            {"heading": "正文", "text": "差旅报销标准：一线城市住宿每晚上限 650 元，餐费补贴每天 90 元。"},
            {"heading": "正文", "text": "食堂午餐补贴为每人每天 37 元，直接打入餐卡；夜宵补贴每次 23 元。"},
        ]
        idx = rag._strong_evidence("食堂午餐补贴每人每天多少元？", chunks)
        self.assertEqual(idx, 1)
        # 拒答题不应被判定为“有强证据”
        self.assertIsNone(rag._strong_evidence("公司年会在几月份举办？", chunks))
        self.assertIsNone(rag._strong_evidence("2027 年公司的营收目标是多少？", chunks))
        # 严格提示
        m = rag.build_messages("问题", [{"path": "a.md", "seq": 0, "heading": "h", "text": "t"}], strict=True)
        self.assertIn("不要回答“没有找到/未找到”", m[0]["content"])


class IntentTest(unittest.TestCase):
    """问题分流：闲聊/时间/通用对话不应被扯到资料库检索上。"""

    def test_classify(self):
        c = lambda q: rag.classify_question(q, mode="rules")
        for q in ("下午好", "晚上好！", "你好", "谢谢", "你是谁", "你能做什么", "再见", "你好呀", "下午好！"):
            self.assertEqual(c(q), "smalltalk", q)
        for q in ("现在几点了？", "今天几号", "今天星期几", "现在是什么时间", "今年是哪年",
                  "今天星期几呢？", "请问现在几点了", "今天几号啊"):
            self.assertEqual(c(q), "time", q)
        # 整句匹配：带其他请求的复合句不能被时间/问候规则截断
        for q in ("今天星期几，帮我翻译一下这句话", "今天几号，顺便讲个笑话", "现在几点，顺便写首诗",
                  "你好，帮我翻译一下这句话", "下午好，帮我写一段自我介绍"):
            self.assertEqual(c(q), "general", q)
        # 复合句里若还有资料域词/其他工具词，仍走检索与工具
        self.assertEqual(c("今天几号，顺便说说报销标准"), "rag")
        self.assertEqual(c("今天星期几，清远天气怎么样"), "rag")
        for q in ("讲个笑话", "1+1 等于几", "写一首关于春天的诗", "什么是 RAG", "陪我聊聊天"):
            self.assertEqual(c(q), "general", q)
        for q in ("你好，报销标准是什么？", "一线城市出差住宿每晚上限是多少元？", "公司年会在几月份举办？",
                  "CEO 的生日是哪天？", "清远今天天气怎么样？", "帮我查一下员工 E1002 的部门和年假余额",
                  "培训从几号开始？", "我刚才问的是什么问题？"):
            self.assertEqual(c(q), "rag", q)

    def test_hybrid_gate(self):
        from unittest import mock
        old_mode = rag.ROUTE_MODE
        try:
            rag.ROUTE_MODE = "hybrid"
            with mock.patch.object(rag, "_route_top", return_value=(0.65, 0.1)):
                self.assertEqual(rag.classify_question("什么是 RAG"), "rag")
            with mock.patch.object(rag, "_route_top", return_value=(0.47, 0.4)):
                self.assertEqual(rag.classify_question("什么是 RAG"), "rag")
            with mock.patch.object(rag, "_route_top", return_value=(0.47, 0.1)):
                self.assertEqual(rag.classify_question("如何学习编程"), "general")
            with mock.patch.object(rag, "_route_top", return_value=(0.30, 0.0)):
                self.assertEqual(rag.classify_question("讲个笑话"), "general")
            # 规则命中的问题直接定类，不做相似度判断
            with mock.patch.object(rag, "_route_top", side_effect=AssertionError("不应调用")):
                self.assertEqual(rag.classify_question("报销标准是什么"), "rag")
                self.assertEqual(rag.classify_question("下午好"), "smalltalk")
                self.assertEqual(rag.classify_question("今天几号"), "time")
        finally:
            rag.ROUTE_MODE = old_mode

    def test_route_extra_words(self):
        old = rag.CONFIG
        try:
            ok, res = rag.update_config({"route_extra_doc_words": "量子力学", "route_extra_chat_words": ""})
            self.assertTrue(ok, res)
            self.assertEqual(rag.classify_question("什么是量子力学", mode="rules"), "rag")
            # 强制通用词优先于资料词
            ok, res = rag.update_config({"route_extra_doc_words": "笑话", "route_extra_chat_words": "笑话"})
            self.assertTrue(ok, res)
            self.assertEqual(rag.classify_question("讲个笑话", mode="rules"), "general")
            ok, res = rag.update_config({"route_extra_doc_words": "", "route_extra_chat_words": ""})
            self.assertTrue(ok, res)
            ok, err = rag.update_config({"route_mode": "bad"})
            self.assertFalse(ok)
            self.assertIn("route_mode", err)
            ok, err = rag.update_config({"route_sim_threshold": 0.1})
            self.assertFalse(ok)
            self.assertIn("route_sim_threshold", err)
        finally:
            rag.apply_config(old)
            with open(rag.CONFIG_PATH, "w", encoding="utf-8") as f:
                import json
                json.dump(old, f, ensure_ascii=False, indent=2)

    def test_embed_query_cache(self):
        from unittest import mock
        calls = []

        def fake(texts, **kw):
            calls.append(list(texts))
            return [[1.0, 0.0]]

        old_cache, old_order = dict(rag._QV_CACHE), list(rag._QV_CACHE_ORDER)
        try:
            with mock.patch.object(rag, "embed", side_effect=fake):
                a = rag._embed_query("缓存测试问题")
                b = rag._embed_query("缓存测试问题")
            self.assertEqual(len(calls), 1)
            self.assertEqual(list(a), list(b))
        finally:
            rag._QV_CACHE.clear()
            rag._QV_CACHE.update(old_cache)
            rag._QV_CACHE_ORDER[:] = old_order

    def test_local_replies(self):
        ans = rag._time_reply()
        self.assertIn("星期", ans)
        self.assertIn(":", ans)
        self.assertIn("点", ans)
        for q in ("下午好", "谢谢", "你是谁", "好的"):
            r = rag._smalltalk_reply(q)
            self.assertTrue(r)
            self.assertNotIn("资料库中没有找到", r)
            self.assertNotIn("[1]", r)
        self.assertIn("下午好", rag._smalltalk_reply("下午好"))

    def test_doc_question_guard(self):
        self.assertTrue(rag._looks_like_doc_question("公司年会在几月份举办？"))
        self.assertTrue(rag._looks_like_doc_question("CEO 的生日是哪天？"))
        self.assertFalse(rag._looks_like_doc_question("讲个笑话"))
        self.assertFalse(rag._looks_like_doc_question("1+1 等于几"))

    def test_chat_prompt_override(self):
        old = rag.CONFIG
        try:
            ok, res = rag.update_config({"chat_system_prompt": "自定义通用提示词"})
            self.assertTrue(ok, res)
            self.assertEqual(rag.CHAT_SYSTEM_PROMPT, "自定义通用提示词")
        finally:
            rag.apply_config(old)
            with open(rag.CONFIG_PATH, "w", encoding="utf-8") as f:
                import json
                json.dump(old, f, ensure_ascii=False, indent=2)


class IndexTest(unittest.TestCase):
    def setUp(self):
        self._old_db = rag.DB_PATH
        self._old_embed = rag.embed
        self.db = os.path.join(_TMP, "idx_%s.db" % self._testMethodName)
        if os.path.exists(self.db):
            os.remove(self.db)
        rag.DB_PATH = self.db
        rag.embed = _fake_embed
        self.docs = tempfile.mkdtemp(dir=_TMP)

    def tearDown(self):
        rag.DB_PATH = self._old_db
        rag.embed = self._old_embed

    def _write(self, name, text):
        p = os.path.join(self.docs, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_incremental_and_pending(self):
        self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 650 元。")
        self._write("b.md", "# 流程\n\n## 报销\n\n出差结束后 25 个自然日内提交。")
        res = rag.index_dir(self.docs, log=lambda m: None)
        self.assertTrue(res["ok"])
        self.assertEqual(res["added"], 2)
        info = rag.db_info()
        self.assertEqual(len(info["docs"]), 2)
        self.assertEqual(info["dirs"], [self.docs])
        self.assertEqual(rag.pending_changes()["total"], 0)

        res = rag.index_dir(self.docs, log=lambda m: None)
        self.assertTrue(res["ok"])
        self.assertEqual(res["added"], 0)  # 无变化

        p = self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 700 元。")
        os.utime(p, (os.path.getmtime(p) + 5, os.path.getmtime(p) + 5))
        self._write("c.txt", "新增文件：值班补贴每天 300 元。")
        os.remove(os.path.join(self.docs, "b.md"))
        pend = rag.pending_changes()
        self.assertEqual((pend["added"], pend["modified"], pend["removed"]), (1, 1, 1))
        det = rag.pending_changes(detail=True)
        self.assertEqual([os.path.basename(p) for p in det["added_paths"]], ["c.txt"])
        self.assertEqual([os.path.basename(p) for p in det["modified_paths"]], ["a.md"])
        self.assertEqual([os.path.basename(p) for p in det["removed_paths"]], ["b.md"])

        res = rag.index_dir(self.docs, log=lambda m: None)
        self.assertTrue(res["ok"])
        self.assertEqual(res["added"], 2)
        self.assertEqual(res["removed"], 1)
        self.assertEqual(len(rag.db_info()["docs"]), 2)

        hits = rag.retrieve("住宿上限", k=2)
        self.assertTrue(hits)
        self.assertIn("a.md", [os.path.basename(h["path"]) for h in hits])

    def test_cancel_before_start(self):
        self._write("a.md", "# 标题\n\n内容")
        ev = threading.Event()
        ev.set()
        res = rag.index_dir(self.docs, cancel=ev, log=lambda m: None)
        self.assertTrue(res["cancelled"])
        self.assertFalse(res["ok"])
        self.assertEqual(len(rag.db_info()["docs"]), 0)

    def test_cancel_during_embed_keeps_db(self):
        self._write("a.md", "# 标题\n\n原始内容")
        self.assertTrue(rag.index_dir(self.docs, log=lambda m: None)["ok"])

        def embed_cancel(texts, keep_alive="10m", evict_chat=False, progress=None, cancel=None):
            raise rag.IndexCancelled()

        rag.embed = embed_cancel
        self._write("b.md", "# 标题\n\n新内容")
        os.remove(os.path.join(self.docs, "a.md"))
        res = rag.index_dir(self.docs, log=lambda m: None)
        self.assertTrue(res["cancelled"])
        info = rag.db_info()
        self.assertEqual(len(info["docs"]), 1)
        self.assertEqual(os.path.basename(info["docs"][0]), "a.md")

    def test_route_and_list(self):
        self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 650 元。")
        rag.index_dir(self.docs, log=lambda m: None)
        hit = rag.route_question("索引目录是哪里？")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "dir")
        self.assertIn(self.docs, hit[1])
        hit = rag.route_question("列出所有资料文件")
        self.assertEqual(hit[0], "list")
        self.assertIn("a.md", hit[1])
        self.assertIsNone(rag.route_question("住宿上限是多少？"))


class McpClientTest(unittest.TestCase):
    def test_flatten_and_names(self):
        self.assertEqual(mcp_client._flatten_result({"content": [{"type": "text", "text": "hi"}]}), "hi")
        self.assertIn("没有返回", mcp_client._flatten_result({"content": []}))
        self.assertEqual(mcp_client._flatten_result({"content": [{"type": "resource", "resource": {"uri": "u"}}]}), "u")
        srv = mcp_client.MCPServer("demo", "python")
        self.assertEqual(srv.timeout, 30)
        self.assertFalse(srv.alive())


class EmbedQueryTest(unittest.TestCase):
    def setUp(self):
        self._old_embed = rag.embed
        self._old_mem = rag._available_phys_mb
        rag._QV_CACHE.clear()
        del rag._QV_CACHE_ORDER[:]

    def tearDown(self):
        rag.embed = self._old_embed
        rag._available_phys_mb = self._old_mem
        rag._QV_CACHE.clear()
        del rag._QV_CACHE_ORDER[:]

    def _fake(self, calls, fail_first=False):
        def fn(texts, keep_alive="10m", evict_chat=False, progress=None, cancel=None):
            calls.append(evict_chat)
            if fail_first and not evict_chat:
                raise RuntimeError("oom")
            return [[1.0, 0.0, 0.0]]
        return fn

    def test_high_memory_keeps_chat_loaded(self):
        calls = []
        rag.embed = self._fake(calls)
        rag._available_phys_mb = lambda: 8000.0
        self.assertEqual(rag._embed_query("问题A"), [1.0, 0.0, 0.0])
        self.assertEqual(calls, [False])
        # 第二次同一问题命中缓存，不再调用 embed
        rag._embed_query("问题A")
        self.assertEqual(calls, [False])

    def test_low_memory_evicts_chat(self):
        calls = []
        rag.embed = self._fake(calls)
        rag._available_phys_mb = lambda: 800.0
        rag._embed_query("问题B")
        self.assertEqual(calls, [True])

    def test_fallback_to_evict_on_error(self):
        calls = []
        rag.embed = self._fake(calls, fail_first=True)
        rag._available_phys_mb = lambda: 8000.0
        self.assertEqual(rag._embed_query("问题C"), [1.0, 0.0, 0.0])
        self.assertEqual(calls, [False, True])

    def test_available_mem_positive(self):
        self.assertGreater(rag._available_phys_mb(), 0.0)


class SecurityTest(unittest.TestCase):
    def test_ignore_patterns(self):
        from ragcore import security
        pats = security.parse_patterns(security.DEFAULT_IGNORE_PATTERNS)
        for n in ("server.key", "cert.pem", ".env", ".env.local", "id_rsa", "db_password.txt", "my_secret.json"):
            self.assertTrue(security.is_ignored(n, pats), n)
        for n in ("员工手册.md", "差旅制度.docx", "保密协议.txt"):
            self.assertFalse(security.is_ignored(n, pats), n)
        self.assertFalse(security.is_ignored("a.key", []))

    def test_mask_text(self):
        from ragcore import security
        s = security.mask_text("我的手机 13812345678，身份证 440105199001011234，token github_pat_ABCdef123456，password=abc123")
        self.assertNotIn("13812345678", s)
        self.assertNotIn("440105199001011234", s)
        self.assertNotIn("github_pat_ABCdef123456", s)
        self.assertNotIn("abc123", s)
        self.assertIn("password=***", s)
        self.assertEqual(security.mask_text("普通问题：住宿标准是多少？"), "普通问题：住宿标准是多少？")

    def test_audit_rotation(self):
        from ragcore import security
        d = tempfile.mkdtemp(dir=_TMP)
        for i in range(6):
            security.audit_write(d, "ask", {"question": "问题 %d 13800001111" % i}, enabled=True, mask=True, max_bytes=300)
        files = os.listdir(d)
        self.assertIn("audit.log", files)
        self.assertIn("audit.log.1", files)
        with open(os.path.join(d, "audit.log"), "r", encoding="utf-8") as f:
            tail = f.read()
        self.assertNotIn("13800001111", tail)
        self.assertIn("***", tail)
        security.audit_write(d, "ask", {"question": "x"}, enabled=False, mask=True, max_bytes=300)


class StoreTest(unittest.TestCase):
    def test_migrate_legacy_schema(self):
        import sqlite3
        from ragcore import store
        db = os.path.join(_TMP, "legacy.db")
        if os.path.exists(db):
            os.remove(db)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, mtime REAL, sha TEXT, chunk_count INTEGER DEFAULT 0)")
        con.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER NOT NULL, seq INTEGER NOT NULL, heading TEXT, text TEXT NOT NULL, vec BLOB NOT NULL)")
        con.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO docs(path, mtime, sha, chunk_count) VALUES('a.md', 1.0, 's', 0)")
        con.commit()
        con.close()
        c2 = store.connect(db)
        cols = [r[1] for r in c2.execute("PRAGMA table_info(docs)")]
        self.assertIn("size", cols)
        self.assertEqual(c2.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
        tables = {r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"sessions", "messages"} <= tables)
        c2.close()
        # 再次打开不会重复迁移/报错
        c3 = store.connect(db)
        self.assertEqual(c3.execute("SELECT COUNT(*) FROM docs").fetchone()[0], 1)
        c3.close()


class IndexMaintenanceTest(unittest.TestCase):
    def setUp(self):
        self._old_db = rag.DB_PATH
        self._old_embed = rag.embed
        self._old_unload = rag.unload
        self.db = os.path.join(_TMP, "maint_%s.db" % self._testMethodName)
        if os.path.exists(self.db):
            os.remove(self.db)
        rag.DB_PATH = self.db
        rag.embed = _fake_embed
        rag.unload = lambda m: None
        rag.clear_cache()
        self.docs = tempfile.mkdtemp(dir=_TMP)

    def tearDown(self):
        rag.DB_PATH = self._old_db
        rag.embed = self._old_embed
        rag.unload = self._old_unload
        rag.clear_cache()

    def _write(self, name, text):
        p = os.path.join(self.docs, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_ignore_and_fast_skip(self):
        self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 650 元。")
        self._write("server.key", "SECRET KEY MATERIAL")
        res = rag.index_dir(self.docs, log=lambda m: None)
        self.assertTrue(res["ok"])
        self.assertEqual(res["added"], 1)
        self.assertEqual([os.path.basename(p) for p in rag.db_info()["docs"]], ["a.md"])

        # 未变化的文件走 mtime/size 快速路径，不再读取内容计算 SHA1
        orig = rag.sha1_file

        def _boom(path):
            raise AssertionError("unchanged file should not be hashed: " + path)

        rag.sha1_file = _boom
        try:
            res = rag.index_dir(self.docs, log=lambda m: None)
            self.assertTrue(res["ok"])
            self.assertEqual(res["added"], 0)
        finally:
            rag.sha1_file = orig

    def test_reindex_and_remove_single_file(self):
        p = self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 650 元。")
        self._write("b.md", "# 流程\n\n## 报销\n\n出差结束后 25 个自然日内提交。")
        rag.index_dir(self.docs, log=lambda m: None)
        hits = rag.retrieve("住宿上限", k=3)
        self.assertTrue(hits)
        self.assertEqual(len(rag.db_info()["docs"]), 2)

        # 修改 a.md 后单文件重索引：只更新这一个文件，b.md 保持不动
        self._write("a.md", "# 制度\n\n## 住宿\n\n一线城市每晚上限 800 元。")
        res = rag.reindex_file(p)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["chunks"], 1)
        self.assertEqual(rag.pending_changes()["total"], 0)
        hits = rag.retrieve("住宿上限 800", k=3)
        self.assertTrue(any("800" in h["text"] for h in hits))

        # 移除 b.md：知识库剩 1 个文件，磁盘文件仍在
        b = os.path.join(self.docs, "b.md")
        res = rag.remove_doc("b.md")   # 支持用唯一文件名
        self.assertTrue(res["ok"], res)
        self.assertEqual([os.path.basename(x) for x in rag.db_info()["docs"]], ["a.md"])
        self.assertTrue(os.path.exists(b))
        self.assertFalse(rag.remove_doc("not-exist.md")["ok"])
        self.assertTrue(rag.pending_changes()["added"] >= 1)   # b.md 仍在磁盘，提示可重新索引

    def test_reindex_rejects_ignored_or_unknown(self):
        p = self._write("secret.key", "abc")
        self.assertFalse(rag.reindex_file(p)["ok"])
        self.assertFalse(rag.reindex_file(os.path.join(self.docs, "nope.md"))["ok"])


class SessionTest(unittest.TestCase):
    def test_session_crud(self):
        from ragcore import sessions
        db = os.path.join(_TMP, "sess_%s.db" % self._testMethodName)
        if os.path.exists(db):
            os.remove(db)
        s = sessions.create_session(db)
        self.assertEqual(s["title"], "新对话")
        self.assertTrue(sessions.add_message(db, s["id"], "user", "一线城市住宿标准是多少？"))
        self.assertTrue(sessions.add_message(db, s["id"], "assistant", "650 元 [1]。", [{"n": 1, "file": "a.md"}]))
        got = sessions.get_session(db, s["id"])
        self.assertEqual(len(got["messages"]), 2)
        self.assertEqual(got["title"], "一线城市住宿标准是多少？")
        self.assertEqual(got["messages"][1]["sources"][0]["file"], "a.md")
        sessions.rename_session(db, s["id"], "住宿标准")
        self.assertEqual(sessions.get_session(db, s["id"])["title"], "住宿标准")
        lst = sessions.list_sessions(db)
        self.assertEqual(len(lst), 1)
        self.assertEqual(lst[0]["messages"], 2)
        sessions.delete_session(db, s["id"])
        self.assertIsNone(sessions.get_session(db, s["id"]))
        self.assertEqual(sessions.list_sessions(db), [])
        self.assertFalse(sessions.add_message(db, 9999, "user", "x"))


class WebSecurityTest(unittest.TestCase):
    def test_api_token_and_origin_guard(self):
        import urllib.error
        import urllib.request
        import webui
        srv, port = webui.start_server(0, None)
        base = "http://127.0.0.1:%d" % port
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        tok = webui.TOKEN
        try:
            with op.open(base + "/", timeout=10) as r:
                html = r.read().decode("utf-8")
            self.assertIn(tok, html)
            self.assertNotIn("__RAG_TOKEN__", html)

            def call(path, data=None, headers=None):
                h = dict(headers or {})
                body = None
                if data is not None:
                    body = json.dumps(data).encode("utf-8")
                    h.setdefault("Content-Type", "application/json")
                req = urllib.request.Request(base + path, data=body, headers=h)
                try:
                    with op.open(req, timeout=10) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, {}

            self.assertEqual(call("/api/status")[0], 401)
            self.assertEqual(call("/api/status", headers={"X-RAG-Token": "wrong"})[0], 401)
            code, st = call("/api/status", headers={"X-RAG-Token": tok})
            self.assertEqual(code, 200)
            self.assertIn("library", st)
            self.assertIn("cache", st)
            code, cg = call("/api/config", headers={"X-RAG-Token": tok})
            self.assertEqual(code, 200)
            self.assertEqual(cg["config"]["cloud_api_key"], "")
            self.assertIn("cloud_api_key_set", cg["config"])
            code, libs = call("/api/libraries", headers={"X-RAG-Token": tok})
            self.assertEqual(code, 200)
            self.assertTrue(libs["ok"])
            self.assertTrue(any(x["id"] == "default" for x in libs["libraries"]))
            code, baks = call("/api/backups", headers={"X-RAG-Token": tok})
            self.assertEqual(code, 200)
            self.assertTrue(baks["ok"])
            self.assertEqual(call("/api/sessions", {"action": "create"}, {"X-RAG-Token": tok, "Origin": "http://evil.example"})[0], 403)
            code, res = call("/api/sessions", {"action": "create"}, {"X-RAG-Token": tok, "Origin": base})
            self.assertEqual(code, 200)
            sid = res["session"]["id"]
            self.assertEqual(call("/api/sessions", {"action": "delete", "id": sid}, {"X-RAG-Token": tok})[0], 200)
        finally:
            srv.shutdown()


class CacheTest(unittest.TestCase):
    def _fresh_db(self):
        from ragcore import store
        db = os.path.join(_TMP, "cache_%s.db" % self._testMethodName)
        for suf in ("", "-wal", "-shm"):
            try:
                os.remove(db + suf)
            except OSError:
                pass
        con = store.connect(db)
        con.close()
        return db

    def test_exact_hit_sig_and_ttl(self):
        from ragcore import cache, store
        db = self._fresh_db()
        sig = "sigA"
        self.assertTrue(cache.cache_put(db, "一线城市住宿标准是多少？", "650 元 [1]。",
                                        [{"n": 1, "file": "a.md"}], ["search_docs"], sig,
                                        embedding=[1.0, 0.0, 0.0], max_size=3))
        # 标点/空白/大小写差异仍算同一问题
        hit = cache.cache_get(db, "一线城市 住宿标准是多少", sig, ttl=3600)
        self.assertIsNotNone(hit)
        self.assertTrue(hit["exact"])
        self.assertEqual(hit["answer"], "650 元 [1]。")
        self.assertEqual(hit["sources"][0]["file"], "a.md")
        st = cache.cache_stats(db)
        self.assertEqual((st["count"], st["hits"]), (1, 1))
        # 指纹不同（索引或模型变了）不命中
        self.assertIsNone(cache.cache_get(db, "一线城市住宿标准是多少？", "sigB", ttl=3600))
        # 超过 TTL 不命中（精确与相似都不命中）
        con = store.connect(db)
        con.execute("UPDATE answer_cache SET created_at = created_at - 7200")
        con.commit()
        con.close()
        self.assertIsNone(cache.cache_get(db, "一线城市住宿标准是多少？", sig, ttl=60))
        self.assertIsNone(cache.cache_get(db, "一线城市出差住宿上限？", sig, ttl=60,
                                          embed_fn=lambda q: [1.0, 0.0, 0.0], sim=0.9))

    def test_similar_question_and_embed_only_when_needed(self):
        from ragcore import cache
        db = self._fresh_db()
        sig = "s"
        cache.cache_put(db, "一线城市住宿标准是多少？", "650 元 [1]。", [], [], sig, embedding=[1.0, 0.0, 0.0])
        calls = []

        def emb(q):
            calls.append(q)
            return [1.0, 0.0, 0.0]

        # 精确命中时不调用 embed_fn（避免加载向量模型）
        hit = cache.cache_get(db, "一线城市住宿标准是多少", sig, ttl=3600, embed_fn=emb, sim=0.9)
        self.assertTrue(hit and hit["exact"])
        self.assertEqual(calls, [])
        # 相似问命中
        hit = cache.cache_get(db, "一线城市出差住宿上限？", sig, ttl=3600,
                              embed_fn=lambda q: [0.98, 0.05, 0.0], sim=0.9)
        self.assertIsNotNone(hit)
        self.assertFalse(hit["exact"])
        self.assertGreaterEqual(hit["sim"], 0.9)
        self.assertEqual(hit["matched"], "一线城市住宿标准是多少？")
        # 阈值过高 / 向量不相似 → 未命中
        self.assertIsNone(cache.cache_get(db, "一线城市出差住宿上限？", sig, ttl=3600,
                                          embed_fn=lambda q: [0.98, 0.05, 0.0], sim=0.999))
        self.assertIsNone(cache.cache_get(db, "一线城市出差住宿上限？", sig, ttl=3600,
                                          embed_fn=lambda q: [0.0, 1.0, 0.0], sim=0.9))
        # sim=0 时只做精确匹配，不调用 embed_fn
        calls.clear()
        self.assertIsNone(cache.cache_get(db, "别的问题", sig, ttl=3600, embed_fn=emb, sim=0.0))
        self.assertEqual(calls, [])

    def test_overwrite_trim_and_clear(self):
        from ragcore import cache
        db = self._fresh_db()
        cache.cache_put(db, "重复问题", "旧答案", [], [], "s")
        cache.cache_put(db, "重复问题", "新答案", [], [], "s")
        self.assertEqual(cache.cache_stats(db)["count"], 1)
        self.assertEqual(cache.cache_get(db, "重复问题", "s", ttl=3600)["answer"], "新答案")
        for i in range(5):
            cache.cache_put(db, "问题%d" % i, "答案%d" % i, [], [], "s", max_size=3)
        self.assertEqual(cache.cache_stats(db)["count"], 3)
        self.assertIsNone(cache.cache_get(db, "问题0", "s", ttl=3600))
        self.assertIsNotNone(cache.cache_get(db, "问题4", "s", ttl=3600))
        self.assertEqual(cache.cache_clear(db), 3)
        self.assertEqual(cache.cache_stats(db)["count"], 0)

    def test_agent_stream_serves_from_cache(self):
        from ragcore import cache
        old_cache = rag.ANSWER_CACHE
        try:
            rag.ANSWER_CACHE = True
            rag.clear_answer_cache()
            sig = rag.cache_sig()
            src = {"n": 1, "file": "a.md", "path": os.path.join(_TMP, "a.md"), "heading": "差旅",
                   "seq": 0, "text": "一线城市 650 元", "score": 0.9, "kw": 0.8}
            cache.cache_put(rag.DB_PATH, "一线城市住宿标准是多少？", "650 元 [1]。", [src], ["search_docs"], sig)
            evs = list(rag.agent_stream("一线城市 住宿标准是多少"))
            types = [e["type"] for e in evs]
            self.assertIn("final", types)
            fin = [e for e in evs if e["type"] == "final"][0]
            self.assertTrue(fin.get("cached"))
            self.assertTrue(fin.get("cache_exact"))
            self.assertEqual(fin["answer"], "650 元 [1]。")
            srcs = [e for e in evs if e["type"] == "sources"]
            self.assertTrue(srcs and srcs[0].get("cached"))
            self.assertTrue(any("命中回答缓存" in (e.get("message") or "") for e in evs if e["type"] == "status"))
            # 有历史对话时不走缓存
            self.assertFalse(bool(rag._prepare_history([])))
        finally:
            rag.ANSWER_CACHE = old_cache
            rag.clear_answer_cache()


class BackupTest(unittest.TestCase):
    def setUp(self):
        from ragcore import store
        self.base = tempfile.mkdtemp(prefix="rag_bak_", dir=_TMP)
        self.db = os.path.join(self.base, "rag.db")
        con = store.connect(self.db)
        con.execute("INSERT INTO docs(path, mtime, sha, chunk_count, size) VALUES(?,?,?,?,?)",
                    ("/x/a.md", 1.0, "h", 1, 10))
        con.execute("INSERT INTO chunks(doc_id, seq, heading, text, vec) VALUES(1, 0, '章节', '内容', ?)",
                    (b"\x00\x00\x80\x3f",))
        con.commit()
        con.close()
        self.cfg = os.path.join(self.base, "config.json")
        with open(self.cfg, "w", encoding="utf-8") as f:
            json.dump({"top_k": 5, "mark": "orig"}, f)
        self.logdir = os.path.join(self.base, "logs")
        os.makedirs(self.logdir)
        with open(os.path.join(self.logdir, "audit.log"), "w", encoding="utf-8") as f:
            f.write("x\n")

    def test_create_list_and_restore(self):
        from ragcore import backup, store
        res = backup.create_backup(self.base, self.db, self.cfg, self.logdir)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertTrue(os.path.isfile(res["path"]))
        self.assertEqual((res["manifest"]["docs"], res["manifest"]["chunks"]), (1, 1))
        lst = backup.list_backups(self.base)
        self.assertEqual(len(lst), 1)
        self.assertEqual(lst[0]["name"], res["name"])
        self.assertEqual(lst[0]["docs"], 1)
        # 改坏当前库与配置
        con = store.connect(self.db)
        con.execute("DELETE FROM chunks")
        con.execute("DELETE FROM docs")
        con.commit()
        con.close()
        with open(self.cfg, "w", encoding="utf-8") as f:
            json.dump({"top_k": 9}, f)
        # 只恢复知识库：配置保持不变，旧库留 .bak 文件
        r2 = backup.restore_backup(self.base, self.db, self.cfg, res["name"], restore_config=False)
        self.assertTrue(r2["ok"], r2.get("error"))
        self.assertEqual((r2["docs"], r2["chunks"]), (1, 1))
        self.assertFalse(r2["restored_config"])
        with open(self.cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["top_k"], 9)
        self.assertTrue(any(n.startswith("rag.db.bak_") for n in os.listdir(self.base)))
        # 再破坏，然后连同配置一起恢复（传绝对路径也支持）
        con = store.connect(self.db)
        con.execute("DELETE FROM docs")
        con.commit()
        con.close()
        r3 = backup.restore_backup(self.base, self.db, self.cfg, res["path"], restore_config=True)
        self.assertTrue(r3["ok"], r3.get("error"))
        self.assertTrue(r3["restored_config"])
        self.assertEqual(r3["docs"], 1)
        with open(self.cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["mark"], "orig")
        self.assertTrue(any(n.startswith("config.json.bak_") for n in os.listdir(self.base)))

    def test_reject_bad_archives(self):
        import zipfile
        from ragcore import backup
        # 包含白名单外的文件
        p1 = os.path.join(self.base, "evil.zip")
        with zipfile.ZipFile(p1, "w") as z:
            z.writestr("rag.db", b"x")
            z.writestr("evil.txt", b"x")
        r = backup.restore_backup(self.base, self.db, self.cfg, p1)
        self.assertFalse(r["ok"])
        self.assertIn("未知文件", r["error"])
        # 不是 zip
        p2 = os.path.join(self.base, "bad.zip")
        with open(p2, "wb") as f:
            f.write(b"not a zip")
        r = backup.restore_backup(self.base, self.db, self.cfg, p2)
        self.assertFalse(r["ok"])
        self.assertIn("有效的备份", r["error"])
        # 缺少 rag.db
        p3 = os.path.join(self.base, "empty.zip")
        with zipfile.ZipFile(p3, "w") as z:
            z.writestr("manifest.json", "{}")
        r = backup.restore_backup(self.base, self.db, self.cfg, p3)
        self.assertFalse(r["ok"])
        self.assertIn("没有 rag.db", r["error"])
        # 不存在的备份
        self.assertFalse(backup.restore_backup(self.base, self.db, self.cfg, "nope.zip")["ok"])
        # 数据库损坏
        p4 = os.path.join(self.base, "corrupt.zip")
        with zipfile.ZipFile(p4, "w") as z:
            z.writestr("rag.db", b"garbage-not-sqlite")
        r = backup.restore_backup(self.base, self.db, self.cfg, p4)
        self.assertFalse(r["ok"])


class LibraryTest(unittest.TestCase):
    def setUp(self):
        from ragcore import store
        self.base = tempfile.mkdtemp(prefix="rag_lib_", dir=_TMP)
        self.default_db = os.path.join(self.base, "rag.db")
        con = store.connect(self.default_db)
        con.close()

    def test_create_switch_rename_delete(self):
        from ragcore import libraries as L
        r = L.create_library(self.base, "财务资料", self.default_db)
        self.assertTrue(r["ok"], r.get("error"))
        lid = r["library"]["id"]
        path = r["library"]["path"]
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(path.startswith(os.path.join(self.base, "libraries")))
        # 重名 / 空名 / 过长
        self.assertFalse(L.create_library(self.base, "财务资料", self.default_db)["ok"])
        self.assertFalse(L.create_library(self.base, "   ", self.default_db)["ok"])
        self.assertFalse(L.create_library(self.base, "x" * 41, self.default_db)["ok"])
        # 不同名称但英文 slug 相同时，自动加后缀，不会互相覆盖
        r2 = L.create_library(self.base, "RAG 资料", self.default_db)
        r3 = L.create_library(self.base, "RAG_资料", self.default_db)
        self.assertTrue(r2["ok"], r2.get("error"))
        self.assertTrue(r3["ok"], r3.get("error"))
        self.assertNotEqual(r2["library"]["id"], r3["library"]["id"])
        self.assertTrue(r3["library"]["id"].startswith(r2["library"]["id"]))
        items = L.list_libraries(self.base, self.default_db, "default")
        self.assertEqual([it["id"] for it in items], ["default", lid, r2["library"]["id"], r3["library"]["id"]])
        self.assertTrue(items[0]["current"])
        self.assertFalse(items[1]["current"])
        # 切换
        sw = L.switch_library(self.base, "财务资料", self.default_db)
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["library"]["id"], lid)
        self.assertEqual(L.load_registry(self.base, self.default_db)["active"], lid)
        self.assertFalse(L.switch_library(self.base, "不存在的库", self.default_db)["ok"])
        # 重命名
        self.assertTrue(L.rename_library(self.base, lid, "财务档案", self.default_db)["ok"])
        self.assertFalse(L.rename_library(self.base, "default", "财务档案", self.default_db)["ok"])
        self.assertEqual(L.find_item(L.load_registry(self.base, self.default_db), "财务档案", self.default_db)["id"], lid)
        # 默认库 / 当前活动库不可删
        self.assertFalse(L.delete_library(self.base, "default", self.default_db, lid)["ok"])
        self.assertFalse(L.delete_library(self.base, lid, self.default_db, lid)["ok"])
        # 切回默认后可删，文件一并清理
        self.assertTrue(L.switch_library(self.base, "default", self.default_db)["ok"])
        dl = L.delete_library(self.base, lid, self.default_db, "default")
        self.assertTrue(dl["ok"])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(len(L.list_libraries(self.base, self.default_db, "default")), 3)

    def test_corrupt_registry_falls_back_to_default(self):
        from ragcore import libraries as L
        with open(os.path.join(self.base, L.REG_NAME), "w", encoding="utf-8") as f:
            f.write("{not json")
        reg = L.load_registry(self.base, self.default_db)
        self.assertEqual(reg["active"], "default")
        self.assertEqual(len(reg["items"]), 1)
        self.assertEqual(reg["items"][0]["id"], "default")


class FtsTest(unittest.TestCase):
    def test_fts_tokens_and_search(self):
        from ragcore import store
        db = os.path.join(_TMP, "fts_%s.db" % self._testMethodName)
        for suf in ("", "-wal", "-shm"):
            try:
                os.remove(db + suf)
            except OSError:
                pass
        con = store.connect(db)
        try:
            self.assertTrue(store.has_fts(con))
            rows = [
                (1, rag._fts_tokens("第一章 总则\n一线城市出差住宿每晚上限 650 元")),
                (2, rag._fts_tokens("第二章 报销\n市内交通费每天 80 元，需附发票")),
                (3, rag._fts_tokens("第三章 餐补\n每人每天餐补 100 元")),
            ]
            self.assertTrue(store.rebuild_fts(con, rows))
            con.commit()
            ids = store.fts_search(con, rag._fts_match_expr(rag.tokenize("住宿标准")))
            self.assertIn(1, ids)
            ids = store.fts_search(con, rag._fts_match_expr(rag.tokenize("餐补 发票")))
            self.assertEqual(set(ids), {2, 3})
            self.assertEqual(store.fts_search(con, ""), [])
            # 含 FTS 特殊字符的词项也能安全查询（引号转义）
            self.assertIsNotNone(store.fts_search(con, rag._fts_match_expr({'a-b', 'x"y', "NEAR", "OR"})))
            # _ensure_fts 会按签名重建并记录 fts_sig
            self.assertTrue(rag._ensure_fts(con, ("sig1",)))
            self.assertEqual(store.get_meta(con, "fts_sig"), "sig1")
            self.assertTrue(rag._ensure_fts(con, ("sig1",)))
        finally:
            con.close()


class CloudTest(unittest.TestCase):
    def test_should_cloud_modes(self):
        keys = ("CLOUD_FALLBACK", "CLOUD_BASE_URL", "CLOUD_MODEL", "CLOUD_MODE")
        old = {k: getattr(rag, k) for k in keys}
        try:
            rag.CLOUD_FALLBACK = False
            rag.CLOUD_BASE_URL = "https://api.example.com/v1"
            rag.CLOUD_MODEL = "m"
            rag.CLOUD_MODE = "refusal"
            src = [{"path": "/x/a.md", "heading": "h", "text": "t"}]
            self.assertFalse(rag.cloud_configured())
            self.assertFalse(rag._should_cloud("q", "资料库中没有找到相关内容", src, False))
            rag.CLOUD_FALLBACK = True
            self.assertTrue(rag.cloud_configured())
            # refusal：拒答 / 无引用 才兜底
            self.assertTrue(rag._should_cloud("q", "资料库中没有找到相关内容", src, False))
            self.assertTrue(rag._should_cloud("q", "没有引用的回答", src, False))
            self.assertFalse(rag._should_cloud("q", "答案 650 元 [1]。", src, False))
            # 没有检索到片段时不兜底（always 除外）
            self.assertFalse(rag._should_cloud("q", "资料库中没有找到相关内容", [], False))
            rag.CLOUD_MODE = "always"
            self.assertTrue(rag._should_cloud("q", "答案 650 元 [1]。", [], False))
            rag.CLOUD_MODE = "long"
            self.assertFalse(rag._should_cloud("q", "答案 650 元 [1]。", src, False))
            self.assertTrue(rag._should_cloud("q", "答案 650 元 [1]。", src, True))
            rag.CLOUD_BASE_URL = ""
            self.assertFalse(rag.cloud_configured())
        finally:
            for k, v in old.items():
                setattr(rag, k, v)

    def test_cloud_chat_request_and_errors(self):
        import io
        import urllib.error
        from unittest import mock
        keys = ("CLOUD_FALLBACK", "CLOUD_BASE_URL", "CLOUD_MODEL", "CLOUD_API_KEY", "CLOUD_TIMEOUT")
        old = {k: getattr(rag, k) for k in keys}
        captured = {}

        class Resp:
            def __init__(self, payload):
                self._b = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            captured.update(url=req.full_url, auth=req.headers.get("Authorization"),
                            body=json.loads(req.data.decode("utf-8")), timeout=timeout)
            return Resp({"choices": [{"message": {"content": "云端回答：650 元 [1]。"}}]})

        try:
            rag.CLOUD_FALLBACK = True
            rag.CLOUD_BASE_URL = "https://api.example.com/v1"
            rag.CLOUD_MODEL = "gpt-x"
            rag.CLOUD_API_KEY = "sk-test"
            rag.CLOUD_TIMEOUT = 12
            with mock.patch.object(rag.urllib.request, "urlopen", fake_urlopen):
                out = rag.cloud_chat("住宿标准是多少", [{"path": "/d/a.md", "heading": "差旅", "text": "一线城市 650 元"}])
            self.assertIn("650", out)
            self.assertEqual(captured["url"], "https://api.example.com/v1/chat/completions")
            self.assertEqual(captured["auth"], "Bearer sk-test")
            self.assertEqual(captured["timeout"], 12)
            self.assertEqual(captured["body"]["model"], "gpt-x")
            self.assertFalse(captured["body"]["stream"])
            user_msg = captured["body"]["messages"][-1]["content"]
            self.assertIn("【资料片段】", user_msg)
            self.assertIn("[1]", user_msg)
            self.assertIn("【问题】住宿标准是多少", user_msg)
            # 未开启时不发请求
            rag.CLOUD_FALLBACK = False
            with self.assertRaises(RuntimeError):
                rag.cloud_chat("q", [])
            rag.CLOUD_FALLBACK = True

            # HTTP 错误
            def boom(req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b"server boom"))

            with mock.patch.object(rag.urllib.request, "urlopen", boom):
                with self.assertRaises(RuntimeError) as cm:
                    rag.cloud_chat("q", [])
            self.assertIn("HTTP 500", str(cm.exception))
            # 返回格式无法识别
            with mock.patch.object(rag.urllib.request, "urlopen", lambda req, timeout=None: Resp({"oops": 1})):
                with self.assertRaises(RuntimeError):
                    rag.cloud_chat("q", [])
        finally:
            for k, v in old.items():
                setattr(rag, k, v)


class AutoIndexTest(unittest.TestCase):
    def test_tick_guards(self):
        import time
        import webui
        old_auto = rag.AUTO_INDEX
        old_db = rag.DB_PATH
        with webui._AUTO_LOCK:
            saved = dict(webui._AUTO_STATE)
        try:
            rag.AUTO_INDEX = False
            self.assertEqual(webui.auto_index_tick(now=1000.0), "skip")
            self.assertFalse(webui.auto_index_state()["enabled"])
            # 空库（从未索引过）不自动触发全量索引
            rag.DB_PATH = os.path.join(_TMP, "auto_empty.db")
            for suf in ("", "-wal", "-shm"):
                try:
                    os.remove(rag.DB_PATH + suf)
                except OSError:
                    pass
            rag.AUTO_INDEX = True
            with webui._AUTO_LOCK:
                webui._AUTO_STATE.update(next_check=0, fail_streak=0)
            now = time.time()
            self.assertEqual(webui.auto_index_tick(now=now), "clean")
            # 节流：未到下次检查时间直接跳过
            self.assertEqual(webui.auto_index_tick(now=now), "skip")
        finally:
            rag.AUTO_INDEX = old_auto
            rag.DB_PATH = old_db
            with webui._AUTO_LOCK:
                webui._AUTO_STATE.update(saved)


if __name__ == "__main__":
    unittest.main(verbosity=2)
