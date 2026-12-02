[简体中文](README.md) | [English](README_EN.md)

一种把 Vibe Coding 项目的技术文档 做成 RAG，让 Codex 每轮 user prompt 后都检索一遍的方法，使用 Hook 强制注入。

**想象：** Codex 每次开发、改 bug 的时候，用户输入要求改的错误，Codex 都要借助正则表达式和 read file 去翻既往设计（浪费时间还容易找错）。

本项目采用 RAG 的方式强行对一个 session 注入文档 chunk，使得 AI 获得项目专属记忆，同时占用最小开销，相当于一个产品经理和一个架构师随时盯着 Codex 开发。

我称之为 **“最简单的招募产品经理和架构师”智能体开发方案**，尤其适合非顶级 AI 使用（如 ChatGPT sol、DeepSeek-flash）。

# 技术文档 RAG 部署

## 配置

在 `构建索引.py` 顶部设置本项目的文档、SQLite、embedding 服务和 Token：

```python
工程根 = Path(__file__).resolve().parents[2]
默认文档 = 工程根 / "文档" / "技术文档.md"
默认数据库 = Path(__file__).resolve().parent / "技术文档.sqlite3"
默认嵌入端点 = "http://192.168.100.71:17861"
默认Token文件 = Path.home() / ".codex" / "secrets" / "embedding_token"
```

`mcp_server.py` 直接复用这些值；手工执行 `构建索引.py` 时也使用相同默认值，不配置项目参数环境变量。

目标 embedding 服务需提供 `/health`、`/info`、`/embed`。Token 文件仅存 Bearer Token 本身。

## 安装

1. 将本目录放到目标工程，默认目录结构为 `<工程>/文档/RAG/`。
2. 使用 Python 3.14，并按 `requirements.txt` 准备 Python 环境。
3. 按指定会话修改 `允许会话.json` 中的示例 `session_id` 和工作区根目录。
4. 建立 `C:\Users\Cary\.codex\doc_rag` 到本目录的 Junction；实际用户名按目标机替换。
5. 将 `hooks.json` 安装为 `C:\Users\Cary\.codex\hooks.json`，按目标机用户名和路径替换示例路径。
6. 在 `C:\Users\Cary\.codex\config.toml` 的 `hooks.state` 写入 Hook 的 `currentHash`。
7. 从工程根注册 MCP：

```powershell
codex mcp add doc_rag -- `
  '.\文档\RAG\.venv\Scripts\python.exe' `
  '.\文档\RAG\mcp_server.py'
```

8. 新建 Codex 线程后使 Hook 生效。

## 验收

指定会话提交一条消息后，`logs/session-hook.log` 应出现：

```text
matched=true
context_chars > 0
```

其他会话调用 `doc_rag` 时，`PreToolUse` 应返回拒绝。指定会话直接调用 `rag_status`，应返回 SQLite 状态和 embedding 健康状态。

`PreToolUse` 的 matcher 必须使用正则
`^mcp__doc_rag(?:::|__)?rag_.+$`。仅写 `doc_rag` 会被 Codex 当作
完整精确匹配，无法命中实际 MCP 工具名，导致 Hook 不执行。

# 技术文档 SQLite RAG

## 索引对象

默认只索引持续维护且当前最完整的：

```text
文档/技术文档.md
```

必须在 System Prompt 要求 Codex 持续维护同一文档，并每次开发后都在后面更新写本次开发架构和完成内容！

## 连接向量模型

`192.168.100.71:17861` 对应远端 Qwen3-Embedding-8B 服务。
注意需要更改对应端口和填写Bearer token等

## 构建或增量更新

在工程根执行：

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' sync
```

解析器使用 `markdown-it-py 4.3.0`。文档先保存完整 Markdown 原文，再按
标题、段落、列表、表格、引用、围栏代码和缩进代码生成结构块。检索块只在结构边界
之间组合，表格与代码围栏不按字符窗口拆开。

文档大小、mtime、全文 SHA-256 和索引器版本均匹配时跳过；否则重建结构块。

向量使用“完整标题路径 + 结构路径 + 代码语言 + 完整 Markdown 原文”的块级
SHA-256 缓存，只请求远端编码新增或变化的块，未变化块直接复用 SQLite 中的
float32 向量。

如果修改了 `构建索引.py` 的分块或标题解析规则，必须递增脚本中的 `索引器版本`；下次 `sync` 会自动重建，避免旧分块格式残留。

需要增加另一份长期维护的 Markdown 时，可重复传入 `--source`：

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' sync `
  --source '.\文档\技术文档.md' `
  --source '.\文档\README.md'
```

