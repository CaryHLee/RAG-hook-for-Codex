[简体中文](README.md) | [English](README_EN.md)

A method for turning the technical documentation of a Vibe Coding project into a RAG that Codex searches after every user prompt, with forced injection through a Hook.

**Imagine:** whenever Codex develops a feature or fixes a bug, after the user describes the error that needs correcting, Codex has to search through earlier design material using regular expressions and `read file` (which wastes time and easily finds the wrong thing).

This project uses RAG to forcibly inject documentation chunks into one session, giving the AI project-specific memory while keeping overhead to a minimum. It is like having a product manager and an architect continuously watching over Codex as it develops.

I call this the **"simplest agent-development method for recruiting a product manager and an architect"**. It is particularly suitable for non-frontier AI models (such as ChatGPT sol and DeepSeek-flash).

# Technical Documentation RAG Deployment

## Configuration

At the top of `构建索引.py`, configure this project's documentation, SQLite database, embedding service, and Token:

```python
工程根 = Path(__file__).resolve().parents[2]
默认文档 = 工程根 / "文档" / "技术文档.md"
默认数据库 = Path(__file__).resolve().parent / "技术文档.sqlite3"
默认嵌入端点 = "http://192.168.100.71:17861"
默认Token文件 = Path.home() / ".codex" / "secrets" / "embedding_token"
```

`mcp_server.py` reuses these values directly; when `构建索引.py` is run manually, it also uses the same defaults, without configuring project-parameter environment variables.

The target embedding service must provide `/health`, `/info`, and `/embed`. The Token file stores only the Bearer Token itself.

## Installation

1. Place this directory in the target project. The default directory structure is `<project>/文档/RAG/`.
2. Use Python 3.14 and prepare the Python environment according to `requirements.txt`.
3. Modify the example `session_id` and workspace root in `允许会话.json` according to the specified session.
4. Create a Junction from `C:\Users\Cary\.codex\doc_rag` to this directory; replace the actual username according to the target machine.
5. Install `hooks.json` as `C:\Users\Cary\.codex\hooks.json`, replacing the example paths according to the target machine's username and paths.
6. Write the Hook's `currentHash` into `hooks.state` in `C:\Users\Cary\.codex\config.toml`.
7. Register the MCP from the project root:

```powershell
codex mcp add doc_rag -- `
  '.\文档\RAG\.venv\Scripts\python.exe' `
  '.\文档\RAG\mcp_server.py'
```

8. Create a new Codex thread so that the Hook takes effect.

## Acceptance

After submitting a message in the specified session, `logs/session-hook.log` should contain:

```text
matched=true
context_chars > 0
```

When another session calls `doc_rag`, `PreToolUse` should return a rejection. When the specified session calls `rag_status` directly, it should return the SQLite status and embedding health status.

The `PreToolUse` matcher must use the regular expression
`^mcp__doc_rag(?:::|__)?rag_.+$`. A matcher containing only `doc_rag` is
treated as an exact match, so it does not match actual MCP tool names and the
hook never starts.

# Technical Documentation SQLite RAG

## Indexed Objects

By default, only the continuously maintained and currently most complete document is indexed:

```text
文档/技术文档.md
```

The System Prompt must require Codex to continuously maintain the same document and, after every development task, append the architecture and completed content from that development task!

## Connecting to the Vector Model

`192.168.100.71:17861` corresponds to the remote Qwen3-Embedding-8B service.
Note that the corresponding port must be changed and the Bearer token and other required values must be filled in.

## Build or Incremental Update

Run the following in the project root:

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' sync
```

The parser uses `markdown-it-py 4.3.0`. The complete raw Markdown source is stored first, and structural blocks are then generated from headings, paragraphs, lists, tables, quotations, fenced code, and indented code. Retrieval blocks are assembled only within structural boundaries; tables and fenced code are not split by character windows.

If the document size, mtime, full-text SHA-256, and indexer version all match, the update is skipped; otherwise, the structural blocks are rebuilt.

Vectors use a block-level SHA-256 cache based on the complete heading path, structural path, code language, and complete raw Markdown source. Only new or changed blocks are sent to the remote encoder; unchanged blocks directly reuse the float32 vectors stored in SQLite.

If the chunking or heading-parsing rules in `构建索引.py` are changed, the `索引器版本` in the script must be incremented; the next `sync` will automatically rebuild and avoid retaining the old chunk format.

To add another Markdown document that will be maintained over the long term, pass `--source` repeatedly:

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' sync `
  --source '.\文档\技术文档.md' `
  --source '.\文档\README.md'
```

