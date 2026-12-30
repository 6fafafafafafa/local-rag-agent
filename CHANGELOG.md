# 更新日志

## dev 分支（2026-12-29）

### 架构拆分
- 新增 `ragcore/` 包：`parsing.py`（多格式解析、分节、切块、SHA1）、`store.py`（SQLite 连接、schema 迁移、目录/元信息、片段加载、文档查找与删除）、`security.py`（敏感文件忽略、审计脱敏与轮转）、`sessions.py`（会话持久化）；`rag.py` 保留为兼容门面与业务编排层，旧接口与调用方无需改动
- **配置快照消除竞态**：`index_dir()` / `reindex_file()` 启动时快照分块参数（`chunk_size` / `chunk_overlap`），索引运行中在设置面板改参数不会让同一批文档出现两套切块
- **数据库 schema 版本化**：`PRAGMA user_version`（当前 v2），启动时自动迁移旧库（`docs` 增加 `size` 列、新增 `sessions` / `messages` 表）；已是最新版本时不再执行 DDL

### 性能
- **增量索引快速路径**：按 `mtime` + `size` 判断未变化文件，直接跳过，不再每次读取全文计算 SHA1；仅时间戳/大小记录缺失但内容未变时补记元数据
- **内存索引缓存**：片段向量、词项集合、向量模长与 `token -> 片段下标` 倒排表常驻内存；索引内容签名（片段数 / 最大 id / 文档数 / 索引时间）变化后自动失效；关键词召回只扫描倒排候选片段
- 余弦相似度改用 `math.sumprod`（Python 3.12+，带旧版本回退）；查询向量 LRU 缓存继续复用

### 安全与权限
- **本地 API 令牌**：`webui.py` / 桌面版启动时生成一次性令牌，注入页面并写入 `logs/webui.token`；所有 `/api/*` 需带 `X-RAG-Token` 请求头（或 `?token=`），可用 `RAG_WEB_TOKEN` 环境变量固定；`eval_web.py` 自动读取令牌
- **跨站防护**：POST 请求若带 `Origin`，必须与本地服务 `Host` 一致（或 `null`），否则返回 403
- **敏感文件忽略规则**：新增 `ignore_patterns`（默认忽略 `*.key` `*.pem` `*.p12` `*.pfx` `.env*` `*.kdbx` `id_rsa*` `*secret*` `*password*` `*credential*`），索引扫描与待变化检测均生效；留空表示不忽略
- **审计日志脱敏与轮转**：新增 `audit_mask`（默认开，手机号/身份证号/常见 token/`password=xxx` 替换为 `***`）与 `audit_max_bytes`（默认 2MB，超出轮转为 `audit.log.1`）

### 功能扩展
- **会话持久化**：`rag.db` 新增 `sessions` / `messages` 表；Web 提问自动保存用户问题、回答与来源片段，首条问题作为会话标题；顶栏“历史对话”可打开、继续、重命名、删除旧会话；接口 `GET /api/sessions`、`GET /api/session?id=`、`POST /api/sessions`（create / rename / delete）
- **文件维护**：顶栏“文件”面板列出已索引文件（打开 / 单文件重索引 / 移除）；新增 `rag.remove_doc()`、`rag.reindex_file()`、`rag.list_docs()`、CLI `remove` / `reindex`、接口 `GET /api/docs`、`POST /api/doc/remove`、`POST /api/doc/reindex`
- **导出 Markdown**：`/api/export` 支持 `format: "md"`，界面新增“导出 MD”按钮
- 设置面板新增 3 个字段：`ignore_patterns`、`audit_max_bytes`、`audit_mask`（`config.json` 共 27 项）

### 修复
- **工具调用中向量化导致 Ollama 崩溃/挂起**：`_embed_query()` 向量化查询前显式卸载生成模型（`evict_chat=True`），避免 4GB 显存 / 16GB 内存下两个模型同时驻留触发 llama-server OOM（日志 `Memory allocation failure / CUDA error`）；embed 请求超时设为 180 秒
- **资料问题无引用猜测**：资料类问题若回答不带任何 `[n]` 引用编号（如“公司年会通常在 12 月举办”），按片段证据强弱自动重答一次：有强证据走严格提取并要求带引用，无证据走“按片段核对、没有就拒答”提示；审计记录 `evidence_retry`
- **回归验证**：内存释放后真实模型端到端通过（会话持久化两轮问答、来源落库）；代表性 15 题回归全部通过（fact / multihop / refusal / tool / route / followup / chat 各类型覆盖）

