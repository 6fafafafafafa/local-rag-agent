# 本机资料检索 Agent（local-rag-agent）

一个完全在本机运行、离线可用的资料检索与问答助手：把本地文件夹（txt / md / docx / pdf / xlsx / pptx）索引进 SQLite，用 Ollama 上的小模型做检索增强问答（RAG），并支持通过 MCP 协议调用外部工具（时间、员工查询、天气等），带原生桌面窗口与网页界面。

## 功能特性

- **本地 RAG**：文档解析 → 分块 → `bge-m3` 向量化 → SQLite 单文件存储 → 向量 + 关键词混合召回（RRF）→ `qwen3.5:4b` 生成带引用 `[n]` 的回答
- **引用可核验**：回答自动做引用编号校验与修正，界面展示来源片段，点击文件名可直接打开原文件
- **工具调用（MCP）**：内置本地工具 `search_docs` / `list_files`，并通过 stdio JSON-RPC 接入 MCP 服务（`demo`：当前时间、员工查询；`weather`：天气）
- **多格式资料**：`.txt` `.md` `.docx` `.pdf` `.xlsx` `.pptx`，自动兼容 UTF-8 / GBK(GB18030) 编码；支持多目录、增量索引
- **多轮对话**：保留最近几轮对话历史并计入上下文预算；支持“刚才问了什么”这类追问
- **上下文与显存控制**：`search_docs` 结果总量与单条工具结果均有字数上限；索引与问答阶段互斥调度，避免两个模型同时占用显存
- **双界面**：`webui.py` 提供 127.0.0.1 网页版（SSE 流式输出）；`app.py` 用 pywebview 封装为原生桌面窗口，可打包成单个 exe
- **可配置**：程序同目录的 `config.json` 可调整模型、召回数、分块大小、生成参数、提示词等，无需改代码

## 环境要求

- Windows 10/11（桌面版基于 pywebview + WebView2；网页版/CLI 跨平台）
- Python 3.10+
- [Ollama](https://ollama.com/) 已安装并在本机运行（默认 `http://localhost:11434`）
  - 生成模型：`qwen3.5:4b`（`ollama pull qwen3.5:4b`）
  - 向量模型：`bge-m3`（`ollama pull bge-m3`）
- 可选：`pip install pypdf openpyxl`（解析 PDF / Excel 时需要）

## 快速开始

```bash
# 1. 索引资料（默认读取 config.json 的 default_dir，或指定目录，多目录用分号分隔）
python rag.py index "D:\dataindex"

# 2. 命令行提问
python rag.py ask "一线城市出差住宿每晚上限是多少？"
python rag.py search "试用期"     # 只检索不生成
python rag.py list               # 查看已索引文件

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

首次运行会自动在程序目录生成 `config.json`，修改后重启程序生效：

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
| `default_dir` | `D:\dataindex` | 默认资料目录 |
| `system_prompt` / `agent_system_prompt` | 空 | 留空使用内置提示词，填写则覆盖 |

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

## 项目结构

```
rag.py                核心库与 CLI：解析/分块/索引/检索/引用校验/Agent 循环/配置
webui.py              网页服务（ThreadingHTTPServer）：状态、索引、SSE 问答、打开文件、导出记录
webui.html            前端单页（纯文本输出、工具轨迹、来源折叠、多轮历史）
app.py                桌面版入口（pywebview 窗口 + 内置本地服务）与 --selftest 自检
mcp_client.py         纯标准库 MCP 客户端（stdio JSON-RPC）与多服务管理
mcp_demo_server.py    MCP 示例服务：当前时间、员工查询
mcp_weather_server.py MCP 天气服务（uapis.cn）
mcp_runner.py         打包后的 MCP 启动器
mcp_servers.json      MCP 服务列表
config.json           运行配置
eval_web.py           /api/ask 回归问题脚本
tool_test.py          测试模型是否会发起 tool_calls
ground_truth.json     示例资料库的答案事实（评测用）
sample_docs/          示例资料（RAG 笔记、报销制度、入职指南等）
gen_corpus.py         生成测试语料脚本
```

## 已知限制

- 扫描版 PDF（无文字层）不支持 OCR，会被跳过并提示
- 仅支持 `.xlsx`，不支持旧版 `.xls` / `.ppt`
- 资料新增或修改后需手动点击“重建索引”（增量更新，只处理变化的文件）
- 同一时间索引对应一组目录；更换目录列表后，不在列表中的文件会从知识库移除（磁盘文件不受影响）
- 4GB 显存下建议使用 4B 级小模型与 `num_ctx=4096`
