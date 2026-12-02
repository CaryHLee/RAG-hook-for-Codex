[简体中文](使用说明.md) | [English](使用说明_EN.md)

# RAG Hook for Codex

一种把 Vibe Coding 项目的技术文档做成 RAG，让 Codex 每轮 user prompt 后都检索一遍，并通过 Hook 强制注入的方法。

它把项目专属记忆自动送进指定会话，减少 Codex 每次开发、改 bug 时反复用正则表达式和 `read file` 翻查既往设计所浪费的时间，同时避免上下文开销失控。

我称之为 **“最简单的招募产品经理和架构师”智能体开发方案**，尤其适合非顶级 AI 使用（如 ChatGPT sol、DeepSeek-flash）。

## 文档

- [中文使用说明](使用说明.md)
- [English Guide](使用说明_EN.md)