## Retrieval

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search '智能体运行时检查点如何恢复' --limit 10 --json
```

The returned fields include:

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

`fts_rank` is the BM25 ranking, `semantic_rank` is the Qwen3 cosine ranking, `rrf_score` is used for fused ranking, and `section_rerank_score` is the reranking score produced after the same Embedding-8B model encodes the complete section a second time. `line_start` and `line_end` can be used to return directly to the source document to verify the original text.

The 8B model already provides strong reranking quality in our tests. When resources permit, a stronger reranking model such as Qwen3.8-27B is recommended. If using a generative AI model, disable thinking, control concurrency, or use a dedicated vLLM vector-model interface. These ideas are provided for further research, and pull requests are welcome.

The default hybrid response returns:

```text
results            Metadata and complete block bodies for the Top-N hits after reranking
context_blocks     Complete-section evidence blocks
compiled_context   Only the reranked raw Markdown bodies, with no index metadata
```

Keyword-only retrieval:

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search 'OpenShell 沙箱删除' --mode fts --json
```

Semantic-only retrieval:

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' search '图节点执行暂停后怎样继续' --mode semantic --json
```

The default mode is `hybrid`. If the remote service or tunnel is unavailable, semantic and hybrid retrieval fail explicitly and do not silently degrade.

Default retrieval scale:

```text
Top-K: after RRF, 50 candidates enter second-stage section reranking
Top-N: after reranking, return 10 complete-section evidence blocks
```

## Status

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' stats
```

## Integrity Check

```powershell
& '.\文档\RAG\.venv\Scripts\python.exe' '.\文档\RAG\构建索引.py' verify
```

This command checks SQLite, foreign keys, FTS5 external content, block hashes, vector dimensions, and unit-vector norms. It additionally verifies the complete source-text hash, structural block count, block start and end lines, block source text, and fenced-code block count.

## File Directory

The entire `文档/RAG/` directory does not enter Git; the SQLite database, scripts, and documentation are kept only on the local machine.

The Token is stored at the fixed location:

```text
C:\Users\Cary\.codex\secrets\embedding_token
```

The Token does not enter the project and does not enter Git.

## Re-registering After a Hook Update

Whenever the Hook event, command, matcher, asynchronous setting, timeout, or context limit in `.codex\hooks.json` is changed, the Hook registration must be reloaded and one successful Probe must be completed.

1. Fully restart the Codex runtime, or reload the configuration in the Hook management interface.
2. Call app-server's `hooks/list` and confirm that the target Hook has:
   - `enabled=true`
   - `trustStatus=trusted`
   - a `currentHash` that exactly matches the corresponding `trusted_hash` in `config.toml`
3. Submit a test message in the original specified session.
4. Confirm that `logs/session-hook.log` has a new entry containing:
   - the current time
   - the specified session ID
   - `context_chars > 0`
5. Request the `doc_rag` tool once from a non-specified session, confirm that the `PreToolUse` hook returns a rejection, and confirm that the app-server displays the blocked tool call.

# Codex Session RAG: Automatic Hook + Active MCP ACL

## Scope

This hook takes effect only for a specified session that matches both `id` and `cwd` as a pair in `允许会话.json`. For example:

```text
01a03ccb-e18b-74f0-bf01-6ff6ee2d8b49
C:\Users\Cary\Documents\Codex\Project01
```

Codex's user-level `hooks.json` is a registration entry point shared by all sessions; the script reads `session_id` and `cwd` and filters on both as a pair. Other sessions exit immediately without outputting context or calling RAG; the log records `matched=false` and the reason for skipping, to assist with troubleshooting.

