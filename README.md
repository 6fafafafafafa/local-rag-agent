# 本机资料检索 Agent（local-rag-agent）

一个完全在本机运行、离线可用的资料检索与问答助手：把本地文件夹（txt / md / docx / pdf / xlsx / pptx 等）索引进 SQLite，用 Ollama 上的小模型做检索增强问答（RAG），并支持通过 MCP 协议调用外部工具（时间、员工查询、天气等），带原生桌面窗口与网页界面。

## 功能特性

- **本地 RAG**：文档解析 → 分块 → `bge-m3` 向量化 → SQLite 单文件存储 → 向量 + 关键词混合召回（RRF，标题与数字关键词加权）→ `qwen3.5:4b` 生成带引用 `[n]` 的回答
- **引用可核验**：回答自动做引用编号校验与修正，界面展示来源片段，点击文件名可直接打开原文件
- **误拒答兜底与 scope 校验**：模型误答“没找到”但片段关键词覆盖率高且含数字时自动用严格提示重试一次；`search_docs` 的 `scope` 只有与问题相关时才生效，避免凭空限定目录导致漏召回
- **工具调用（MCP）**：本地工具 `search_docs`（支持 `scope` 限定文档范围）/ `list_files` / `read_file` / `get_time`（当前日期时间，系统提示中也会注入当前时间），并通过 stdio JSON-RPC 接入 MCP 服务（`demo`：当前时间、员工查询；`weather`：天气）；调用超时 30 秒，超时或进程退出自动重启并重试
- **多格式资料**：`.txt` `.md` `.docx` `.pdf` `.xlsx` `.xls` `.pptx` `.csv` `.tsv` `.html` `.json` `.log` `.yaml` `.yml` `.ini` `.xml` `.conf`，自动兼容 UTF-8 / GBK(GB18030) 编码；支持多目录、增量索引
- **多轮对话**：保留最近几轮对话历史并计入上下文预算；追问自动做查询改写（“那…呢”补全上一轮问题）
- **问题分流（闲聊不扯资料库，可配置）**：问候寒暄（“下午好”）与日期时间（“今天几号”）由本地直接回答（0 秒、不调模型、不检索）；闲聊、写作、翻译、算术、常识等通用问题走独立通用对话通道（不检索、不带工具、不输出引用编号）；制度/流程/天气/员工等资料与工具类问题走检索与工具流程。规则判不了的边界问题（如“什么是 RAG”）按 `route_mode` 处理：`hybrid`（默认，看资料库里有没有足够相似的片段，有则按资料问题检索并带引用）、`rules`（只按关键词规则，模糊问题走通用对话）、`model`（让小模型二选一）；可用 `route_extra_doc_words` / `route_extra_chat_words` 追加自定义关键词（如把“RAG”加入资料词）
- **上下文与显存控制**：`search_docs` 结果总量与单条工具结果均有字数上限；索引与问答阶段互斥调度，避免两个模型同时占用显存
- **场景化回答**：默认 120 字以内；用户要求“展开/详细/分步骤/对比”时放宽到 `long_answer_chars` 并分条说明
- **双界面**：`webui.py` 提供 127.0.0.1 网页版（SSE 流式输出）；`app.py` 用 pywebview 封装为原生桌面窗口，可打包成单个 exe
- **可视化配置**：界面右上角“设置”面板可改模型、召回数、分块、生成参数、预算、提示词等，保存即热生效（写入 `config.json`）；也可直接编辑文件；“打开目录”按钮直接在文件管理器中打开当前资料文件夹
- **后台索引**：重建索引 / 更换目录在后台执行，带进度条与日志，可随时取消（取消不改动知识库）
- **状态自检**：顶栏提示 Ollama 是否可用 / 缺少哪些模型、磁盘资料是否有新增修改删除；CLI 提供 `doctor`（配置/索引/Ollama/MCP 体检）与 `pending`（待索引变化清单）
- **审计日志**：提问、工具调用、索引操作写入 `logs/audit.log`（JSONL）

## 环境要求