## 检索

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search '智能体运行时检查点如何恢复' --limit 10 --json
```

返回字段包含：

```json
{
  "chunk_id": 123,
  "source": "文档/技术文档.md",
  "heading": "章节标题",
  "heading_path": "一级标题 / 二级标题",
  "line_start": 100,
  "line_end": 180,
  "fts_rank": 4,
  "semantic_rank": 1,
  "semantic_score": 0.81,
  "rrf_score": 0.032,
  "section_rerank_score": 0.78,
  "snippet": "命中片段",
  "content": "精排命中块的完整 Markdown 切片",
  "block_types": ["标题", "段落", "围栏代码"],
  "code_languages": ["python"],
  "structure_paths": ["标题", "段落", "围栏代码"]
}
```

`fts_rank` 是 BM25 排名，`semantic_rank` 是 Qwen3 余弦排名，`rrf_score` 用于融合排序，`section_rerank_score` 是同一 Embedding-8B 对完整章节二次编码后的精排分数。`line_start` 和 `line_end` 可直接回到源文档核对原文。

实测 8B 模型的精排质量已经很好，如果有条件，推荐使用更好的模型做精排，如 Qwen3.8-27B 等。如果使用生成式人工智能模型，注意关掉 thinking、控制并发，或使用专门的 vllm 向量模型接口。此处提供思路，供读者继续研究，欢迎提交 PR。

默认 hybrid 返回：

```text
results            精排后的 Top-N 命中元数据和完整块正文
context_blocks     完整章节证据块
compiled_context   只含精排后的原始 Markdown 正文，不含索引元数据
```

只做关键词检索：

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search 'OpenShell 沙箱删除' --mode fts --json
```

只做语义检索：

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search '图节点执行暂停后怎样继续' --mode semantic --json
```

默认 `hybrid`。远端服务或隧道不可用时，语义和混合检索明确失败，不静默降级。

默认检索规模：

```text
Top-K：RRF 后取 50 个候选进入二阶段 section 精排
Top-N：精排后返回 10 个完整章节证据
```

## 状态

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' stats
```

