"""限制 doc_rag MCP 工具只能由指定 Codex 会话调用。

Codex 的 PreToolUse hook 在工具真正执行前运行。指定会话白名单命中时
返回 0，继续调用 MCP；其他 session 返回 2，Codex 以拒绝理由阻止工具执行。
该脚本只拦截 doc_rag 工具，其他工具立即放行。
"""

from __future__ import annotations

import json
import sys

from session_hook import _安全文本, _会话允许, _读取允许会话


def _读取请求() -> dict:
    """从 Codex hook stdin 读取 JSON，安全处理 Windows 控制台字节。"""
    输入流 = getattr(sys.stdin, "buffer", None)
    原始输入 = (
        输入流.read()
        if 输入流 is not None
        else sys.stdin.read().encode("utf-8", errors="replace")
    )
    return json.loads(原始输入.decode("utf-8", errors="replace"))


def main() -> int:
    """按 tool_name + session_id + cwd 做最小权限裁决。"""
    try:
        payload = _读取请求()
    except Exception:
        # 解析失败不应误伤非 RAG 工具；RAG 工具缺少可验证身份时另行拒绝。
        payload = {}

    tool_name = _安全文本(
        payload.get("tool_name")
        or payload.get("toolName")
        or payload.get("name")
        or ""
    )
    # matcher 已配置为 doc_rag；这里再判断一次，防止配置被误改成全局 hook。
    if "doc_rag" not in tool_name.lower():
        return 0

    session_id = _安全文本(
        payload.get("session_id")
        or payload.get("sessionId")
        or payload.get("session", {}).get("id", "")
    )
    cwd = _安全文本(payload.get("cwd") or payload.get("working_directory") or "")
    try:
        allowed = _会话允许(session_id, cwd, _读取允许会话())
    except Exception:
        allowed = False

    if allowed:
        return 0

    reason = (
        "doc_rag 仅允许指定会话调用；"
        f"当前 session_id={session_id or '<missing>'} cwd={cwd or '<missing>'}"
    )
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
