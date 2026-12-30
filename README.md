# 本机资料检索 Agent（local-rag-agent）

[![ci](https://github.com/6fafafafafafa/local-rag-agent/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/6fafafafafafa/local-rag-agent/actions/workflows/ci.yml)

一个完全在本机运行、离线可用的资料检索与问答助手：把本地文件夹（txt / md / docx / pdf / xlsx / pptx 等）索引进 SQLite，用 Ollama 上的小模型做检索增强问答（RAG），并支持通过 MCP 协议调用外部工具（时间、员工查询、天气等），带原生桌面窗口与网页界面。

## 功能特性

- **本地 RAG**：文档解析 → 分块 → `bge-m3` 向量化 → SQLite 单文件存储 → 向量 + 关键词混合召回（RRF，标题与数字关键词加权）→ `qwen3.5:4b` 生成带引用 `[n]` 的回答
- **引用可核验**：回答自动做引用编号校验与修正，界面展示来源片段，点击文件名可直接打开原文件
- **误拒答兜底与 scope 校验**：模型误答“没找到”但片段关键词覆盖率高且含数字时自动用严格提示重试一次；资料类问题若给出不带任何引用编号的回答（疑似用常识猜测，如“公司年会通常在 12 月”），按片段证据强弱自动重答一次（有强证据要求严格提取并带引用，无证据要求核对片段、没有就拒答）；`search_docs` 的 `scope` 只有与问题相关时才生效，避免凭空限定目录导致漏召回
- **工具调用（MCP）**：本地工具 `search_docs`（支持 `scope` 限定文档范围）/ `list_files` / `read_file` / `get_time`（当前日期时间，系统提示中也会注入当前时间），并通过 stdio JSON-RPC 接入 MCP 服务（`demo`：当前时间、员工查询；`weather`：天气）；调用超时 30 秒，超时或进程退出自动重启并重试
- **多格式资料**：`.txt` `.md` `.docx` `.pdf` `.xlsx` `.xls` `.pptx` `.csv` `.tsv` `.html` `.json` `.log` `.yaml` `.yml` `.ini` `.xml` `.conf`，自动兼容 UTF-8 / GBK(GB18030) 编码；支持多目录、增量索引
- **多轮对话**：保留最近几轮对话历史并计入上下文预算；追问自动做查询改写（“那…呢”补全上一轮问题）
- **问题分流（闲聊不扯资料库，可配置）**：问候寒暄（“下午好”）与日期时间（“今天几号”）仅在**整句就是纯问候/纯时间问句**时由本地直接回答（0 秒、不调模型、不检索，整句匹配）；带其他请求的复合句（如“今天星期几，帮我翻译一下这句话”）不会被截断，而是交给通用对话/检索流程，由模型结合系统注入的当前时间一起处理；闲聊、写作、翻译、算术、常识等通用问题走独立通用对话通道（不检索、不带工具、不输出引用编号）；制度/流程/天气/员工等资料与工具类问题走检索与工具流程。规则判不了的边界问题（如“什么是 RAG”）按 `route_mode` 处理：`hybrid`（默认，看资料库里有没有足够相似的片段，有则按资料问题检索并带引用）、`rules`（只按关键词规则，模糊问题走通用对话）、`model`（让小模型二选一）；可用 `route_extra_doc_words` / `route_extra_chat_words` 追加自定义关键词（如把“RAG”加入资料词）
- **上下文与显存控制**：`search_docs` 结果总量与单条工具结果均有字数上限；索引与问答阶段互斥调度，查询向量化前卸载生成模型、生成前卸载向量模型，两个模型始终不同时驻留（4GB 显存 / 16GB 内存下更稳，代价是每轮工具调用多一次模型加载）
- **场景化回答**：默认 120 字以内；用户要求“展开/详细/分步骤/对比”时放宽到 `long_answer_chars` 并分条说明
- **双界面**：`webui.py` 提供 127.0.0.1 网页版（SSE 流式输出）；`app.py` 用 pywebview 封装为原生桌面窗口，可打包成单个 exe
- **可视化配置**：界面右上角“设置”面板可改模型、召回数、分块、生成参数、预算、提示词等，保存即热生效（写入 `config.json`）；也可直接编辑文件；“打开目录”按钮直接在文件管理器中打开当前资料文件夹
- **后台索引**：重建索引 / 更换目录在后台执行，带进度条与日志，可随时取消（取消不改动知识库）
- **状态自检**：顶栏提示 Ollama 是否可用 / 缺少哪些模型、磁盘资料是否有新增修改删除；CLI 提供 `doctor`（配置/索引/Ollama/MCP 体检）与 `pending`（待索引变化清单）
- **审计日志**：提问、工具调用、索引操作写入 `logs/audit.log`（JSONL）；超过 `audit_max_bytes` 自动轮转为 `audit.log.1`；`audit_mask` 开启时对问题中的手机号、身份证号、常见 token、`password=xxx` 脱敏
- **架构分层（`ragcore/`）**：`rag.py` 保留为兼容门面与业务编排层，解析/切块（`ragcore/parsing.py`）、SQLite 存储与 schema 迁移（`ragcore/store.py`）、安全辅助（`ragcore/security.py`）、会话持久化（`ragcore/sessions.py`）、回答缓存（`ragcore/cache.py`）、备份恢复（`ragcore/backup.py`）、多知识库注册表（`ragcore/libraries.py`）拆为独立模块；索引任务启动时对分块参数取配置快照，运行中改设置不会造成同一批文档两套切块参数
- **性能优化**：增量索引按 mtime + size 快速跳过未变化文件（不再每次重读全文算 SHA1）；片段向量与词项倒排表常驻内存（索引变化自动失效），关键词召回优先走 SQLite FTS5 中文全文索引（`chunks_fts` 虚表，SQLite 不支持 FTS5 时自动退回内存倒排），向量存于扁平 `array('f')` 矩阵用 `memoryview` + `math.sumprod` 计算余弦；查询向量 LRU 缓存；数据库 schema 用 `PRAGMA user_version` 管理并自动迁移（当前 v3）
- **自动增量索引**：后台守护线程按 `auto_index_interval`（默认 300 秒）检查磁盘变化，有新增/修改/删除时自动启动增量索引（只对已经建过索引的知识库生效；失败按指数退避，索引任务运行中不会重复触发）；可在设置面板关闭
- **回答缓存（相同/相似问题秒回）**：资料类问题且无多轮历史时，相同问题（忽略标点/空白/大小写）直接返回上次回答；开启相似问匹配（`answer_cache_sim`，默认 0.90，按问题向量余弦）后，换个说法的同类问题也可复用；缓存条目带指纹（索引内容签名 + 模型 + 召回数 + 分流模式 + 检索预算），资料、模型或参数变化后自动失效；受 TTL 与条数上限（淘汰最旧）约束，界面显示“来自回答缓存”，可在知识库面板一键清空
- **多知识库切换/隔离**：`libraries.json` 注册表 + `libraries/<id>.db`，每个库有独立的文件索引、历史对话与回答缓存；顶栏“知识库”面板可新建、切换、重命名、删除（默认库与当前库不可删）；CLI 提供 `lib list|create|switch|rename|delete`
- **一键备份/恢复**：把当前知识库（SQLite 在线备份，含 WAL 中未落盘数据）、`config.json`、审计日志、MCP 配置与 manifest 打包为 zip 存到 `backups/`；恢复前校验白名单、`integrity_check` 与 schema 版本，替换前自动保留 `.bak_<时间戳>`；界面“备份”面板可立即备份、只恢复知识库或连同配置一起恢复；CLI 提供 `backup` / `backups` / `restore`
- **解析增强**：表格保留行列结构并语义化输出（“列名：值；列名：值”，docx 表格、xlsx/xls、csv 均生效）；PDF 自动去除重复页眉页脚与页码行；章节层级识别增强（`第一章` / `第X节` / `一、` / `1.1` 分别映射 1/2/3 级，切块时保留完整章节路径）；`extract_images` / CLI `images` 可导出 docx / pptx / xlsx / pdf 内嵌图片到 `extracted_images/<文件名>/`
- **云端模型兜底（默认关闭，OpenAI 兼容接口）**：`cloud_fallback` 开启并配置 `cloud_base_url` / `cloud_api_key` / `cloud_model` 后，仅当本地模型拒答或回答缺少引用（`cloud_mode=refusal`，另有 `long` / `always`）时才调用云端模型重答；页面不回显已保存的密钥，接口以 `cloud_api_key_set` 标明是否已配置；审计记录 `cloud_fallback`
- **安全与权限**：本地 HTTP 接口启用令牌校验（启动时生成、注入页面、写入 `logs/webui.token`，`/api/*` 需带 `X-RAG-Token`），POST 校验 `Origin` 防跨站调用；`ignore_patterns` 敏感文件忽略规则（默认忽略 `*.key` `*.pem` `.env*` `id_rsa*` `*secret*` `*password*` 等，可留空关闭）；审计日志脱敏与轮转
- **会话持久化**：每次提问自动保存到 `rag.db`（`sessions` / `messages` 表），顶栏“历史对话”可查看、继续、重命名、删除旧会话，首条问题自动作为标题；会话记录含来源片段
- **文件维护**：顶栏“文件”面板列出已索引文件，可打开、单文件重索引（只重新解析并向量化该文件）、从知识库移除（不删磁盘文件）；CLI 提供 `remove` / `reindex`；支持导出 Markdown（“导出 MD”）

## 环境要求

- Windows 10/11（桌面版基于 pywebview + WebView2；网页版/CLI 跨平台）
- Python 3.10+
- [Ollama](https://ollama.com/) 已安装并在本机运行（默认 `http://localhost:11434`）
  - 生成模型：`qwen3.5:4b`（`ollama pull qwen3.5:4b`）
  - 向量模型：`bge-m3`（`ollama pull bge-m3`）
- 可选：`pip install pypdf openpyxl xlrd`（解析 PDF / Excel 时需要；`.xls` 需要 `xlrd`）；桌面窗口与打包需 `pip install pywebview pyinstaller`；也可直接 `pip install -r requirements.txt` 一次装齐
- 架构与模块说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## 快速开始

```bash
# 1. 索引资料（默认读取 config.json 的 default_dir，或指定目录，多目录用分号分隔）
python rag.py index "D:\dataindex"

# 2. 命令行提问
python rag.py ask "一线城市出差住宿每晚上限是多少？"
python rag.py search "试用期"     # 只检索不生成
python rag.py list               # 查看已索引文件
python rag.py pending            # 查看待索引的新增/修改/删除文件
python rag.py doctor             # 体检：配置、索引、Ollama、MCP 工具
python rag.py reindex "D:\dataindex\差旅报销标准.txt"   # 只重新索引单个文件
python rag.py remove "差旅报销标准.txt"                 # 从知识库移除（不删磁盘文件）

# 2.1 P1 新命令
python rag.py lib list                                 # 列出知识库；另有 create/switch/rename/delete，如 lib create 财务资料
python rag.py backup                                   # 备份当前知识库、配置、审计日志到 backups/
python rag.py backups                                  # 列出已有备份
python rag.py restore backups/backup_xxx.zip           # 从备份恢复（加 --no-config 只恢复知识库）
python rag.py cache                                    # 查看回答缓存统计（--clear 清空）
python rag.py images "D:\dataindex\某文档.docx"         # 导出文档内嵌图片到 extracted_images/

# 3. 网页版界面（http://127.0.0.1:7860）
python webui.py --open
# 或双击 启动网页界面.bat

# 4. 桌面窗口（开发模式）
python app.py
```

## 打包为 exe

```bash
# 主程序（桌面窗口）
python -m PyInstaller --noconfirm --onefile --windowed --name "本机资料检索" ^
  --add-data "<项目绝对路径>\webui.html;." ^
  --collect-all webview --collect-submodules openpyxl ^
  --hidden-import pypdf --hidden-import openpyxl ^
  --hidden-import webview.platforms.winforms --hidden-import clr app.py

# MCP 服务启动器（控制台程序，子进程启动时会隐藏窗口）
python -m PyInstaller --noconfirm --onefile --name mcp_runner ^
  --hidden-import mcp_demo_server --hidden-import mcp_weather_server mcp_runner.py
```

打包后 exe 同目录需保留 `rag.db`、`config.json`、`mcp_servers.json`、`mcp_runner.exe`。

## 配置说明（config.json）

首次运行会自动在程序目录生成 `config.json`，在界面“设置”里修改保存后立即生效（也可直接编辑文件后重启）：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `chat_model` | `qwen3.5:4b` | 生成模型 |
| `embed_model` | `bge-m3` | 向量模型（更换后需删除 `rag.db` 重建索引） |
| `top_k` | `5` | 召回片段数 |
| `chunk_size` / `chunk_overlap` | `500` / `80` | 分块大小与重叠字数 |
| `num_ctx` / `num_predict` / `temperature` | `4096` / `384` / `0.2` | 生成参数 |
| `keep_alive` | `10m` | 模型驻留显存时间 |
| `search_budget_chars` | `2500` | 单次问答中 `search_docs` 返回的总字数预算 |
| `tool_result_chars` | `1800` | 单条工具结果字数上限 |
| `history_turns` / `history_budget_chars` | `2` / `900` | 多轮对话保留轮数与历史字数上限 |
| `long_answer_chars` | `400` | 用户要求“展开/详细/分步骤”时的字数上限 |
| `mcp_timeout` | `30` | MCP 工具调用超时（秒） |
| `audit_log` | `true` | 是否写审计日志 `logs/audit.log` |
| `default_dir` | `D:\dataindex` | 默认资料目录 |
| `system_prompt` / `agent_system_prompt` / `chat_system_prompt` | 空 | 留空使用内置提示词，填写则覆盖（分别对应检索回答、Agent 工具循环、通用对话） |
| `route_mode` | `hybrid` | 边界问题分流：`hybrid`（规则 + 检索相似度）/ `rules`（纯规则）/ `model`（小模型二选一） |
| `route_sim_threshold` | `0.52` | hybrid 模式下，问题与资料库最相似片段的向量相似度达到该值才走检索（0.3~0.9） |
| `route_extra_doc_words` / `route_extra_chat_words` | 空 | 逗号分隔的自定义关键词：命中前者强制按资料问题检索，命中后者强制走通用对话（后者优先） |
| `ignore_patterns` | 见说明 | 逗号分隔的文件名通配符（不区分大小写），命中的文件不索引；默认 `*.key,*.pem,*.p12,*.pfx,*.env,.env*,*.kdbx,*.keystore,id_rsa*,*secret*,*password*,*credential*`；留空表示不忽略任何文件 |
| `audit_max_bytes` | `2000000` | `logs/audit.log` 超过该字节数时轮转为 `audit.log.1` 再新建 |
| `audit_mask` | `true` | 审计日志写入前脱敏（手机号、身份证号、常见 token、`password=xxx` 等替换为 `***`） |
| `auto_index` | `true` | 自动增量索引：后台定时检查资料目录变化并自动索引（只对已建过索引的库生效） |
| `auto_index_interval` | `300` | 自动检查间隔（秒，30~86400）；失败后按 2×/4×/8× 退避 |
| `answer_cache` | `true` | 回答缓存：资料类问题且无多轮历史时，相同/相似问题直接复用上次回答 |
| `answer_cache_ttl` | `86400` | 缓存有效期（秒，60~2592000） |
| `answer_cache_size` | `128` | 缓存条数上限（8~1000），超出淘汰最旧 |
| `answer_cache_sim` | `0.90` | 相似问命中阈值（0~0.99，问题向量余弦）；0 表示只匹配完全相同的问题 |
| `cloud_fallback` | `false` | 云端模型兜底开关（OpenAI 兼容接口，默认关闭） |
| `cloud_base_url` | 空 | 云端接口地址，如 `https://api.openai.com/v1` |
| `cloud_api_key` | 空 | 云端 API Key（界面不回显；只保存在本机 `config.json`） |
| `cloud_model` | `gpt-4o-mini` | 云端模型名，如 `deepseek-chat` |
| `cloud_mode` | `refusal` | 触发方式：`refusal`（拒答或无引用时兜底）/ `long`（长回答时也兜底）/ `always`（资料问题始终用云端） |
| `cloud_timeout` | `60` | 云端请求超时（秒，5~300） |

> 本地接口鉴权：`webui.py` / 桌面版启动时会生成一次性访问令牌并写入 `logs/webui.token`，页面脚本自动带上 `X-RAG-Token`；直接调用 `/api/*`（如 `eval_web.py`、curl）需带 `X-RAG-Token: <令牌>` 或 `?token=<令牌>`，也可用环境变量 `RAG_WEB_TOKEN` 固定令牌。

## MCP 工具配置（mcp_servers.json）

```json
{
  "servers": [
    {"name": "demo", "command": "python", "args": ["mcp_demo_server.py"], "enabled": true},
    {"name": "weather", "command": "python", "args": ["mcp_weather_server.py"], "enabled": true}
  ]
}
```

- 源码运行时 `command` 可以是任意可执行程序，`args` 里的 `.py` 相对路径会自动解析到项目目录
- 打包 exe 运行时，内置的 `demo` / `weather` 通过 `mcp_runner.exe --mcp <name>` 启动；把 `command` 写成外部程序（如 `node`、python 绝对路径）也会直接启动，无需重新打包
- 天气工具封装了 `https://uapis.cn/api/v1/misc/weather` 公共接口，需要联网

## 测试与评测

```bash
# 离线单元测试（不依赖 Ollama，55 项；CI 也会跑）
python -m unittest discover -s tests -v

# 自动评测（需 Ollama 已启动且已建好索引）：61 题，覆盖事实/多跳/拒答/闲聊通用/工具/路由/多轮
python eval_auto.py
python eval_auto.py --type tool --json eval_report.json
python eval_auto.py --only f01,r01,u02

# 网页接口回归（需先启动 webui.py；脚本会自动读取 logs/webui.token，或用环境变量 RAG_WEB_TOKEN / RAG_WEB_URL）
python eval_web.py
```

**最近一次全量评测结果**（2026-12-30，dev 分支；i7-12700H / RTX 3050 Ti 4GB / 16GB，`qwen3.5:4b` + `bge-m3`，示例资料库 21 个文件）：

| 类型 | 通过/总数 | 通过率 |
|---|---|---|
| fact 事实 | 40/40 | 100% |
| multihop 多跳 | 4/4 | 100% |
| refusal 拒答 | 3/3 | 100% |
| tool 工具调用 | 3/3 | 100% |
| route 路由 | 2/2 | 100% |
| followup 多轮 | 3/3 | 100% |
| chat 闲聊通用 | 6/6 | 100% |
| **合计** | **61/61** | **100%** |

- 工具选择正确率 2/2（100%，指需要 MCP 工具的题目）；`现在几点了` 由系统注入的当前时间直接作答，不再误拒答
- 单题约 18–45 秒：可用内存充足时两个模型共存（约 18–22 秒/题），内存紧张时先卸载生成模型再向量化（约 33–45 秒/题）
- 资料类问题若回答不带任何引用编号（疑似常识猜测），会自动按片段证据强弱重答一次；此前偶发的“食堂午餐补贴”误拒答已通过 `scope` 防幻觉校验与误拒答重试解决
- 离线单元测试 55 项全部通过（新增回答缓存、备份恢复、多知识库、FTS5、云端兜底、自动索引守卫、解析增强）；桌面版 exe `--selftest` 全部通过

## 项目结构

```
rag.py                门面与 CLI：配置热加载、索引任务、检索、引用校验、Agent 循环、审计（兼容导出旧接口）
ragcore/parsing.py    多格式解析与切块（txt/md/docx/pdf/xlsx/xls/pptx/csv/tsv/html/json…）、表格语义化、PDF 页眉页脚清理、章节层级、图片导出
ragcore/store.py      SQLite 存储、schema 版本迁移（PRAGMA user_version）、片段加载、文档查找、FTS5 全文索引
ragcore/cache.py      回答缓存（精确/相似问匹配、TTL、条数裁剪）
ragcore/backup.py     备份打包（SQLite 在线快照）与恢复校验
ragcore/libraries.py  多知识库注册表（libraries.json / libraries/<id>.db）
ragcore/security.py   敏感文件忽略规则、审计日志脱敏与轮转
ragcore/sessions.py   会话与消息持久化（sessions / messages 表）
webui.py              网页服务（ThreadingHTTPServer）：令牌鉴权 + Origin 校验、状态、配置、后台索引任务、自动增量索引、SSE 问答、会话/文件/知识库/备份/缓存接口、打开文件、导出
webui.html            前端单页（纯文本输出、工具轨迹、来源折叠、设置面板、索引进度条、多轮历史、历史对话、文件面板、知识库面板、备份恢复面板）
app.py                桌面版入口（pywebview 窗口 + 内置本地服务）与 --selftest 自检
mcp_client.py         纯标准库 MCP 客户端（stdio JSON-RPC）与多服务管理（超时重启重试）
mcp_demo_server.py    MCP 示例服务：当前时间、员工查询
mcp_weather_server.py MCP 天气服务（uapis.cn）
mcp_runner.py         打包后的 MCP 启动器
mcp_servers.json      MCP 服务列表
config.json           运行配置（也可在界面“设置”里改，保存即生效）
eval_set.json         自动评测题集（61 题）
eval_auto.py          自动评测脚本（准确率 + 工具选择正确率）
eval_web.py           /api/ask 回归问题脚本（自动携带本地令牌）
tool_test.py          测试模型是否会发起 tool_calls
ground_truth.json     示例资料库的答案事实（评测用）
tests/test_unit.py    离线单元测试（55 项：配置、解析增强、预算、引用、索引维护、安全、会话、Web 鉴权、自适应向量化、回答缓存、备份恢复、多知识库、FTS5、云端兜底、自动索引）
docs/ARCHITECTURE.md  架构说明（分层、索引/检索/问答管线、存储模型、安全模型、模型驻留策略）
requirements.txt      可选依赖与打包依赖清单
sample_docs/          示例资料（RAG 笔记、报销制度、入职指南等）
gen_corpus.py         生成测试语料脚本
logs/audit.log        审计日志（运行后生成，已 gitignore）
logs/webui.token      本次启动的本地 API 令牌（运行后生成，已 gitignore）
```

## 已知限制

- 扫描版 PDF（无文字层）不支持 OCR，会被跳过并提示
- 旧版 `.ppt` 不支持；`.xls` 需要安装 `xlrd`
- 资料新增或修改后默认会由“自动增量索引”在后台按间隔处理（顶栏也会提示“有 N 个文件变化”，可手动点“重建索引”立即更新）；自动索引只对已经建过索引的知识库生效
- 同一时间索引对应一组目录；更换目录列表后，不在列表中的旧文件会从知识库移除（磁盘文件不受影响）
- 4GB 显存下建议使用 4B 级小模型与 `num_ctx=4096`
- 前端仍是单文件 `webui.html`（原生 JS，未拆成 ES Module，避免引入构建链与打包风险）；后端已拆分为 `ragcore/` 模块
- 关键词召回优先使用 SQLite FTS5（`chunks_fts` 虚表，词项为二元组中文分词）；SQLite 未启用 FTS5 时自动退回内存倒排索引，结果一致
- 备份只打包当前知识库（`rag.db`）、配置、审计日志与 MCP 配置，不含其他知识库文件与 `mcp_runner.exe`
- 回答缓存仅对资料类问题且无多轮历史时生效；相似问匹配需要问题向量（首次会加载向量模型）
- 云端兜底默认关闭；开启后会把命中的资料片段与问题发送到所配置的云端接口，敏感资料请谨慎开启
- 修改 `embed_model`、`chunk_size`、`chunk_overlap` 后需要删除 `rag.db` 重新索引才能完全生效（回答缓存会随索引/模型变化自动失效）
- 开发中的改动在 `dev` 分支，`main` 为稳定版