## 完整性检查

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' verify
```

该命令检查 SQLite、外键、FTS5 外部内容、块哈希、向量长度和单位向量范数，
并额外验证完整原文哈希、结构块数量、块起止行、块原文和代码围栏数量。

## 文件目录

`文档/RAG/` 整体不进入 Git，SQLite、脚本和说明都只保留在本机。

Token 固定保存在：

```text
C:\Users\Cary\.codex\secrets\embedding_token
```

Token 不进入工程和 Git。

## Hook 更新后的重新注册

每次修改 `.codex\hooks.json` 中的 Hook 事件、命令、匹配器、
异步设置、超时或上下文限制后，都必须重新加载 Hook 注册并完成一次成功 Probe。

1. 完全重启 Codex 运行时，或在 Hook 管理界面重新载入配置。
2. 调用 app-server 的 `hooks/list`，确认目标 Hook：
   - `enabled=true`
   - `trustStatus=trusted`
   - `currentHash` 与 `config.toml` 中对应的 `trusted_hash` 完全一致
3. 在原指定 session 提交一条测试消息。
4. 确认 `logs/session-hook.log` 新增：
   - 当前时间
   - 指定 session ID
   - `context_chars > 0`
5. 在非指定 session 请求一次 `doc_rag` 工具，确认 `PreToolUse` hook 返回拒绝，
   并在 app-server 中显示工具调用被阻止。

# Codex Session RAG：自动 Hook + 主动 MCP ACL

## 作用边界

该 hook 只对 `允许会话.json` 中 `id + cwd` 成对匹配的指定 session 生效。例如：

```text
01a03ccb-e18b-74f0-bf01-6ff6ee2d8b49
C:\Users\Cary\Documents\Codex\Project01
```

Codex 的用户级 `hooks.json` 是所有 session 共享的注册入口；脚本读取
`session_id` 与 `cwd` 后成对过滤。其他 session 立即退出，不输出上下文、
不调用 RAG；日志会记录 `matched=false` 和跳过原因，便于排查。

`doc_rag` MCP 继续全局注册，供指定 session 主动调用。另由 `PreToolUse`
hook 调用 `tool_guard.py`：其他 session 命中 `doc_rag` 时 exit 2，
Codex 在工具执行前拒绝；指定 session 的 `session_id + cwd` 命中白名单时放行。

这说明其他会话可能仍能看到工具名，但不会获得 RAG 输出。

## 触发方式

事件：

```text
UserPromptSubmit
```

每次用户向指定 session 提交任务时，在模型收到任务前：

```text
读取 prompt
→ 自动调用 doc_rag.rag_search
→ 自动增量同步《技术文档》
→ 取得 compiled_context
→ 写入 hookSpecificOutput.additionalContext
→ 模型带着完整项目文档上下文开始开发
```

用户无需额外说“查文档”。


`hooks.json` 注册 `UserPromptSubmit`；
`config.toml` 的 `hooks.state` 保存可信哈希；
`.codex\doc_rag` 是指向 RAG 目录的 ASCII 路径 Junction，供 Windows hook
runner 稳定启动；`session_hook.py` 负责自动检索，`tool_guard.py` 负责指定会话
主动 MCP 调用前的精确 ACL。
`允许会话.json` 保存允许的 `id + cwd` 对；新增会话必须两项同时登记。

hook 标准输出使用 ASCII JSON 转义，避免 Windows GBK 控制台无法编码文档中的
数学符号。
hook 输入先按 UTF-8 安全解码，再把孤立代理字符替换掉；否则 Windows 控制台
输入可能使 embedding 请求在 `.encode("utf-8")` 处失败。

## 验证

指定会话输入的 hook 输出应包含：

```text
hookEventName=UserPromptSubmit
additionalContext=<doc_rag>技术文档.MD证据：...</doc_rag>
```

其他 session 输入必须得到空输出，并在 `logs\session-hook.log` 记录
`matched=false`：

```text
输出长度 = 0
matched=false reason=session_not_allowed
```

Codex app-server 的 `hooks/list` 中该 hook 状态应为 `trusted`。

## Hook 运行环境边界

hook 配置在 Codex 线程创建时进入线程运行环境。已经运行的长期旧线程不会热加载
后来新增的 hook；即使 app-server 的 `hooks/list` 显示 trusted，旧线程也不会执行。
修改 hook 或新增允许会话后，应新建 Codex 线程验证，不把“当前线程没有日志”
误判为白名单脚本失败。

## Windows PowerShell 命令写法

Windows 会话使用 PowerShell 执行命令 hook 时，`commandWindows` 必须以 PowerShell
调用运算符 `&` 开头：

```json
"commandWindows": "& \"C:\\Users\\Cary\\.codex\\doc_rag\\.venv\\Scripts\\python.exe\" \"C:\\Users\\Cary\\.codex\\doc_rag\\session_hook.py\""
```

如果省略 `&`，PowerShell 会把第一个带引号的路径当作表达式，在 Python 启动前直接
退出。app-server 中表现为：

```text
hook/started
→ hook/completed status=failed
→ entries=[{kind:error,text:"hook exited with code 1"}]
```

此时 `session-hook.log` 没有新增记录，因为 `session_hook.py` 尚未收到 stdin。

`PreToolUse` 的 `commandWindows` 还必须在末尾显式透传子进程退出码：

```json
"commandWindows": "& \"C:\\Users\\Cary\\.codex\\doc_rag\\.venv\\Scripts\\python.exe\" \"C:\\Users\\Cary\\.codex\\doc_rag\\tool_guard.py\"; exit $LASTEXITCODE"
```

如果 `PreToolUse` 省略 `&`，同样会在 Python 启动前失败；此时 `tool_guard.py`
尚未收到 stdin。

`PreToolUse` 的 `tool_guard.py` 如果省略 `; exit $LASTEXITCODE`，返回的拒绝码
`2` 会被 PowerShell 折叠为 `1`；Codex 只将精确的 `2` 解释为阻断，因此
受保护工具仍会执行。

修改 `hooks.json` 后，必须以 app-server `hooks/list` 返回的 `currentHash` 更新
`config.toml` 中对应 `hooks.state.*.trusted_hash`，确认 `trustStatus=trusted`。
随后用新线程执行一次成功 Probe；成功标准是 hook/completed 为 `completed`，
`session-hook.log` 新增记录，匹配会话的 `context_chars > 0`。

# 技术文档 RAG：指定会话主动 MCP + 自动 Hook

## 服务

```text
文档/RAG/mcp_server.py
```

传输方式：stdio。

工具：

| 工具 | 用途 |
| --- | --- |
| `rag_search` | 语义+关键词召回 → RRF → 同模型 section 精排 → 完整 Markdown 上下文 |
| `rag_fetch` | 按 `chunk_id` 读取完整 Markdown 切片、结构和出处 |
| `rag_status` | 查看 SQLite、模型指纹和 embedding 健康状态 |
| `rag_sync` | 文档和向量增量更新 |

默认检索预算：

```text
Top-K（进入精排）= 50
Top-N（最终返回）= 10
```

## 独立环境

```text
文档/RAG/.venv
MCP SDK 2.3.0
markdown-it-py 4.3.0
```
完整依赖版本见 `文档/RAG/requirements.txt`。

## Codex 接入边界

全局注册 `doc_rag` MCP，让指定会话保留 `rag_search` / `rag_fetch` /
`rag_status` / `rag_sync` 的主动调用能力。

由于 Codex 的 MCP 注册是用户级全局配置，另加 `PreToolUse` hook：

```text
其他 session 调用 doc_rag
→ tool_guard.py 精确校验 session_id + cwd
→ 不匹配时 exit 2
→ Codex 阻止工具执行，不产生 RAG 输出
```

指定会话命中白名单时放行；普通工具不受影响。

全局注册命令：

```powershell
codex mcp add doc_rag --env PYTHONIOENCODING=utf-8 --env PYTHONUNBUFFERED=1 -- `
  '.\文档\RAG\.venv\Scripts\python.exe' `
  '.\文档\RAG\mcp_server.py'