- Windows 10/11（桌面版基于 pywebview + WebView2；网页版/CLI 跨平台）
- Python 3.10+
- [Ollama](https://ollama.com/) 已安装并在本机运行（默认 `http://localhost:11434`）
  - 生成模型：`qwen3.5:4b`（`ollama pull qwen3.5:4b`）
  - 向量模型：`bge-m3`（`ollama pull bge-m3`）
- 可选：`pip install pypdf openpyxl xlrd`（解析 PDF / Excel 时需要；`.xls` 需要 `xlrd`）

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
# 离线单元测试（不依赖 Ollama，22 项；CI 也会跑）
python -m unittest discover -s tests -v

# 自动评测（需 Ollama 已启动且已建好索引）：60 题，覆盖事实/多跳/拒答/闲聊通用/工具/路由/多轮
python eval_auto.py
python eval_auto.py --type tool --json eval_report.json
python eval_auto.py --only f01,r01,u02

# 网页接口回归（需先启动 webui.py）
python eval_web.py
```

**最近一次全量评测结果**（2026-12-26，dev 分支；i7-12700H / RTX 3050 Ti 4GB / 16GB，`qwen3.5:4b` + `bge-m3`，示例资料库 21 个文件）：

| 类型 | 通过/总数 | 通过率 |
|---|---|---|
| fact 事实 | 39/39 | 100% |
| multihop 多跳 | 4/4 | 100% |
| refusal 拒答 | 3/3 | 100% |
| tool 工具调用 | 3/3 | 100% |
| route 路由 | 2/2 | 100% |
| followup 多轮 | 3/3 | 100% |
| **合计** | **54/54** | **100%** |

- 工具选择正确率 2/2（100%，指需要 MCP 工具的题目）；`现在几点了` 由系统注入的当前时间直接作答，不再误拒答
- 54 题全量用时约 17.6 分钟（平均每题约 20 秒）；此前偶发的“食堂午餐补贴”误拒答已通过 `scope` 防幻觉校验与误拒答重试解决
- 离线单元测试 22 项全部通过；桌面版 exe `--selftest` 全部通过

## 项目结构

```
rag.py                核心库与 CLI：解析/分块/索引/检索/引用校验/Agent 循环/配置热加载/审计
webui.py              网页服务（ThreadingHTTPServer）：状态、配置、后台索引任务、SSE 问答、打开文件、导出
webui.html            前端单页（纯文本输出、工具轨迹、来源折叠、设置面板、索引进度条、多轮历史）
app.py                桌面版入口（pywebview 窗口 + 内置本地服务）与 --selftest 自检
mcp_client.py         纯标准库 MCP 客户端（stdio JSON-RPC）与多服务管理（超时重启重试）
mcp_demo_server.py    MCP 示例服务：当前时间、员工查询
mcp_weather_server.py MCP 天气服务（uapis.cn）
mcp_runner.py         打包后的 MCP 启动器
mcp_servers.json      MCP 服务列表
config.json           运行配置（也可在界面“设置”里改，保存即生效）
eval_set.json         自动评测题集（60 题）
eval_auto.py          自动评测脚本（准确率 + 工具选择正确率）
eval_web.py           /api/ask 回归问题脚本
tool_test.py          测试模型是否会发起 tool_calls
ground_truth.json     示例资料库的答案事实（评测用）
tests/test_unit.py    离线单元测试
sample_docs/          示例资料（RAG 笔记、报销制度、入职指南等）
gen_corpus.py         生成测试语料脚本
logs/audit.log        审计日志（运行后生成，已 gitignore）
```

## 已知限制

- 扫描版 PDF（无文字层）不支持 OCR，会被跳过并提示
- 旧版 `.ppt` 不支持；`.xls` 需要安装 `xlrd`
- 资料新增或修改后需手动点击“重建索引”（顶栏会提示“有 N 个文件变化”，增量更新只处理变化的文件）
- 同一时间索引对应一组目录；更换目录列表后，不在列表中的旧文件会从知识库移除（磁盘文件不受影响）
- 4GB 显存下建议使用 4B 级小模型与 `num_ctx=4096`
- 修改 `embed_model`、`chunk_size`、`chunk_overlap` 后需要删除 `rag.db` 重新索引才能完全生效
- 开发中的改动在 `dev` 分支，`main` 为稳定版
