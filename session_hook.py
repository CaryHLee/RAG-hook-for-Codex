"""仅白名单 Codex session 生效的 UserPromptSubmit RAG hook。

hook 在模型看到用户任务之前运行。只有 session_id 与 cwd 同时精确匹配
允许会话.json 时，才自动检索项目文档并返回 additionalContext。
其他会话返回空输出，并记录跳过原因。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


# Windows PowerShell/Codex hook runner may inherit GBK console encodings.
# Pin hook I/O to UTF-8 so Chinese RAG context survives the process boundary.
for _流 in (sys.stdin, sys.stdout, sys.stderr):
    _重配 = getattr(_流, "reconfigure", None)
    if callable(_重配):
        _重配(encoding="utf-8", errors="replace")


RAG_DIR = Path(__file__).resolve().parent
HOOK_LOG = RAG_DIR / "logs" / "session-hook.log"
ALLOWED_SESSIONS = RAG_DIR / "允许会话.json"


def _安全文本(值: object) -> str:
    """清理 hook 输入中的孤立代理字符，避免 UTF-8 编码在 RAG 边界失败。

    Codex 在 Windows 上可能把无法解码的控制台字节保留成 ``surrogateescape``
    字符。JSON 和日志可以暂时承载它们，但 embedding 请求和 SQLite 文本参数
    不能带孤立代理字符；这里在进入 RAG 前统一替换为可编码文本。
    """
    文本 = str(值 or "")
    return 文本.encode("utf-8", errors="replace").decode("utf-8")


def _解码标准输入(原始输入: bytes) -> str:
    """优先按 UTF-8 解码；兼容 Windows PowerShell 可能传入的 UTF-16/GB18030。"""
    if 原始输入.startswith((b"\xff\xfe", b"\xfe\xff")):
        return 原始输入.decode("utf-16", errors="strict")
    try:
        return 原始输入.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return 原始输入.decode("gb18030", errors="strict")


def _规范路径(路径: str) -> str:
    """把 hook 传入的 cwd 规范成可比较的绝对路径。"""
    return os.path.normcase(os.path.abspath(_安全文本(路径)))


def _读取允许会话() -> list[tuple[str, str]]:
    """读取精确会话白名单；配置损坏时明确失败，不扩大到其他会话。"""
    payload = json.loads(ALLOWED_SESSIONS.read_text(encoding="utf-8"))
    项们 = payload.get("sessions")
    if not isinstance(项们, list) or not 项们:
        raise ValueError("允许会话.json 缺少非空 sessions")
    结果: list[tuple[str, str]] = []
    for 项 in 项们:
        if not isinstance(项, dict):
            raise ValueError("允许会话项必须是对象")
        会话 = str(项.get("id") or "").strip()
        工作目录 = str(项.get("cwd") or "").strip()
        if not 会话 or not 工作目录:
            raise ValueError("允许会话项必须同时提供 id 与 cwd")
        结果.append((会话, _规范路径(工作目录)))
    return 结果


def _会话允许(session_id: str, cwd: str, 允许项们: list[tuple[str, str]]) -> bool:
    """session_id 与 cwd 必须成对匹配，严禁按单一 cwd 放大作用域。"""
    当前目录 = _规范路径(cwd)
    return any(会话 == session_id and 目录 == 当前目录 for 会话, 目录 in 允许项们)


def log_invocation(
    session_id: str,
    cwd: str,
    matched: bool,
    context_chars: int = 0,
    reason: str = "",
    error: str = "",
) -> None:
    """记录会话、目录和结果，不写用户 prompt、密钥或文档正文。"""
    HOOK_LOG.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with HOOK_LOG.open("a", encoding="utf-8") as stream:
        stream.write(
            f"{timestamp} session_id={session_id} matched={str(matched).lower()} "
            f"cwd={json.dumps(cwd, ensure_ascii=True)} context_chars={context_chars}"
            f"{f' reason={reason}' if reason else ''}"
            f"{f' error={json.dumps(error, ensure_ascii=True)}' if error else ''}\n"
        )


def main() -> int:
    """读取 hook 输入，按 session 精确隔离后注入完整 RAG 上下文。"""
    try:
        输入流 = getattr(sys.stdin, "buffer", None)
        原始输入 = (
            输入流.read()
            if 输入流 is not None
            else sys.stdin.read().encode("utf-8", errors="replace")
        )
        payload = json.loads(_解码标准输入(原始输入))
    except Exception:
        return 0

    session_id = _安全文本(payload.get("session_id", ""))
    cwd = _安全文本(payload.get("cwd", ""))
    try:
        允许项们 = _读取允许会话()
    except Exception as error:
        log_invocation(
            session_id,
            cwd,
            matched=False,
            reason="allowlist_invalid",
            error=str(error),
        )
        print(
            json.dumps(
                {
                    "continue": True,
                    "systemMessage": f"doc_rag 自动检索白名单读取失败：{error}",
                },
                ensure_ascii=True,
            )
        )
        return 0

    # 用户级 hooks.json 是所有会话共享的注册入口；
    # 只有 session_id 与 cwd 成对命中白名单才执行，其他会话零输出、零 RAG 调用。
    if not _会话允许(session_id, cwd, 允许项们):
        log_invocation(session_id, cwd, matched=False, reason="session_not_allowed")
        return 0

    prompt = _安全文本(payload.get("prompt", "")).strip()
    if not prompt:
        log_invocation(session_id, cwd, matched=True, reason="empty_prompt")
        return 0

    sys.path.insert(0, str(RAG_DIR))
    try:
        import mcp_server

        search_text = mcp_server.rag_search(
            query=prompt,
            mode="hybrid",
            limit=10,
            candidate_k=50,
            rerank=True,
            expand_sections=True,
        )
        result = json.loads(search_text)
        context = _安全文本(result.get("compiled_context", "")).strip()
        if not context:
            return 0

        additional_context = (
            "<doc_rag>\n"
            "技术文档.MD证据：\n\n"
            f"{context}\n"
            "</doc_rag>"
        )
        output = {
            "continue": True,
            "suppressOutput": True,
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": additional_context,
            },
        }
        # hook 的标准输出固定用 ASCII JSON 转义，
        # 避免 Windows 控制台使用 GBK 时无法编码文档中的数学符号。
        print(json.dumps(output, ensure_ascii=True))
        log_invocation(session_id, cwd, matched=True, context_chars=len(additional_context))
        return 0
    except Exception as error:
        # 不阻断开发任务；错误显示为系统消息，便于发现 RAG 自身的故障。
        错误文本 = _安全文本(error)
        log_invocation(session_id, cwd, matched=True, reason="rag_failed", error=错误文本)
        print(
            json.dumps(
                {
                    "continue": True,
                    "systemMessage": f"doc_rag 自动检索失败：{错误文本}",
                },
                ensure_ascii=True,
            )
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
