"""验证 Codex Hook matcher 与 doc_rag 会话访问控制。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import session_hook
import tool_guard


仓库根 = Path(__file__).resolve().parents[1]


def _codex匹配器命中(matcher: str, tool_name: str) -> bool:
    """复现 Codex 官方 HookMatcher 的精确匹配与正则匹配分流规则。"""
    if not matcher or matcher == "*":
        # 空 matcher 或通配符会匹配所有工具。
        return True

    if all(
        character.isascii()
        and (character.isalnum() or character in {"_", "|"})
        for character in matcher
    ):
        # 纯字母、数字、下划线和竖线使用精确匹配，竖线用于枚举多个完整工具名。
        return tool_name in matcher.split("|")

    # 含其他字符时按 Codex 官方实现使用 Rust regex 的搜索语义。
    return re.search(matcher, tool_name) is not None


def _读取PreToolUse匹配器() -> str:
    """从仓库 Hook 配置中读取 PreToolUse matcher。"""
    payload = json.loads((仓库根 / "hooks.json").read_text(encoding="utf-8"))
    # 当前配置只有一个 PreToolUse matcher 组，直接取第一个组便于回归断言。
    return payload["hooks"]["PreToolUse"][0]["matcher"]


def _读取PreToolUse处理项() -> dict:
    """从仓库 Hook 配置中读取第一个 PreToolUse 命令处理项。"""
    payload = json.loads((仓库根 / "hooks.json").read_text(encoding="utf-8"))
    # 当前配置只有一个处理器，直接取第一个对象用于校验 Windows 退出码透传。
    return payload["hooks"]["PreToolUse"][0]["hooks"][0]


def test_pre_tool_use_matcher_覆盖实际mcp工具名() -> None:
    """确保配置能命中 doc_rag MCP 工具，而不是只命中裸服务名。"""
    matcher = _读取PreToolUse匹配器()

    # 旧 matcher 是精确匹配，这正是非父会话绕过 Hook 的根因。
    assert matcher != "doc_rag"
    assert _codex匹配器命中("doc_rag", "mcp__doc_rag::rag_status") is False

    # 新 matcher 必须兼容当前 Codex 直接拼接服务名和工具名的内部格式。
    assert _codex匹配器命中(matcher, "mcp__doc_ragrag_status") is True

    # 同一 matcher 还必须覆盖双冒号形式的 Codex MCP 工具名。
    assert _codex匹配器命中(matcher, "mcp__doc_rag::rag_status") is True
    assert _codex匹配器命中(matcher, "mcp__doc_rag::rag_search") is True

    # 双下划线形式用于兼容相邻生态中可能出现的工具命名。
    assert _codex匹配器命中(matcher, "mcp__doc_rag__rag_sync") is True

    # 锚点必须阻止包含 doc_rag 子串但并非 doc_rag 服务的外部工具误触发。
    assert _codex匹配器命中(matcher, "mcp__other__rag_status") is False
    assert _codex匹配器命中(matcher, "x_mcp__doc_rag::rag_status") is False


def test_pre_tool_use_windows包装透传退出码() -> None:
    """PowerShell 必须显式退出子进程状态码，否则 2 会被折叠成 1。"""
    command_windows = _读取PreToolUse处理项()["commandWindows"]

    # Codex 只把精确的 exit 2 识别为 PreToolUse 阻断。
    assert command_windows.rstrip().endswith("; exit $LASTEXITCODE")


def test_tool_guard_允许父会话(monkeypatch: pytest.MonkeyPatch) -> None:
    """父会话的 session_id 与 cwd 成对命中白名单时应放行。"""
    session_id = "parent-session"
    cwd = "C:\\work\\project"
    payload = {
        "tool_name": "mcp__doc_rag::rag_status",
        "session_id": session_id,
        "cwd": cwd,
    }

    # 隔离测试不读取用户机器上的真实白名单文件。
    monkeypatch.setattr(tool_guard, "_读取请求", lambda: payload)
    monkeypatch.setattr(
        tool_guard,
        "_读取允许会话",
        lambda: [(session_id, session_hook._规范路径(cwd))],
    )

    assert tool_guard.main() == 0


@pytest.mark.parametrize(
    ("session_id", "cwd"),
    [
        # 不同 session 即使 cwd 正确，也必须被拒绝。
        ("other-session", "C:\\work\\project"),
        # 同一 session 改到其他 cwd，也必须被拒绝。
        ("parent-session", "C:\\work\\other"),
    ],
)
def test_tool_guard_拒绝非父会话或错误cwd(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_id: str,
    cwd: str,
) -> None:
    """非父会话和错误 cwd 必须返回 exit 2，并输出可审计的拒绝原因。"""
    payload = {
        "tool_name": "mcp__doc_rag::rag_status",
        "session_id": session_id,
        "cwd": cwd,
    }

    # 白名单固定为父会话和父工作区，参数化输入用于覆盖两类越权。
    monkeypatch.setattr(tool_guard, "_读取请求", lambda: payload)
    monkeypatch.setattr(
        tool_guard,
        "_读取允许会话",
        lambda: [
            (
                "parent-session",
                session_hook._规范路径("C:\\work\\project"),
            )
        ],
    )

    assert tool_guard.main() == 2
    # Codex 会把 exit 2 的 stderr 作为拒绝原因反馈给调用方。
    assert "doc_rag 仅允许指定会话调用" in capsys.readouterr().err


def test_tool_guard_不影响非doc_rag工具(monkeypatch: pytest.MonkeyPatch) -> None:
    """matcher 或脚本即使被扩大，也不能误伤普通工具。"""
    monkeypatch.setattr(
        tool_guard,
        "_读取请求",
        lambda: {"tool_name": "apply_patch"},
    )

    # 非 doc_rag 工具应在读取白名单之前直接放行。
    assert tool_guard.main() == 0
