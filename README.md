[简体中文](使用说明.md) | [English](使用说明_EN.md)

# RAG Hook for Codex

一种把 Vibe Coding 项目的技术文档 做成 RAG，让 Codex 每轮 user prompt 后都检索一遍的方法，使用 Hook 强制注入，想象： Codex 每次开发、改 bug 的时候，用户输入要求改的错误，Codex 都要借助正则表达式和 read file 去翻既往设计（浪费时间还容易找错），本项目采用 RAG 的方式强行对一个 session 注入文档 chunk，使得 AI 获得项目专属记忆，同时占用最小开销，相当于一个产品经理和一个架构师随时盯着 Codex 开发，我称之为“最简单的招募产品经理和架构师”智能体开发方案，尤其适合非顶级 AI 使用（如 ChatGPT sol、DeepSeek-flash）

## 文档

- [中文使用说明](使用说明.md)
- [English Guide](使用说明_EN.md)
