# 架构说明

本机资料检索 Agent 是一个**完全在本机运行**的文档检索与问答工具：资料解析后写入单个 SQLite 文件 `rag.db`，用 Ollama 上的 `bge-m3` 做向量化、`qwen3.5:4b` 做检索增强问答（RAG），并通过本地工具与 MCP 协议调用外部能力（时间、员工、天气等）。

## 1. 分层结构

```
┌──────────────────────────────────────────────────────────────┐
│ 界面层    webui.html（单页原生 JS，SSE 流式）                  │
│           app.py（pywebview 原生窗口，进程内 127.0.0.1 服务）  │
│           rag.py CLI（index / ask / search / list / ...）      │
├──────────────────────────────────────────────────────────────┤
│ 接口层    webui.py：ThreadingHTTPServer                       │
│           令牌鉴权 + Origin 校验 / 状态 / 配置 / 后台索引 /    │
│           自动增量索引守护线程 / SSE 问答 / 会话 / 单文件维护 / │
│           知识库切换 / 备份恢复 / 回答缓存 / 打开文件 / 导出    │
├──────────────────────────────────────────────────────────────┤
│ 业务层    rag.py：配置热加载、索引任务、检索、引用校验、       │
│           Agent 工具循环、问题分流、回答缓存、云端兜底、审计    │
│           mcp_client.py：stdio JSON-RPC MCP 客户端与管理器     │
├──────────────────────────────────────────────────────────────┤
│ 核心层    ragcore/parsing.py   多格式解析、表格语义化、PDF 去噪、│
│                                章节层级、切块、图片导出        │
│           ragcore/store.py     SQLite 连接、schema 迁移、加载、 │
│                                FTS5 全文索引                   │
│           ragcore/cache.py     回答缓存（精确/相似/TTL/裁剪）   │
│           ragcore/backup.py    在线备份打包与恢复校验           │
│           ragcore/libraries.py 多知识库注册表                  │
│           ragcore/security.py  敏感文件忽略、审计脱敏与轮转    │
│           ragcore/sessions.py  会话与消息持久化                │
├──────────────────────────────────────────────────────────────┤
│ 外部      Ollama（/api/embed、/api/chat、/api/tags、/api/ps） │
│           MCP 子进程（demo：时间/员工；weather：天气）          │
│           可选：OpenAI 兼容云端接口（cloud_fallback，默认关）   │
│           本地资料目录（config.default_dir，可多目录）          │
└──────────────────────────────────────────────────────────────┘
```

`rag.py` 同时是兼容门面：`ragcore` 中的函数在 `rag.py` 里以原名 re-export，旧脚本与测试不需要改动调用方式。

## 2. 索引管线

1. **扫描**：遍历 `index_dirs`，只取 `SUPPORTED_EXT` 中的扩展名，跳过隐藏目录与命中 `ignore_patterns` 的敏感文件。
2. **增量判断**：`mtime + size` 未变直接跳过（不读文件、不算 SHA1）；变了再算 SHA1，内容相同只补记元数据。
3. **解析**：`ragcore/parsing.py` 支持 txt / md / docx / pdf / xlsx / xls / pptx / csv / tsv / html / json / log / yaml / ini / xml / conf，文本自动识别 UTF-8 / GBK(GB18030)。
4. **切块**：按 Markdown 标题分节 → 按段落/句子切块（默认 500 字、重叠 80 字）。
5. **向量化**：`embed()` 批量调用 Ollama `/api/embed`（默认每批 16 条），支持进度回调与取消（`IndexCancelled`）。
6. **写入**：一个事务内替换变化文件的 `docs` / `chunks` 行，更新 `meta.indexed_at`；取消则回滚，知识库不变。

**配置快照**：`index_dir()` / `reindex_file()` 启动时快照 `chunk_size` / `chunk_overlap`，任务运行中修改设置不会让同一批文档出现两套切块参数。

## 3. 检索管线