### 改进
- **自适应模型驻留**：`_available_phys_mb()` 读取系统可用物理内存，充足（≥2500MB）时查询向量化不卸载生成模型（约 18–22 秒/题），紧张时先卸载生成模型再向量化（约 33–45 秒/题）；共存失败自动退回保守路径重试
- **导出含来源**：导出 TXT / Markdown 时在每条回答后附来源清单（`[n] 文件 · 章节 · 片段#`）
- 新增 `docs/ARCHITECTURE.md`（分层结构、索引/检索/问答管线、存储模型、安全模型、模型驻留策略）与 `requirements.txt`（可选依赖与打包依赖清单）

### 测试
- 离线单元测试增至 42 项：新增敏感文件忽略、审计脱敏、审计轮转、旧库 schema 迁移、索引快速跳过（不重算 SHA1）、单文件重索引/移除、会话 CRUD、API 令牌与 Origin 校验、自适应向量化（高内存不卸载 / 低内存卸载 / 失败回退 / 缓存命中）
- **全量评测 61/61（100%）**：fact 40/40、multihop 4/4、refusal 3/3、tool 3/3（工具选择 2/2）、route 2/2、followup 3/3、chat 6/6；单题约 18–45 秒
- 桌面版 exe 已重新打包并更新 `--selftest`（增加会话/文件接口与鉴权校验）

## dev 分支（2026-12-28）

### 修复
- **日常闲聊被扯到资料库**：问候/寒暄（“下午好”）、日期时间（“今天几号”）改由本地直接回答（0 秒、不调模型、不检索、无引用编号）；闲聊、写作、翻译、算术、常识等通用问题走独立通用对话通道（不检索、不带工具、不提资料库）
- **问题分流 `classify_question()`**：分为 smalltalk / time / general / rag 四类；制度、报销、天气、员工等资料与工具类问题仍走原来的检索与工具流程
- **兜底检索不再无条件触发**：只有问题看起来需要查资料、而模型没调用工具时才走固定检索兜底，避免把模型直接回答的通用问题替换成“资料库中没有找到”
- 非资料类问题若仍被小模型误拒答，自动改用通用对话重答一次

### 改进
- 新增配置项 `chat_system_prompt`（设置面板“自定义通用对话提示词”），留空使用内置规则
- **分流可配置 + 边界问题不再漏检**：新增 `route_mode`（`hybrid` 默认 / `rules` / `model`）、`route_sim_threshold`（默认 0.52）、`route_extra_doc_words`、`route_extra_chat_words`（设置面板可改，热生效）。`hybrid` 下规则判不了的边界问题（如“什么是 RAG”“RAG 是什么”）会比对资料库最相似片段：相似度达到阈值，或接近阈值且关键词命中标题/正文时按资料问题走检索并带引用；“如何学习编程”“解释一下什么是区块链”“写一首关于春天的诗”等仍走通用对话
- 查询向量 LRU 缓存（最多 64 条）：分流判断与正式检索复用同一次向量化，避免重复 embed
- 检索时的查询向量化不再在控制台打印“向量化 1/1”

### 测试
- 评测集共 60 题：新增 fact 题“什么是 RAG？”（验证 hybrid 边界走检索并带引用），chat 类型 6 题（下午好 / 今天几号 / 1+1 / 讲个笑话 / 写一首关于春天的诗 / 解释一下什么是区块链）；本轮 chat 6/6、f40 1/1、refusal 3/3、tool 3/3、route 2/2、followup 3/3 通过
- 离线单元测试增至 29 项（新增问题分流、本地回复、兜底判定、通用提示词覆盖、hybrid 门控、自定义关键词与优先级、查询向量缓存）

## dev 分支（2026-12-26，待验收）