The `doc_rag` MCP remains globally registered so that the specified session can actively call it. In addition, a `PreToolUse` hook calls `tool_guard.py`: when another session targets `doc_rag`, it exits with code 2, and Codex rejects the call before the tool executes; when the specified session's `session_id + cwd` matches the allowlist, the call is allowed.

This means that other sessions may still see the tool name, but they do not receive RAG output.

## Triggers

Event:

```text
UserPromptSubmit
```

Each time the user submits a task to the specified session, before the model receives the task:

```text
read prompt
→ automatically call doc_rag.rag_search
→ automatically synchronize 《技术文档》 incrementally
→ obtain compiled_context
→ write hookSpecificOutput.additionalContext
→ the model starts development with the full project documentation context
```

The user does not need to explicitly say "check the documentation".


`hooks.json` registers `UserPromptSubmit`;
`hooks.state` in `config.toml` stores the trusted hash;
`.codex\doc_rag` is an ASCII-path Junction pointing to the RAG directory, allowing the Windows hook runner to start reliably; `session_hook.py` is responsible for automatic retrieval, and `tool_guard.py` is responsible for precise ACL before active MCP calls from the specified session.
`允许会话.json` stores the allowed `id + cwd` pairs; a new session must register both items at the same time.

Hook standard output uses ASCII JSON escaping to prevent the Windows GBK console from failing to encode mathematical symbols in the documentation.
Hook input is first decoded safely as UTF-8, and then isolated surrogate characters are replaced; otherwise, input from the Windows console may cause the embedding request to fail at `.encode("utf-8")`.

## Verification

Hook output for input in the specified session should contain:

```text
hookEventName=UserPromptSubmit
additionalContext=<doc_rag>技术文档.MD证据：...</doc_rag>
```

Input from other sessions must produce empty output, and `logs\session-hook.log` must record `matched=false`:

```text
输出长度 = 0
matched=false reason=session_not_allowed
```

In Codex app-server's `hooks/list`, the hook status should be `trusted`.

## Hook Runtime Environment Boundary

The hook configuration enters the thread runtime environment when the Codex thread is created. Long-running old threads that are already running do not hot-load Hooks added later; even if app-server's `hooks/list` shows `trusted`, the old thread will not execute them. After modifying a hook or adding an allowed session, create a new Codex thread for verification; do not mistake "no log entry in the current thread" for a failure of the allowlist script.

## Windows PowerShell Command Syntax

When a Windows session uses PowerShell to execute a command hook, `commandWindows` must begin with the PowerShell invocation operator `&`:

```json
"commandWindows": "& \"C:\\Users\\Cary\\.codex\\doc_rag\\.venv\\Scripts\\python.exe\" \"C:\\Users\\Cary\\.codex\\doc_rag\\session_hook.py\""
```

If `&` is omitted, PowerShell treats the first quoted path as an expression and exits directly before Python starts. This appears in app-server as:

```text
hook/started
→ hook/completed status=failed
→ entries=[{kind:error,text:"hook exited with code 1"}]
```

At this point, `session-hook.log` has no new entry because `session_hook.py` has not yet received stdin.

The `commandWindows` value for `PreToolUse` must explicitly propagate the child process exit code:

```json
"commandWindows": "& \"C:\\Users\\Cary\\.codex\\doc_rag\\.venv\\Scripts\\python.exe\" \"C:\\Users\\Cary\\.codex\\doc_rag\\tool_guard.py\"; exit $LASTEXITCODE"
```

If `PreToolUse` omits `&`, it also fails before Python starts; at this point,
`tool_guard.py` has not yet received stdin.

If `PreToolUse`'s `tool_guard.py` omits `; exit $LASTEXITCODE`, PowerShell
converts its denial exit code `2` into `1`. Codex treats only the exact value
`2` as a block, so the protected tool still executes.