- **问题分流** `classify_question()`：`smalltalk`（本地秒回）/ `time`（本地秒回）/ `general`（通用对话，不检索）/ `rag`（检索 + 工具）。
  - `smalltalk` / `time` 只在**整句匹配**（整句就是纯问候或纯时间问句，允许句末语气词）时生效；带其他请求的复合句不拦截，避免吞掉后半句；
  - 复合句里含时间疑问词但没有资料域词与其他工具词时归为 `general`，由通用提示词中注入的当前时间与模型一起处理；含资料域词/天气/员工等仍走 `rag`；
  - 关键词规则优先；`route_mode=hybrid` 时边界问题比较资料库最相似片段（向量相似度 ≥ `route_sim_threshold`，或接近阈值且关键词命中标题/正文）；`model` 模式让小模型二选一。
- **查询改写** `rewrite_query()`：多轮追问（“那…呢”“刚才…”）拼接上一轮问题。
- **混合召回** `retrieve()`：
  - 片段向量、向量模长与索引签名常驻内存（`_CHUNK_CACHE`），索引内容签名变化自动失效；向量以扁平 `array('f')` 矩阵存放，用 `memoryview` 切片 + `math.sumprod` 算点积；
  - 关键词候选优先走 SQLite FTS5 虚表 `chunks_fts`（按索引签名自动重建，词项为 `tokenize()` 的二元组中文分词，查询为加引号词项 OR 表达式）；FTS5 不可用时回退 `token → 片段下标` 内存倒排表，结果一致；
  - 向量相似度用余弦；关键词得分为查询词覆盖率，标题命中与含数字关键词命中各加权 0.5；
  - 两路排名做 RRF 融合，取 top_k；`scope` 只在问题文本确实提到该范围时生效。
- **查询向量缓存**：`_QV_CACHE`（LRU 64）让分流判断、回答缓存相似问匹配与正式检索复用同一次向量化。
- **回答缓存**：资料类问题且无多轮历史时，先查 `answer_cache`：归一化问题精确命中（不加载向量模型）→ 未命中且 `answer_cache_sim>0` 时按问题向量余弦找相似问；指纹 = 索引内容签名 + 模型 + `top_k` + `route_mode` + `search_budget_chars`，变化即失效；仅缓存非拒答且 ≤2000 字的回答。
- **解析增强**：表格转“列名：值；列名：值”语义文本；PDF 去页码与重复页眉页脚；中文标题层级（`第一章`=1、`第X节`/`一、`=2、`1.1`=3）用于切块章节路径；内嵌图片可按需导出。

## 4. 问答与工具循环

`agent_stream(question, top_k, max_rounds=4, history)` 以 SSE 事件流输出：`status` / `tool` / `tool_result` / `sources` / `delta` / `reset` / `final` / `done` / `error`。

- 本地工具：`search_docs(query, scope)`、`list_files`、`read_file(file, section)`、`get_time`。
- MCP 工具：`mcp__<server>__<tool>`，超时 `mcp_timeout`（默认 30 秒），进程退出或超时自动重启并重试。
- 上下文控制：`search_budget_chars`（片段总量）、`tool_result_chars`（单条工具结果）、`history_turns` / `history_budget_chars`（多轮历史）。
- 可靠性：
  - `fix_citations()` 校验并修正 `[n]` 引用编号；
  - 误拒答重试（片段强相关却答“没找到”）；
  - **无引用重答**（资料类问题回答不带任何 `[n]` 时，按片段证据强弱决定“严格提取”还是“核对后拒答”）；
  - **云端兜底**（`cloud_fallback`，默认关）：`cloud_mode=refusal` 时仅对拒答或无引用的资料问题调用 OpenAI 兼容接口，`long` / `always` 按模式放宽；结果同样修正引用并写审计；
  - 拒答提示给出当前索引目录与文件数；
  - 审计事件：`ask` / `refusal_retry` / `evidence_retry` / `cloud_fallback` / `index` / `auto_index` / `doc_remove` / `doc_reindex` / `session_*` / `library_*` / `backup_*` / `cache_clear`。

## 5. 存储模型（`rag.db`，schema 版本 `PRAGMA user_version = 3`）