### 新增
- **设置面板**：界面右上角“设置”，可修改模型、召回数、分块、生成参数、预算、提示词等，保存后写入 `config.json` 并立即生效（无需重启、无需重新打包）
- **配置热加载与校验**：`rag.update_config()`，校验类型与范围（`top_k` 1~20、`temperature` 0~1.5、`keep_alive` 格式、`chunk_overlap < chunk_size` 等），非法值返回中文错误
- **后台索引任务**：重建索引 / 更换目录改为后台线程执行，界面显示进度条、阶段文字与日志，可随时取消（取消会回滚，不改动知识库）
- **资料变化检测**：磁盘上新增 / 修改 / 删除的文件会在顶栏提示“有 N 个文件变化”，点“重建索引”即可增量更新
- **Ollama 状态检测**：未启动或缺少模型时顶部横幅中文提示，并给出 `ollama serve` / `ollama pull` 指引
- **新工具 `read_file`**：按文件名或章节读取索引文件正文，用于检索片段不完整时深入查看（结果不参与 `[n]` 编号）
- **新工具 `get_time` 与时间注入**：本地工具返回当前日期/时间/星期；系统提示中也会注入当前时间，回答“今天几号/是否逾期”这类问题不再靠猜
- **`search_docs` 支持 `scope` 参数**：只在该目录名或文件名包含关键词的文档中检索
- **查询改写**：多轮追问（“那…呢”“这个…”“刚才…”）在调用检索时自动补全上一轮问题，模型自己发起的 `search_docs` 与兜底检索都生效
- **提示词场景分支**：用户要求“展开 / 详细 / 分步骤 / 对比”等时，放宽字数到 `long_answer_chars`（默认 400）并分条说明；内置提示词补充简短 few-shot 示例
- **新格式**：`.csv`、`.tsv`、`.html` / `.htm`（去标签、跳过 script/style）、`.xls`（需 `xlrd`），以及纯文本类 `.json` `.log` `.yaml` `.yml` `.ini` `.xml` `.conf`
- **CLI 体检与待办**：`python rag.py doctor`（配置、索引、Ollama、MCP 工具一次看完）与 `python rag.py pending`（列出待索引的新增/修改/删除文件）
- **审计日志**：提问、工具调用、索引操作写入 `logs/audit.log`（JSONL，可在设置中关闭）
- **“新对话”按钮**：清空消息与多轮上下文
- **“打开目录”按钮**：在文件管理器中打开当前资料目录（`POST /api/open_dir`），方便往知识库里放资料
- **自动评测**：`eval_set.json`（54 题：事实 / 多跳 / 拒答 / 工具 / 路由 / 多轮）+ `eval_auto.py`（统计准确率与工具选择正确率，可输出 JSON 报告）
- **离线单元测试**：`tests/test_unit.py`（42 项，不依赖 Ollama）与 GitHub Actions CI（`.github/workflows/ci.yml`，Python 3.10 / 3.12 双版本；dev 分支已启用并通过）
- **自动评测结果**：54 题全量评测 **54/54 通过（100%）**，工具选择 2/2（100%）
- `LICENSE`（MIT）、`.gitattributes`

### 改进
- **误拒答自动重试**：回答为“没找到”但片段关键词覆盖率高且含数字时，用更严格的提示重新生成一次，减少小模型明明有答案却拒答的情况（`refusal_retry` 写入审计日志）
- **`scope` 防幻觉校验**：`search_docs` 的 `scope` 只有确实出现在查询文本里才生效，避免小模型凭空限定到无关目录造成漏召回（如问食堂补贴却限定“差旅”）
- 关键词召回加权：标题命中、含数字的关键词（金额/比例/天数）各加权 0.5，提升“标题即主题/数字即答案”片段的排名
- MCP 调用超时从 120 秒缩短到 30 秒（`config.mcp_timeout` 可调）；超时或进程退出时自动重启服务并重试一次
- `rag.py` 检索 / 切块 / 问答的默认参数改为运行时读取配置，热更新后立即生效
- 索引取消或异常时回滚未提交的数据库改动并释放写锁；SQLite 连接增加 30 秒 busy 超时
- Ollama 连接失败返回中文引导信息，不再是英文 `URLError`
- `retrieve()` 索引为空时抛出可读错误，不再 `sys.exit`
- `pending_changes(detail=True)` 可返回具体的新增/修改/删除文件路径；`doctor` 自检增加 `xlrd` 与本地工具检查
- Web 接口 `/api/config`、`/api/index/status` 出错时返回 JSON 错误而不是断开连接

### 修复
- 取消索引后再次索引可能报 `database is locked` 的问题
- 无来源片段时（纯历史追问）`fix_citations` 报 `max() iterable argument is empty` 的问题
- 提示词调整：只有所有片段都确实不涉及问题时才拒答，避免片段里有数字却误拒答