After modifying `hooks.json`, the corresponding `hooks.state.*.trusted_hash` in `config.toml` must be updated with the `currentHash` returned by app-server `hooks/list`, and `trustStatus=trusted` must be confirmed.
Then run one successful Probe with a new thread; the success criteria are that hook/completed is `completed`, `session-hook.log` has a new entry, and the matching session has `context_chars > 0`.

# Technical Documentation RAG: Active MCP + Automatic Hook for the Specified Session

## Service

```text
文档/RAG/mcp_server.py
```

Transport: stdio.

Tools:

| Tool | Purpose |
| --- | --- |
| `rag_search` | Semantic + keyword recall → RRF → section reranking with the same model → complete Markdown context |
| `rag_fetch` | Read the complete Markdown slice, structure, and provenance by `chunk_id` |
| `rag_status` | View SQLite, model fingerprint, and embedding health status |
| `rag_sync` | Incremental update of documentation and vectors |

Default retrieval budget:

```text
Top-K (entering reranking) = 50
Top-N (final return) = 10
```

## Independent Environment

```text
文档/RAG/.venv
MCP SDK 2.3.0
markdown-it-py 4.3.0
```
See `文档/RAG/requirements.txt` for the complete dependency versions.

## Codex Integration Boundary

Register the `doc_rag` MCP globally so that the specified session retains the ability to actively call `rag_search` / `rag_fetch` / `rag_status` / `rag_sync`.

Because Codex MCP registration is a user-level global configuration, add a `PreToolUse` hook as well:

```text
another session calls doc_rag
→ tool_guard.py precisely checks session_id + cwd
→ exit 2 when they do not match
→ Codex blocks tool execution and produces no RAG output
```

The specified session is allowed when it matches the allowlist; ordinary tools are unaffected.

Global registration command:

```powershell
codex mcp add doc_rag --env PYTHONIOENCODING=utf-8 --env PYTHONUNBUFFERED=1 -- `
  '.\文档\RAG\.venv\Scripts\python.exe' `
  '.\文档\RAG\mcp_server.py'
```

The specified session also retains automatic injection through the user-level `UserPromptSubmit` hook:

```text
hooks.json
→ session_hook.py
→ precisely check session_id + cwd
→ mcp_server.rag_search()
→ additionalContext
```

Other sessions may still see the global MCP tool names, but their calls are rejected at the `PreToolUse` stage; they also do not receive hook context.


After modifying hooks or MCP configuration, restart the client or create a new thread for verification; old threads that are already running do not hot-load newly added `PreToolUse` rules.


## Usage Conventions

Technical facts for the specified session are injected automatically by the hook, and the model directly uses the injected `compiled_context`.
`compiled_context` contains only the reranked complete Markdown body; it does not contain document names, SHA-256, heading paths, line numbers, structural types, code languages, or "Evidence N" headings.

When citations or audits are needed, read the following fields from the structured `results`, `context_blocks`, or `rag_fetch`:

The specified session uses the `UserPromptSubmit` harness hook to retrieve documentation automatically and does not depend on additional reminders from the user. Hook files:

```text
C:\Users\Cary\.codex\hooks.json
C:\Users\Cary\.codex\doc_rag\session_hook.py
C:\Users\Cary\.codex\doc_rag\tool_guard.py
```

The `session_id` in the hook input must exactly equal the specified session, for example:

```text
01a03ccb-e18b-74f0-bf01-6ff6ee2d8b49
```

Otherwise, the script exits immediately and does not produce `additionalContext`. The current hash of the single-session hook is already marked as trusted in the user-level `hooks.state`. `rag_search` also automatically detects changes to 《技术文档》 and synchronizes them incrementally.
After reading stdin, the hook replaces isolated surrogate characters that cannot be encoded, preventing input from the Windows console from causing the embedding request to fail during UTF-8 encoding.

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

The returned `content` is the original Markdown line range, not plain text with headings and code markers removed.
The structural summaries in `context_blocks` and `rag_fetch` are used only for programmatic auditing and are not added to `compiled_context` again.

The RAG directory and index do not enter Git. Technical documentation may enter Git so that Codex remembers to update it (when committing to the remote, exclude it again on a clean branch).