| 表 | 关键字段 | 说明 |
|---|---|---|
| `docs` | `id, path, mtime, sha, chunk_count, size` | 已索引文件与增量判断依据 |
| `chunks` | `id, doc_id, seq, heading, text, vec` | 片段正文与 `array('f')` 向量 BLOB |
| `meta` | `key, value` | `index_dir` / `index_dirs` / `indexed_at` / `fts_sig` / `library_id` / `library_name` |
| `sessions` | `id, title, created_at, updated_at` | 会话（首条问题自动成标题） |
| `messages` | `id, session_id, role, content, sources, created_at` | 消息与来源片段 JSON |
| `answer_cache` | `id, norm, question, answer, sources, tools, sig, created_at, hits, embedding` | 回答缓存（精确/相似问匹配、命中计数） |
| `chunks_fts` | `chunk_id UNINDEXED, tokens` | FTS5 虚表（SQLite 支持 FTS5 时创建，不可用自动回退内存倒排） |

迁移由 `ragcore/store.py::connect()` 自动执行：旧库（无 `size` 列、无会话表、无缓存/FTS 表）首次打开即升级，已是最新版本则跳过 DDL。

**多知识库**：`libraries.json` 记录 `active` 与条目列表；默认库使用程序目录 `rag.db`（或 `RAG_DB`），其余库为 `libraries/<id>.db`，各自拥有独立的 `docs/chunks/sessions/answer_cache`。切换只改运行时 `DB_PATH` 并清空片段缓存，重启后由 `_init_library()` 恢复活动库。

**备份**：`backups/backup_<时间>.zip` 包含 SQLite 在线快照 `rag.db`、`config.json`、`audit.log`、`mcp_servers.json`、`manifest.json`；恢复校验白名单 / `integrity_check` / schema 版本，替换前保留 `.bak_<时间戳>`。

**自动增量索引**：Web 服务守护线程每 3 秒醒一次，按 `auto_index_interval` 节流检查 `pending_changes()`；仅当库已建立过索引且无索引任务运行时启动后台索引，失败指数退避。

## 6. 安全模型（本机单用户）

- HTTP 服务只监听 `127.0.0.1`；启动生成一次性令牌（或 `RAG_WEB_TOKEN`），写入 `logs/webui.token` 并注入页面，所有 `/api/*` 需 `X-RAG-Token`。
- POST 请求若带 `Origin`，必须与本机 `Host` 一致（或 `null`），防跨站调用。
- `ignore_patterns` 默认忽略密钥/凭据类文件（`*.key` `*.pem` `.env*` `id_rsa*` `*secret*` `*password*` 等），留空可关闭。
- 审计日志 `logs/audit.log`（JSONL）支持脱敏（`audit_mask`）与按大小轮转（`audit_max_bytes`）。
- 导出与打开文件仅限 `exports/` 目录与已索引文件；`/api/open` 只允许打开知识库内文件。

## 7. 模型驻留策略（4GB 显存 / 16GB 内存）

- 索引：先卸载生成模型 → 批量向量化 → 卸载向量模型。
- 问答：生成前卸载向量模型；查询向量化前按可用物理内存决定是否卸载生成模型（`_available_phys_mb() < 2500MB` 时卸载；否则允许共存，失败再退回卸载重试）。
- 效果：内存充足时约 18–22 秒/题，内存紧张时约 33–45 秒/题，但避免两个模型同时驻留触发 Ollama OOM。

## 8. 质量保障

- 离线单测 `tests/test_unit.py`（55 项，不依赖 Ollama）：配置、解析与解析增强、预算、引用、索引维护、安全、会话、Web 鉴权与接口、自适应向量化、回答缓存、备份恢复、多知识库、FTS5、云端兜底、自动索引。
- 自动评测 `eval_set.json`（61 题）+ `eval_auto.py`：fact / multihop / refusal / tool / route / followup / chat，统计准确率与工具选择正确率。
- 网页 SSE 回归 `eval_web.py`（自动读取本地令牌）。
- GitHub Actions（`.github/workflows/ci.yml`）：Python 3.10 / 3.12 上跑离线单测与语法检查。