```

指定会话同时保留用户级 `UserPromptSubmit` hook 自动注入：

```text
hooks.json
→ session_hook.py
→ 精确校验 session_id + cwd
→ mcp_server.rag_search()
→ additionalContext
```

其他会话可能仍看到全局 MCP 工具名，但调用会在 `PreToolUse` 阶段被拒绝；
它们也不会收到 hook 上下文。


修改 hooks 或 MCP 配置后应重启客户端或新建线程验证；已运行的旧线程
不会热加载新增的 `PreToolUse` 规则。


## 使用约定

指定会话的技术事实由 hook 自动注入，模型直接使用注入的 `compiled_context`。
`compiled_context` 只包含精排后的完整 Markdown 正文，不包含文档名、SHA-256、
标题路径、行号、结构类型、代码语言或“证据 N”标题。

需要引用或审计时，从结构化的 `results`、`context_blocks` 或 `rag_fetch`
读取以下字段：

指定会话使用 `UserPromptSubmit` harness hook 自动检索文档，不依赖用户额外提醒。hook 文件：

```text
C:\Users\Cary\.codex\hooks.json
C:\Users\Cary\.codex\doc_rag\session_hook.py
C:\Users\Cary\.codex\doc_rag\tool_guard.py
```

hook 输入中的 `session_id` 必须精确等于指定session，例如：

```text
01a03ccb-e18b-74f0-bf01-6ff6ee2d8b49
```

否则脚本立即退出，不产生 `additionalContext`。单会话 hook 的当前哈希已在用户级
`hooks.state` 中标记为 trusted。`rag_search` 同时会自动检测《技术文档》变化并增量同步。
hook 在读取 stdin 后会替换无法编码的孤立代理字符，避免 Windows 控制台输入导致
embedding 请求 UTF-8 编码失败。

```text
source
source_sha256
heading_path
line_start
line_end
block_types
code_languages
structure_paths
```

返回的 `content` 是原始 Markdown 行区间，不是去掉标题和代码标记的纯文本。
`context_blocks` 和 `rag_fetch` 中的结构摘要仅用于程序化审计，不会再次拼入
`compiled_context`。

RAG 目录和索引不进入 Git。技术文档可以进入 Git，便于 Codex 记得更新（提交远端时需要再排除到干净分支）
