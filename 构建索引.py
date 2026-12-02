"""长期技术文档的增量 SQLite RAG 索引。

作者：Cary
用途：
1. 保存完整 Markdown 原文并解析标题、段落、列表、表格和代码结构块；
2. 在结构边界内生成可追溯检索块；
3. 调用远端 Qwen3-Embedding-8B 生成语义向量；
4. 使用块级 SHA-256 复用未变化的向量；
5. 在 SQLite 中同时维护 FTS5 关键词索引和 float32 语义向量；
6. 查询时执行 FTS5 + 向量余弦召回，并用 RRF 融合排序。

本脚本只访问独立 RAG 索引，不读写业务数据库。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from markdown_it import MarkdownIt
from markdown_it.token import Token


# 工程根由脚本位置反推：<工程>/文档/RAG/构建索引.py -> <工程>。
工程根 = Path(__file__).resolve().parents[2]
# 默认只索引持续维护、当前最完整的 Markdown 技术文档。
默认文档 = 工程根 / "文档" / "技术文档.md"
# SQLite 索引与构建脚本同目录，保持独立于平台业务数据。
默认数据库 = Path(__file__).resolve().parent / "技术文档.sqlite3"
# 交付部署的内网 embedding 服务地址；接收方可直接改本行。
默认嵌入端点 = "http://192.168.100.71:17861"
# 客户端 Token 放在 Codex 用户密钥目录，不进入工程。
默认Token文件 = Path.home() / ".codex" / "secrets" / "embedding_token"
# 索引器规则变化时递增该版本，强制重建文档结构和分块；向量由块哈希独立复用。
索引器版本 = 3
# 数据库结构版本与索引器版本分开记录，便于后续只迁移存储结构。
数据库结构版本 = 3
# Qwen3-Embedding 查询侧使用的任务指令。
默认查询指令 = (
    "Given a technical documentation search query, "
    "retrieve relevant passages that answer the query."
)
# RRF 常数采用常用值，只影响排序平滑度，不限制请求或数据规模。
RRF_K = 60.0
# 使用成熟 Markdown tokenizer，避免手写规则遗漏表格、代码和嵌套结构。
Markdown解析器 = MarkdownIt("commonmark").enable(["table", "strikethrough"])
# 容器 token 会进入结构路径，叶子 token 才生成可检索结构块。
容器打开类型 = {
    "blockquote_open": "引用",
    "bullet_list_open": "无序列表",
    "ordered_list_open": "有序列表",
    "list_item_open": "列表项",
}
容器关闭类型 = {
    "blockquote_close": "引用",
    "bullet_list_close": "无序列表",
    "ordered_list_close": "有序列表",
    "list_item_close": "列表项",
}
叶子块类型 = {
    "heading_open": "标题",
    "paragraph_open": "段落",
    "fence": "围栏代码",
    "code_block": "缩进代码",
    "table_open": "表格",
    "hr": "分隔线",
    "html_block": "HTML块",
}


@dataclass(frozen=True)
class 文档块:
    """Markdown 中一个保留原语法的结构块。"""

    ordinal: int
    block_type: str
    line_start: int
    line_end: int
    structure_path: str
    heading_path: str
    heading_level: int
    title: str
    code_language: str
    source_markdown: str
    attributes_json: str


@dataclass(frozen=True)
class 分块:
    """由完整 Markdown 结构块组合而成的检索片段。"""

    ordinal: int
    heading: str
    heading_path: str
    line_start: int
    line_end: int
    content: str
    block_types: tuple[str, ...]
    code_languages: tuple[str, ...]
    structure_paths: tuple[str, ...]


@dataclass(frozen=True)
class 文档分块:
    """保存数据库 chunk_id、结构元数据、正文和向量缓存哈希。"""

    chunk_id: int
    heading_path: str
    content: str
    content_sha256: str
    block_types: tuple[str, ...]
    code_languages: tuple[str, ...]
    structure_paths: tuple[str, ...]


@dataclass(frozen=True)
class 向量缓存:
    """描述 embedding_cache 中的一条归一化 float32 向量。"""

    text_sha256: str
    dimension: int
    vector: np.ndarray


@dataclass(frozen=True)
class 嵌入模型信息:
    """由远端 /info 返回的模型身份，参与向量缓存键。"""

    model_id: str
    model_fingerprint: str
    dimension: int


class EmbeddingClient:
    """调用远端 embedding 服务的最小 HTTP 客户端。"""

    def __init__(self, base_url: str, token_file: Path) -> None:
        """读取 Bearer Token 并保存服务地址。"""
        self.base_url = base_url.rstrip("/")
        self.token = token_file.read_text(encoding="utf-8").strip()
        if len(self.token) < 32:
            raise RuntimeError(f"embedding Token 文件内容过短：{token_file}")

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        """发送 JSON 请求；HTTP 错误体原样用于诊断，但不输出 Token。"""
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"embedding 服务返回 HTTP {error.code}：{detail[:1000]}"
            ) from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"无法连接 embedding 服务 {self.base_url}：{error.reason}") from error

    def info(self) -> 嵌入模型信息:
        """读取模型 ID、模型指纹和向量维度。"""
        data = self._request("GET", "/info")
        return 嵌入模型信息(
            model_id=str(data["model_id"]),
            model_fingerprint=str(data["model_fingerprint"]),
            dimension=int(data["dimension"]),
        )

    def embed(
        self,
        texts: list[str],
        input_type: str,
        batch_size: int = 64,
    ) -> list[np.ndarray]:
        """调用 /embed，并将返回向量转换为 float32 数组。"""
        if not texts:
            return []
        payload: dict[str, object] = {
            "texts": texts,
            "input_type": input_type,
            "normalize_embeddings": True,
            "batch_size": batch_size,
            "response_format": "float32_base64",
        }
        if input_type == "query":
            payload["instruction"] = 默认查询指令
        data = self._request("POST", "/embed", payload)
        count = int(data.get("count", 0))
        dimension = int(data.get("dimension", 0))
        raw = base64.b64decode(data.get("vector_data", ""))
        matrix = np.frombuffer(raw, dtype="<f4")
        if matrix.size != count * dimension:
            raise RuntimeError(
                f"embedding 二进制长度不匹配：count={count}, dimension={dimension}, "
                f"float_count={matrix.size}"
            )
        vectors = [
            matrix[index * dimension : (index + 1) * dimension].astype(np.float32)
            for index in range(count)
        ]
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"embedding 数量不匹配：请求 {len(texts)}，返回 {len(vectors)}"
            )
        return vectors

def utc_now() -> str:
    """返回稳定的 UTC ISO 时间，供增量状态审计。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    """计算 UTF-8 文本 SHA-256。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_of_file(path: Path) -> str:
    """流式计算文件 SHA-256，避免一次把大文档全部读入内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def relative_source(path: Path) -> str:
    """将源文件记录为工程相对路径，便于跨机器定位。"""
    resolved = path.resolve()
    try:
        return resolved.relative_to(工程根).as_posix()
    except ValueError:
        return resolved.as_posix()


def _唯一有序(values: Iterable[str]) -> tuple[str, ...]:
    """保持首次出现顺序并去重。"""
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return tuple(result)


def _原始切片(lines: list[str], line_start: int, line_end: int) -> str:
    """按一基闭区间截取原文，不修改空白、缩进或换行。"""
    return "".join(lines[line_start - 1 : line_end])


def _标题内联文本(tokens: list[Token], token_index: int) -> str:
    """读取标题 open token 后面的 inline 文本。"""
    for token in tokens[token_index + 1 : token_index + 4]:
        if token.type == "inline":
            return token.content.strip()
        if token.type == "heading_close":
            break
    return ""


def build_document_blocks(text: str) -> list[文档块]:
    """把完整 Markdown 解析为保留原文和层级的结构块。"""
    lines = text.splitlines(keepends=True)
    tokens = Markdown解析器.parse(text)
    blocks: list[文档块] = []
    container_stack: list[str] = []
    heading_stack: list[tuple[int, str]] = []
    skip_table_level: int | None = None

    for token_index, token in enumerate(tokens):
        if skip_table_level is not None:
            if token.type == "table_close" and token.level == skip_table_level:
                skip_table_level = None
            continue

        if token.type in 容器打开类型:
            container_stack.append(容器打开类型[token.type])
            continue
        if token.type in 容器关闭类型:
            expected = 容器关闭类型[token.type]
            if container_stack and container_stack[-1] == expected:
                container_stack.pop()
            elif expected in container_stack:
                reverse_index = container_stack[::-1].index(expected)
                del container_stack[len(container_stack) - reverse_index - 1 :]
            continue

        block_type = 叶子块类型.get(token.type)
        if block_type is None or token.map is None:
            continue
        line_start = int(token.map[0]) + 1
        line_end = int(token.map[1])
        source_markdown = _原始切片(lines, line_start, line_end)
        if not source_markdown:
            continue

        heading_level = 0
        title = ""
        if token.type == "heading_open":
            heading_level = int(token.tag[1:])
            title = _标题内联文本(tokens, token_index)
            while heading_stack and heading_stack[-1][0] >= heading_level:
                heading_stack.pop()
            heading_stack.append((heading_level, title))

        heading_path = " / ".join(item[1] for item in heading_stack) or "文档前言"
        code_language = ""
        if token.type == "fence":
            code_language = token.info.strip().split(maxsplit=1)[0] if token.info.strip() else ""

        structure_path = " / ".join([*container_stack, block_type])
        attributes = {
            "tag": token.tag,
            "markup": token.markup,
            "info": token.info.strip(),
            "nesting": token.nesting,
        }
        blocks.append(
            文档块(
                ordinal=len(blocks),
                block_type=block_type,
                line_start=line_start,
                line_end=line_end,
                structure_path=structure_path,
                heading_path=heading_path,
                heading_level=heading_level,
                title=title,
                code_language=code_language,
                source_markdown=source_markdown,
                attributes_json=json.dumps(
                    attributes,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        )
        if token.type == "table_open":
            skip_table_level = token.level
    return blocks


def _章节结构(blocks: list[文档块], line_count: int) -> list[dict[str, object]]:
    """按标题块划分完整章节，同时保留标题行和正文块。"""
    sections: list[dict[str, object]] = []
    current: dict[str, object] | None = None

    def close_section(end_line: int) -> None:
        """写入当前章节的结束行。"""
        nonlocal current
        if current is not None and current["blocks"]:
            current["line_end"] = max(int(current["line_start"]), end_line)
            sections.append(current)
            current = None

    for block in blocks:
        if block.block_type == "标题":
            close_section(block.line_start - 1)
            current = {
                "heading": block.title,
                "heading_path": block.heading_path,
                "line_start": block.line_start,
                "blocks": [block],
            }
            continue
        if current is None:
            current = {
                "heading": "文档前言",
                "heading_path": "文档前言",
                "line_start": block.line_start,
                "blocks": [],
            }
        current["blocks"].append(block)
    close_section(line_count)
    return sections


def _重叠尾部(blocks: list[文档块], overlap_chars: int) -> list[文档块]:
    """选取不拆分结构块的尾部重叠。"""
    if overlap_chars <= 0:
        return []
    selected: list[文档块] = []
    total = 0
    for block in reversed(blocks):
        cost = len(block.source_markdown)
        if selected and total + cost > overlap_chars:
            break
        selected.append(block)
        total += cost
    return list(reversed(selected))


def build_chunks_from_blocks(
    text: str,
    blocks: list[文档块],
    max_chars: int,
    overlap_chars: int,
) -> list[分块]:
    """复用已解析结构块，在 Markdown 边界组合检索块。"""
    lines = text.splitlines(keepends=True)
    chunks: list[分块] = []
    for section in _章节结构(blocks, len(lines)):
        section_blocks = list(section["blocks"])
        section_content = _原始切片(
            lines,
            int(section["line_start"]),
            int(section["line_end"]),
        )

        windows: list[list[文档块]] = []
        if len(section_content) <= max_chars:
            windows.append(section_blocks)
        else:
            current: list[文档块] = []
            for block in section_blocks:
                candidate_start = current[0].line_start if current else block.line_start
                candidate_end = block.line_end
                candidate = _原始切片(lines, candidate_start, candidate_end)
                if current and len(candidate) > max_chars:
                    windows.append(current)
                    current = _重叠尾部(current, overlap_chars)
                    while current and len(_原始切片(lines, current[0].line_start, block.line_end)) > max_chars:
                        current = current[1:]
                current.append(block)
            if current:
                windows.append(current)

        for window in windows:
            if not window:
                continue
            line_start = window[0].line_start
            line_end = window[-1].line_end
            content = _原始切片(lines, line_start, line_end)
            chunks.append(
                分块(
                    ordinal=len(chunks),
                    heading=str(section["heading"]),
                    heading_path=str(section["heading_path"]),
                    line_start=line_start,
                    line_end=line_end,
                    content=content,
                    block_types=_唯一有序(block.block_type for block in window),
                    code_languages=_唯一有序(block.code_language for block in window),
                    structure_paths=_唯一有序(block.structure_path for block in window),
                )
            )
    return chunks


def build_chunks(text: str, max_chars: int, overlap_chars: int) -> list[分块]:
    """解析完整 Markdown 后生成结构安全检索块。"""
    return build_chunks_from_blocks(
        text,
        build_document_blocks(text),
        max_chars,
        overlap_chars,
    )


def embedding_text(chunk: 分块 | 文档分块) -> str:
    """向量文本包含标题、结构路径、代码语言和完整 Markdown 原文。"""
    parts = [
        f"标题路径：{chunk.heading_path}",
        f"结构：{' / '.join(chunk.block_types) or '正文'}",
    ]
    if chunk.code_languages:
        parts.append(f"代码语言：{', '.join(chunk.code_languages)}")
    parts.extend(["", chunk.content])
    return "\n".join(parts)


def connect_database(path: Path) -> sqlite3.Connection:
    """创建或迁移 SQLite RAG 库，并验证 FTS5 可用。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = DELETE")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            content_markdown TEXT NOT NULL,
            indexed_at TEXT NOT NULL,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            block_count INTEGER NOT NULL DEFAULT 0,
            indexer_version INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS document_blocks (
            id INTEGER PRIMARY KEY,
            document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            block_type TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            structure_path TEXT NOT NULL,
            heading_path TEXT NOT NULL,
            heading_level INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL DEFAULT '',
            code_language TEXT NOT NULL DEFAULT '',
            source_markdown TEXT NOT NULL,
            attributes_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(document_id, ordinal)
        );

        CREATE INDEX IF NOT EXISTS idx_document_blocks_document
            ON document_blocks(document_id, ordinal);

        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY,
            document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            heading TEXT NOT NULL,
            heading_path TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            content TEXT NOT NULL,
            content_sha256 TEXT NOT NULL DEFAULT '',
            block_types TEXT NOT NULL DEFAULT '[]',
            code_languages TEXT NOT NULL DEFAULT '[]',
            structure_paths TEXT NOT NULL DEFAULT '[]',
            UNIQUE(document_id, ordinal)
        );

        CREATE INDEX IF NOT EXISTS idx_chunks_document
            ON chunks(document_id, ordinal);

        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            content,
            heading,
            heading_path,
            tokenize='trigram',
            content='chunks',
            content_rowid='id'
        );

        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, content, heading, heading_path)
            VALUES (new.id, new.content, new.heading, new.heading_path);
        END;

        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, heading_path)
            VALUES ('delete', old.id, old.content, old.heading, old.heading_path);
        END;

        CREATE TABLE IF NOT EXISTS embedding_cache (
            model_id TEXT NOT NULL,
            model_fingerprint TEXT NOT NULL,
            input_type TEXT NOT NULL,
            text_sha256 TEXT NOT NULL,
            dimension INTEGER NOT NULL,
            vector BLOB NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (model_id, model_fingerprint, input_type, text_sha256)
        );

        CREATE TABLE IF NOT EXISTS chunk_vectors (
            chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
            model_id TEXT NOT NULL,
            model_fingerprint TEXT NOT NULL,
            input_type TEXT NOT NULL,
            text_sha256 TEXT NOT NULL,
            FOREIGN KEY (model_id, model_fingerprint, input_type, text_sha256)
                REFERENCES embedding_cache(model_id, model_fingerprint, input_type, text_sha256)
        );

        CREATE INDEX IF NOT EXISTS idx_chunk_vectors_model
            ON chunk_vectors(model_id, model_fingerprint);

        CREATE TABLE IF NOT EXISTS index_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    document_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(documents)")
    }
    if "content_markdown" not in document_columns:
        connection.execute(
            "ALTER TABLE documents ADD COLUMN content_markdown TEXT NOT NULL DEFAULT ''"
        )
    if "block_count" not in document_columns:
        connection.execute(
            "ALTER TABLE documents ADD COLUMN block_count INTEGER NOT NULL DEFAULT 0"
        )

    chunk_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(chunks)")
    }
    if "content_sha256" not in chunk_columns:
        connection.execute(
            "ALTER TABLE chunks ADD COLUMN content_sha256 TEXT NOT NULL DEFAULT ''"
        )
    if "block_types" not in chunk_columns:
        connection.execute(
            "ALTER TABLE chunks ADD COLUMN block_types TEXT NOT NULL DEFAULT '[]'"
        )
    if "code_languages" not in chunk_columns:
        connection.execute(
            "ALTER TABLE chunks ADD COLUMN code_languages TEXT NOT NULL DEFAULT '[]'"
        )
    if "structure_paths" not in chunk_columns:
        connection.execute(
            "ALTER TABLE chunks ADD COLUMN structure_paths TEXT NOT NULL DEFAULT '[]'"
        )
    connection.execute(
        "INSERT INTO index_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(数据库结构版本),),
    )
    connection.execute(
        "INSERT INTO index_meta(key, value) VALUES('markdown_parser', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("markdown-it-py 4.3.0",),
    )
    return connection


def source_title(blocks: list[文档块], fallback: str) -> str:
    """优先使用 Markdown 结构中的首个标题作为展示标题。"""
    for block in blocks:
        if block.block_type == "标题" and block.title:
            return block.title
    return fallback


def sync_source(
    connection: sqlite3.Connection,
    source: Path,
    max_chars: int,
    overlap_chars: int,
) -> dict[str, object]:
    """同步单文件；未变化直接跳过，变化则替换该文档的全部分块。"""
    if not source.is_file():
        raise FileNotFoundError(f"索引源不存在：{source}")

    stat = source.stat()
    source_key = relative_source(source)
    existing = connection.execute(
        "SELECT * FROM documents WHERE source_path = ?",
        (source_key,),
    ).fetchone()
    content_hash = sha256_of_file(source)

    if (
        existing is not None
        and int(existing["file_size"]) == stat.st_size
        and int(existing["mtime_ns"]) == stat.st_mtime_ns
        and existing["sha256"] == content_hash
        and int(existing["indexer_version"]) == 索引器版本
        and bool(existing["content_markdown"])
        and int(existing["block_count"]) > 0
    ):
        return {
            "source": source_key,
            "action": "unchanged",
            "chunks": int(existing["chunk_count"]),
            "blocks": int(existing["block_count"]),
            "sha256": existing["sha256"],
        }

    if (
        existing is not None
        and existing["sha256"] == content_hash
        and int(existing["indexer_version"]) == 索引器版本
        and bool(existing["content_markdown"])
        and int(existing["block_count"]) > 0
    ):
        connection.execute(
            "UPDATE documents SET file_size = ?, mtime_ns = ?, indexed_at = ? WHERE id = ?",
            (stat.st_size, stat.st_mtime_ns, utc_now(), existing["id"]),
        )
        connection.commit()
        return {
            "source": source_key,
            "action": "metadata_only",
            "chunks": int(existing["chunk_count"]),
            "blocks": int(existing["block_count"]),
            "sha256": content_hash,
        }

    raw_bytes = source.read_bytes()
    text = raw_bytes.decode("utf-8")
    blocks = build_document_blocks(text)
    chunks = build_chunks_from_blocks(
        text,
        blocks,
        max_chars=max_chars,
        overlap_chars=overlap_chars,
    )
    title = source_title(blocks, source.stem)
    indexed_at = utc_now()

    with connection:
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO documents
                    (source_path, title, file_size, mtime_ns, sha256, content_markdown,
                     indexed_at, chunk_count, block_count, indexer_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    title,
                    stat.st_size,
                    stat.st_mtime_ns,
                    content_hash,
                    text,
                    indexed_at,
                    len(chunks),
                    len(blocks),
                    索引器版本,
                ),
            )
            document_id = int(cursor.lastrowid)
        else:
            document_id = int(existing["id"])
            connection.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
            connection.execute(
                "DELETE FROM document_blocks WHERE document_id = ?",
                (document_id,),
            )
            connection.execute(
                """
                UPDATE documents
                   SET title = ?, file_size = ?, mtime_ns = ?, sha256 = ?,
                       content_markdown = ?, indexed_at = ?, chunk_count = ?,
                       block_count = ?, indexer_version = ?
                 WHERE id = ?
                """,
                (
                    title,
                    stat.st_size,
                    stat.st_mtime_ns,
                    content_hash,
                    text,
                    indexed_at,
                    len(chunks),
                    len(blocks),
                    索引器版本,
                    document_id,
                ),
            )

        connection.executemany(
            """
            INSERT INTO document_blocks
                (document_id, ordinal, block_type, line_start, line_end,
                 structure_path, heading_path, heading_level, title,
                 code_language, source_markdown, attributes_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    document_id,
                    block.ordinal,
                    block.block_type,
                    block.line_start,
                    block.line_end,
                    block.structure_path,
                    block.heading_path,
                    block.heading_level,
                    block.title,
                    block.code_language,
                    block.source_markdown,
                    block.attributes_json,
                )
                for block in blocks
            ],
        )
        connection.executemany(
            """
            INSERT INTO chunks
                (document_id, ordinal, heading, heading_path, line_start, line_end,
                 content, content_sha256, block_types, code_languages, structure_paths)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    document_id,
                    chunk.ordinal,
                    chunk.heading,
                    chunk.heading_path,
                    chunk.line_start,
                    chunk.line_end,
                    chunk.content,
                    sha256_text(embedding_text(chunk)),
                    json.dumps(chunk.block_types, ensure_ascii=False),
                    json.dumps(chunk.code_languages, ensure_ascii=False),
                    json.dumps(chunk.structure_paths, ensure_ascii=False),
                )
                for chunk in chunks
            ],
        )

    return {
        "source": source_key,
        "action": "created" if existing is None else "reindexed",
        "chunks": len(chunks),
        "blocks": len(blocks),
        "sha256": content_hash,
    }


def all_chunks(connection: sqlite3.Connection) -> list[文档分块]:
    """读取全部块及其内容哈希，用于向量缓存补齐。"""
    return [
        文档分块(
            chunk_id=int(row["id"]),
            heading_path=row["heading_path"],
            content=row["content"],
            content_sha256=row["content_sha256"],
            block_types=tuple(json.loads(row["block_types"])),
            code_languages=tuple(json.loads(row["code_languages"])),
            structure_paths=tuple(json.loads(row["structure_paths"])),
        )
        for row in connection.execute(
            """
            SELECT
                id,
                heading_path,
                content,
                content_sha256,
                block_types,
                code_languages,
                structure_paths
            FROM chunks
            ORDER BY document_id, ordinal
            """
        )
    ]


def load_cached_vectors(
    connection: sqlite3.Connection,
    model: 嵌入模型信息,
) -> dict[str, 向量缓存]:
    """读取当前模型全部文档向量缓存，以块哈希为键。"""
    cached: dict[str, 向量缓存] = {}
    for row in connection.execute(
        """
        SELECT text_sha256, dimension, vector
        FROM embedding_cache
        WHERE model_id = ? AND model_fingerprint = ? AND input_type = 'document'
        """,
        (model.model_id, model.model_fingerprint),
    ):
        vector = np.frombuffer(row["vector"], dtype="<f4").astype(np.float32)
        cached[row["text_sha256"]] = 向量缓存(
            text_sha256=row["text_sha256"],
            dimension=int(row["dimension"]),
            vector=vector,
        )
    return cached


def normalize_vector(vector: np.ndarray) -> np.ndarray:
    """确保缓存向量为 float32 单位向量；零向量直接拒绝。"""
    vector = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    if norm <= 0:
        raise RuntimeError("embedding 服务返回零向量")
    return vector / norm


def sync_embeddings(
    connection: sqlite3.Connection,
    client: EmbeddingClient,
) -> dict[str, object]:
    """只编码尚未缓存的块，并把块与向量关系写回 SQLite。"""
    model = client.info()
    chunks = all_chunks(connection)
    cached = load_cached_vectors(connection, model)
    missing_hashes: list[str] = []
    hash_to_text: dict[str, str] = {}
    for chunk in chunks:
        if not chunk.content_sha256:
            raise RuntimeError(f"chunk {chunk.chunk_id} 缺少 content_sha256，请重新 sync")
        if chunk.content_sha256 in cached:
            continue
        if chunk.content_sha256 not in hash_to_text:
            hash_to_text[chunk.content_sha256] = embedding_text(chunk)
            missing_hashes.append(chunk.content_sha256)

    embedded = 0
    if missing_hashes:
        vectors = client.embed(
            [hash_to_text[text_hash] for text_hash in missing_hashes],
            input_type="document",
        )
        if len(vectors) != len(missing_hashes):
            raise RuntimeError("embedding 返回数量与缺失块数量不一致")
        created_at = utc_now()
        with connection:
            for text_hash, vector in zip(missing_hashes, vectors):
                normalized = normalize_vector(vector)
                if normalized.size != model.dimension:
                    raise RuntimeError(
                        f"向量维度不匹配：期望 {model.dimension}，实际 {normalized.size}"
                    )
                connection.execute(
                    """
                    INSERT OR REPLACE INTO embedding_cache
                        (model_id, model_fingerprint, input_type, text_sha256,
                         dimension, vector, created_at)
                    VALUES (?, ?, 'document', ?, ?, ?, ?)
                    """,
                    (
                        model.model_id,
                        model.model_fingerprint,
                        text_hash,
                        int(normalized.size),
                        normalized.astype("<f4").tobytes(),
                        created_at,
                    ),
                )
                cached[text_hash] = 向量缓存(
                    text_sha256=text_hash,
                    dimension=int(normalized.size),
                    vector=normalized,
                )
                embedded += 1

    with connection:
        connection.executemany(
            """
            INSERT INTO chunk_vectors
                (chunk_id, model_id, model_fingerprint, input_type, text_sha256)
            VALUES (?, ?, ?, 'document', ?)
            ON CONFLICT(chunk_id) DO UPDATE SET
                model_id = excluded.model_id,
                model_fingerprint = excluded.model_fingerprint,
                input_type = excluded.input_type,
                text_sha256 = excluded.text_sha256
            """,
            [
                (
                    chunk.chunk_id,
                    model.model_id,
                    model.model_fingerprint,
                    chunk.content_sha256,
                )
                for chunk in chunks
            ],
        )
        connection.execute(
            """
            DELETE FROM embedding_cache
            WHERE NOT EXISTS (
                SELECT 1
                FROM chunk_vectors cv
                WHERE cv.model_id = embedding_cache.model_id
                  AND cv.model_fingerprint = embedding_cache.model_fingerprint
                  AND cv.input_type = embedding_cache.input_type
                  AND cv.text_sha256 = embedding_cache.text_sha256
            )
            """
        )
        connection.execute(
            "INSERT INTO index_meta(key, value) VALUES('embedding_model', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (model.model_id,),
        )
        connection.execute(
            "INSERT INTO index_meta(key, value) VALUES('embedding_fingerprint', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (model.model_fingerprint,),
        )

    return {
        "model_id": model.model_id,
        "model_fingerprint": model.model_fingerprint,
        "dimension": model.dimension,
        "chunks": len(chunks),
        "cache_hits": len(chunks) - embedded,
        "embedded": embedded,
    }


def chinese_ngrams(run: str, size: int = 3) -> list[str]:
    """把连续中文切成三元片段，供 trigram FTS 对自然语言问题做 OR 检索。"""
    if len(run) < size:
        return []
    return [run[index : index + size] for index in range(len(run) - size + 1)]


def fts_terms(query: str) -> list[str]:
    """提取中文三元片段和英文/路径词，并去重。"""
    terms: list[str] = []
    for run in re.findall(r"[\u3400-\u9fff]+|[A-Za-z0-9_][A-Za-z0-9_./:#-]*", query):
        if re.fullmatch(r"[\u3400-\u9fff]+", run):
            terms.extend(chinese_ngrams(run))
        elif len(run) >= 2:
            terms.append(run.lower())
    unique: list[str] = []
    seen: set[str] = set()
    for term in terms:
        if term not in seen:
            unique.append(term)
            seen.add(term)
    return unique[:96]


def quote_fts_term(term: str) -> str:
    """FTS5 字符串必须用双引号包裹，内部双引号翻倍。"""
    return '"' + term.replace('"', '""') + '"'


def fts_expression(query: str) -> str:
    """把检索词连成 OR 表达式，让任一侧证据都参与 BM25 排序。"""
    return " OR ".join(quote_fts_term(term) for term in fts_terms(query))


def search_fts(connection: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """执行全量 FTS5/BM25 检索，不使用候选数量上限。"""
    expression = fts_expression(query)
    if not expression:
        return []
    return list(
        connection.execute(
            """
            SELECT
                c.id AS chunk_id,
                bm25(chunks_fts, 1.0, 2.0, 1.5) AS rank,
                snippet(chunks_fts, 0, '【', '】', '…', 28) AS snippet
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY rank ASC
            """,
            (expression,),
        )
    )


def search_like(connection: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """短词或 FTS 无命中时使用 LIKE 兜底，并按命中密度排序。"""
    compact = query.strip()
    if not compact:
        return []
    pattern = f"%{compact}%"
    return list(
        connection.execute(
            """
            SELECT
                c.id AS chunk_id,
                -1.0 AS rank,
                substr(c.content, 1, 420) AS snippet
            FROM chunks c
            WHERE c.content LIKE ? OR c.heading LIKE ? OR c.heading_path LIKE ?
            ORDER BY
                CASE
                    WHEN c.heading = ? THEN 0
                    WHEN c.heading LIKE ? THEN 1
                    ELSE 2
                END ASC,
                (
                    (length(c.content) - length(replace(c.content, ?, '')))
                    / length(?)
                ) DESC,
                length(c.content) ASC
            """,
            (pattern, pattern, pattern, compact, pattern, compact, compact),
        )
    )


def semantic_scores(
    connection: sqlite3.Connection,
    client: EmbeddingClient,
    query: str,
) -> tuple[list[tuple[int, float]], np.ndarray]:
    """计算块级语义召回，并同时返回查询向量供二阶段 section 重排。"""
    model = client.info()
    query_vector = client.embed([query], input_type="query")[0]
    query_vector = normalize_vector(query_vector)
    rows = list(
        connection.execute(
            """
            SELECT cv.chunk_id, ec.dimension, ec.vector
            FROM chunk_vectors cv
            JOIN embedding_cache ec
              ON ec.model_id = cv.model_id
             AND ec.model_fingerprint = cv.model_fingerprint
             AND ec.input_type = cv.input_type
             AND ec.text_sha256 = cv.text_sha256
            WHERE cv.model_id = ? AND cv.model_fingerprint = ?
            ORDER BY cv.chunk_id
            """,
            (model.model_id, model.model_fingerprint),
        )
    )
    if not rows:
        raise RuntimeError("SQLite 中没有当前模型的块向量，请先执行 sync")

    matrix = np.vstack(
        [
            np.frombuffer(row["vector"], dtype="<f4").astype(np.float32)
            for row in rows
        ]
    )
    if matrix.shape[1] != query_vector.size:
        raise RuntimeError(
            f"查询维度 {query_vector.size} 与块维度 {matrix.shape[1]} 不一致"
        )
    scores = matrix @ query_vector
    order = np.argsort(-scores)
    return (
        [
            (int(rows[index]["chunk_id"]), float(scores[index]))
            for index in order
        ],
        query_vector,
    )


def chunk_details(connection: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    """一次读取全部块详情，避免按排名逐条查询数据库。"""
    return {
        int(row["id"]): row
        for row in connection.execute(
            """
            SELECT
                c.id,
                c.document_id,
                d.source_path,
                c.heading,
                c.heading_path,
                c.line_start,
                c.line_end,
                c.content,
                c.block_types,
                c.code_languages,
                c.structure_paths
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            """
        )
    }


def rank_fts(connection: sqlite3.Connection, query: str) -> tuple[list[int], dict[int, str]]:
    """返回 FTS 排名和命中摘要。"""
    rows = search_fts(connection, query)
    if not rows:
        rows = search_like(connection, query)
    rankings = [int(row["chunk_id"]) for row in rows]
    snippets = {
        int(row["chunk_id"]): str(row["snippet"])
        for row in rows
    }
    return rankings, snippets


def rerank_section_blocks(
    client: EmbeddingClient,
    query_vector: np.ndarray,
    blocks: list[dict[str, object]],
    top_n: int,
) -> tuple[list[dict[str, object]], dict[str, float]]:
    """用同一个 Embedding-8B 对完整章节做第二阶段向量精排。"""
    if not blocks:
        return [], {}
    texts = [
        "\n".join(
            [
                f"标题路径：{block['heading_path']}",
                f"结构：{' / '.join(block['block_types']) or '正文'}",
                (
                    f"代码语言：{', '.join(block['code_languages'])}"
                    if block["code_languages"]
                    else "代码语言：无"
                ),
                "",
                str(block["content"]),
            ]
        )
        for block in blocks
    ]
    vectors = client.embed(texts, input_type="document", batch_size=2)
    scored: list[tuple[dict[str, object], float]] = []
    for block, vector in zip(blocks, vectors):
        normalized = normalize_vector(vector)
        score = float(normalized @ query_vector)
        scored.append((block, score))
    scored.sort(key=lambda item: item[1], reverse=True)
    scores = {
        f"{block['source']}::{block['heading_path']}": score
        for block, score in scored
    }
    return [block for block, _ in scored[: max(1, top_n)]], scores


def expanded_context_blocks(
    connection: sqlite3.Connection,
    selected_ids: list[int],
    details: dict[int, sqlite3.Row],
) -> list[dict[str, object]]:
    """把命中块扩展为同一标题下的完整章节，返回可直接使用的证据包。"""
    blocks: list[dict[str, object]] = []
    seen_sections: set[tuple[int, str]] = set()
    for selected_id in selected_ids:
        selected = details.get(selected_id)
        if selected is None:
            continue
        section_key = (int(selected["document_id"]), str(selected["heading_path"]))
        if section_key in seen_sections:
            continue
        seen_sections.add(section_key)
        section_rows = list(
            connection.execute(
                """
                SELECT
                    id,
                    line_start,
                    line_end,
                    block_types,
                    code_languages,
                    structure_paths
                FROM chunks
                WHERE document_id = ? AND heading_path = ?
                ORDER BY ordinal
                """,
                section_key,
            )
        )
        if not section_rows:
            continue
        line_start = min(int(row["line_start"]) for row in section_rows)
        line_end = max(int(row["line_end"]) for row in section_rows)
        document_row = connection.execute(
            """
            SELECT source_path, sha256, content_markdown
            FROM documents
            WHERE id = ?
            """,
            (int(selected["document_id"]),),
        ).fetchone()
        if document_row is None or not document_row["content_markdown"]:
            raise RuntimeError(f"文档 {selected['source_path']} 缺少完整 Markdown 原文")
        lines = str(document_row["content_markdown"]).splitlines(keepends=True)
        content = _原始切片(lines, line_start, line_end)
        section_blocks = list(
            connection.execute(
                """
                SELECT block_type, code_language, structure_path
                FROM document_blocks
                WHERE document_id = ?
                  AND line_end >= ?
                  AND line_start <= ?
                ORDER BY ordinal
                """,
                (int(selected["document_id"]), line_start, line_end),
            )
        )
        blocks.append(
            {
                "source": document_row["source_path"],
                "source_sha256": document_row["sha256"],
                "heading_path": selected["heading_path"],
                "line_start": line_start,
                "line_end": line_end,
                "selected_chunk_ids": [int(row["id"]) for row in section_rows],
                "block_types": list(
                    _唯一有序(str(row["block_type"]) for row in section_blocks)
                ),
                "code_languages": list(
                    _唯一有序(str(row["code_language"]) for row in section_blocks)
                ),
                "structure_paths": list(
                    _唯一有序(str(row["structure_path"]) for row in section_blocks)
                ),
                "content": content,
            }
        )
    return blocks


def compile_context(blocks: list[dict[str, object]]) -> str:
    """只拼接精排后的原始 Markdown 正文，不注入索引元数据。"""
    return "\n".join(str(block["content"]) for block in blocks)


def search_rag(
    connection: sqlite3.Connection,
    query: str,
    limit: int,
    mode: str,
    client: EmbeddingClient | None,
    candidate_k: int = 50,
    use_reranker: bool = True,
    expand_sections: bool = True,
) -> dict[str, object]:
    """执行混合召回、RRF、同模型 section 精排和完整章节上下文组装。"""
    text_rank, snippets = rank_fts(connection, query)
    semantic_rank: list[int] = []
    semantic_map: dict[int, float] = {}
    query_vector: np.ndarray | None = None
    if mode in {"semantic", "hybrid"}:
        if client is None:
            raise RuntimeError(f"{mode} 检索需要 embedding 客户端")
        semantic, query_vector = semantic_scores(connection, client, query)
        semantic_rank = [chunk_id for chunk_id, _ in semantic]
        semantic_map = dict(semantic)

    rrf: dict[int, float] = {}
    if mode in {"fts", "hybrid"}:
        for rank, chunk_id in enumerate(text_rank, start=1):
            rrf[chunk_id] = rrf.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    if mode in {"semantic", "hybrid"}:
        for rank, chunk_id in enumerate(semantic_rank, start=1):
            rrf[chunk_id] = rrf.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)

    if mode == "fts":
        ordered = text_rank
    elif mode == "semantic":
        ordered = semantic_rank
    else:
        ordered = sorted(rrf, key=lambda chunk_id: rrf[chunk_id], reverse=True)

    text_position = {chunk_id: rank for rank, chunk_id in enumerate(text_rank, start=1)}
    semantic_position = {
        chunk_id: rank for rank, chunk_id in enumerate(semantic_rank, start=1)
    }
    details = chunk_details(connection)
    candidate_ids = ordered[: max(1, candidate_k)]
    use_rerank = bool(use_reranker and mode == "hybrid" and expand_sections)
    selected_ids: list[int] = []
    selected_blocks: list[dict[str, object]] = []
    rerank_scores: dict[int, float] = {}
    if use_rerank:
        if client is None or query_vector is None:
            raise RuntimeError("hybrid section 精排需要 embedding 客户端")
        candidate_blocks = expanded_context_blocks(connection, candidate_ids, details)
        selected_blocks, block_scores = rerank_section_blocks(
            client,
            query_vector,
            candidate_blocks,
            top_n=max(1, limit),
        )
        candidate_rank = {
            chunk_id: rank for rank, chunk_id in enumerate(candidate_ids)
        }
        for block in selected_blocks:
            member_ids = [
                int(chunk_id)
                for chunk_id in block["selected_chunk_ids"]
                if int(chunk_id) in candidate_rank
            ]
            representative = min(member_ids, key=lambda chunk_id: candidate_rank[chunk_id])
            section_key = f"{block['source']}::{block['heading_path']}"
            selected_ids.append(representative)
            rerank_scores[representative] = block_scores[section_key]
    else:
        selected_ids = candidate_ids[: max(1, limit)]
        selected_blocks = (
            expanded_context_blocks(connection, selected_ids, details)
            if expand_sections
            else []
        )

    results: list[dict[str, object]] = []
    for chunk_id in selected_ids:
        row = details.get(chunk_id)
        if row is None:
            continue
        snippet = snippets.get(chunk_id)
        if not snippet:
            snippet = f"{row['content'][:420]}"
        results.append(
            {
                "chunk_id": chunk_id,
                "source": row["source_path"],
                "heading": row["heading"],
                "heading_path": row["heading_path"],
                "line_start": int(row["line_start"]),
                "line_end": int(row["line_end"]),
                "fts_rank": text_position.get(chunk_id),
                "semantic_rank": semantic_position.get(chunk_id),
                "semantic_score": semantic_map.get(chunk_id),
                "rrf_score": rrf.get(chunk_id),
                "section_rerank_score": rerank_scores.get(chunk_id),
                "snippet": snippet,
                "content": row["content"],
                "block_types": list(json.loads(row["block_types"])),
                "code_languages": list(json.loads(row["code_languages"])),
                "structure_paths": list(json.loads(row["structure_paths"])),
            }
        )
    return {
        "results": results,
        "context_blocks": selected_blocks,
        "compiled_context": compile_context(selected_blocks),
        "rerank_applied": use_rerank,
        "candidate_count": len(candidate_ids),
    }


def index_stats(connection: sqlite3.Connection) -> dict[str, object]:
    """输出文档、分块、向量缓存和模型状态。"""
    documents = [
        {
            "source": row["source_path"],
            "title": row["title"],
            "bytes": int(row["file_size"]),
            "sha256": row["sha256"],
            "indexed_at": row["indexed_at"],
            "markdown_chars": len(row["content_markdown"]),
            "chunks": int(row["chunk_count"]),
            "blocks": int(row["block_count"]),
            "indexer_version": int(row["indexer_version"]),
        }
        for row in connection.execute("SELECT * FROM documents ORDER BY source_path")
    ]
    vector_models = [
        {
            "model_id": row["model_id"],
            "model_fingerprint": row["model_fingerprint"],
            "dimension": int(row["dimension"]),
            "vectors": int(row["vectors"]),
        }
        for row in connection.execute(
            """
            SELECT model_id, model_fingerprint, dimension, count(*) AS vectors
            FROM embedding_cache
            WHERE input_type = 'document'
            GROUP BY model_id, model_fingerprint, dimension
            ORDER BY model_id, model_fingerprint
            """
        )
    ]
    meta = {
        row["key"]: row["value"]
        for row in connection.execute("SELECT key, value FROM index_meta ORDER BY key")
    }
    return {
        "documents": documents,
        "blocks": int(connection.execute("SELECT count(*) FROM document_blocks").fetchone()[0]),
        "chunks": int(connection.execute("SELECT count(*) FROM chunks").fetchone()[0]),
        "chunk_vectors": int(
            connection.execute("SELECT count(*) FROM chunk_vectors").fetchone()[0]
        ),
        "vector_models": vector_models,
        "meta": meta,
    }


def verify_index(connection: sqlite3.Connection) -> dict[str, object]:
    """检查 SQLite、外键、FTS 外部内容、块哈希和向量长度。"""
    quick_check = [row[0] for row in connection.execute("PRAGMA quick_check")]
    foreign_keys = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check")]
    connection.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")

    empty_hashes = int(
        connection.execute(
            "SELECT count(*) FROM chunks WHERE content_sha256 = ''"
        ).fetchone()[0]
    )
    invalid_vectors = int(
        connection.execute(
            """
            SELECT count(*)
            FROM embedding_cache
            WHERE length(vector) != dimension * 4
            """
        ).fetchone()[0]
    )
    vectors = [
        np.frombuffer(row["vector"], dtype="<f4")
        for row in connection.execute("SELECT vector FROM embedding_cache")
    ]
    invalid_norms = sum(
        1 for vector in vectors if abs(float(np.linalg.norm(vector)) - 1.0) > 0.001
    )
    empty_document_markdown = 0
    document_content_mismatches = 0
    source_file_mismatches = 0
    structure_block_mismatches = 0
    block_source_mismatches = 0
    chunk_source_mismatches = 0
    uncovered_leaf_blocks = 0
    stored_fenced_code_blocks = 0
    for document in connection.execute(
        """
        SELECT id, source_path, sha256, content_markdown, block_count
        FROM documents
        ORDER BY id
        """
    ):
        content = str(document["content_markdown"])
        if not content:
            empty_document_markdown += 1
            continue
        if sha256_text(content) != document["sha256"]:
            document_content_mismatches += 1
        source_path = Path(str(document["source_path"]))
        current_source = source_path if source_path.is_absolute() else 工程根 / source_path
        if not current_source.is_file() or sha256_of_file(current_source) != document["sha256"]:
            source_file_mismatches += 1

        lines = content.splitlines(keepends=True)
        parsed_blocks = build_document_blocks(content)
        stored_blocks = list(
            connection.execute(
                """
                SELECT block_type, line_start, line_end, source_markdown
                FROM document_blocks
                WHERE document_id = ?
                ORDER BY ordinal
                """,
                (int(document["id"]),),
            )
        )
        stored_fenced_code_blocks += sum(
            1 for block in stored_blocks if block["block_type"] == "围栏代码"
        )
        if int(document["block_count"]) != len(parsed_blocks) or len(stored_blocks) != len(parsed_blocks):
            structure_block_mismatches += 1
        for parsed, stored in zip(parsed_blocks, stored_blocks):
            if (
                parsed.block_type != stored["block_type"]
                or parsed.line_start != int(stored["line_start"])
                or parsed.line_end != int(stored["line_end"])
            ):
                structure_block_mismatches += 1
                break
            if parsed.source_markdown != stored["source_markdown"]:
                block_source_mismatches += 1
                break
        stored_chunks = list(
            connection.execute(
                """
                SELECT line_start, line_end, content
                FROM chunks
                WHERE document_id = ?
                ORDER BY ordinal
                """,
                (int(document["id"]),),
            )
        )
        covered_lines: set[int] = set()
        for chunk in stored_chunks:
            chunk_start = int(chunk["line_start"])
            chunk_end = int(chunk["line_end"])
            if chunk["content"] != _原始切片(lines, chunk_start, chunk_end):
                chunk_source_mismatches += 1
            covered_lines.update(range(chunk_start, chunk_end + 1))
        uncovered_leaf_blocks += sum(
            1
            for block in parsed_blocks
            if not any(
                line in covered_lines
                for line in range(block.line_start, block.line_end + 1)
            )
        )
    return {
        "quick_check": quick_check,
        "foreign_key_check": foreign_keys,
        "fts_integrity_check": "ok",
        "empty_chunk_hashes": empty_hashes,
        "invalid_vector_lengths": invalid_vectors,
        "invalid_vector_norms": invalid_norms,
        "empty_document_markdown": empty_document_markdown,
        "document_content_mismatches": document_content_mismatches,
        "source_file_mismatches": source_file_mismatches,
        "structure_block_mismatches": structure_block_mismatches,
        "block_source_mismatches": block_source_mismatches,
        "chunk_source_mismatches": chunk_source_mismatches,
        "uncovered_leaf_blocks": uncovered_leaf_blocks,
        "stored_fenced_code_blocks": stored_fenced_code_blocks,
        "full_markdown_verified": (
            empty_document_markdown == 0
            and document_content_mismatches == 0
            and source_file_mismatches == 0
            and structure_block_mismatches == 0
            and block_source_mismatches == 0
            and chunk_source_mismatches == 0
            and uncovered_leaf_blocks == 0
        ),
        **index_stats(connection),
    }


def default_sources() -> list[Path]:
    """默认只维护当前最全的技术文档。"""
    return [默认文档]


def parse_sources(values: Sequence[str] | None) -> list[Path]:
    """解析源路径；相对路径按工程根解释。"""
    if not values:
        return default_sources()
    sources: list[Path] = []
    for value in values:
        path = Path(value)
        sources.append(path if path.is_absolute() else 工程根 / path)
    return sources


def embedding_client(url: str, token_file: str) -> EmbeddingClient:
    """根据 CLI 参数构造远端 embedding 客户端。"""
    return EmbeddingClient(url, Path(token_file))


def write_json(value: object) -> None:
    """以 UTF-8 JSON 输出，便于 Codex 或其他程序消费。"""
    print(json.dumps(value, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    """定义 sync/search/stats/verify 命令面。"""
    parser = argparse.ArgumentParser(description="技术文档增量 SQLite RAG")
    parser.add_argument("--db", default=str(默认数据库), help="SQLite 索引路径")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser("sync", help="增量同步文档和向量")
    sync_parser.add_argument("--source", action="append", help="Markdown 路径，可重复")
    sync_parser.add_argument("--max-chars", type=int, default=3000, help="单块最大字符数")
    sync_parser.add_argument("--overlap-chars", type=int, default=300, help="相邻块重叠字符数")
    sync_parser.add_argument("--embedding-url", default=默认嵌入端点, help="embedding 服务地址")
    sync_parser.add_argument("--token-file", default=str(默认Token文件), help="Bearer Token 文件")

    search_parser = subparsers.add_parser("search", help="执行混合检索")
    search_parser.add_argument("query", help="自然语言问题或关键词")
    search_parser.add_argument("--limit", type=int, default=10, help="精排后返回的 Top-N")
    search_parser.add_argument("--candidate-k", type=int, default=50, help="RRF 后进入精排的 Top-K")
    search_parser.add_argument(
        "--no-rerank",
        action="store_false",
        dest="rerank",
        help="关闭本地 cross-encoder 精排",
    )
    search_parser.add_argument(
        "--no-expand",
        action="store_false",
        dest="expand_sections",
        help="不扩展为完整章节证据",
    )
    search_parser.set_defaults(rerank=True, expand_sections=True)
    search_parser.add_argument(
        "--mode",
        choices=("hybrid", "fts", "semantic"),
        default="hybrid",
        help="检索模式",
    )
    search_parser.add_argument("--embedding-url", default=默认嵌入端点, help="embedding 服务地址")
    search_parser.add_argument("--token-file", default=str(默认Token文件), help="Bearer Token 文件")
    search_parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    subparsers.add_parser("stats", help="查看索引状态")
    subparsers.add_parser("verify", help="检查 SQLite、FTS 和向量完整性")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行 CLI；错误通过非零退出码和明确消息返回。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    connection = connect_database(db_path)
    try:
        if args.command == "sync":
            if args.overlap_chars >= args.max_chars:
                parser.error("--overlap-chars 必须小于 --max-chars")
            results = [
                sync_source(
                    connection,
                    source.resolve(),
                    args.max_chars,
                    args.overlap_chars,
                )
                for source in parse_sources(args.source)
            ]
            client = embedding_client(args.embedding_url, args.token_file)
            embedding_result = sync_embeddings(connection, client)
            write_json(
                {
                    "database": str(db_path.resolve()),
                    "results": results,
                    "embedding": embedding_result,
                    **index_stats(connection),
                }
            )
            return 0

        if args.command == "search":
            client = None
            if args.mode in {"semantic", "hybrid"}:
                client = embedding_client(args.embedding_url, args.token_file)
            retrieval = search_rag(
                connection,
                args.query,
                max(1, args.limit),
                args.mode,
                client,
                candidate_k=max(1, args.candidate_k),
                use_reranker=args.rerank,
                expand_sections=args.expand_sections,
            )
            if args.json:
                write_json(
                    {
                        "query": args.query,
                        "mode": args.mode,
                        **retrieval,
                    }
                )
            else:
                results = list(retrieval["results"])
                for number, result in enumerate(results, start=1):
                    print(
                        f"[{number}] {result['heading_path']} "
                        f"({result['source']}:{result['line_start']}-{result['line_end']})"
                    )
                    print(result["snippet"])
                    print()
            return 0

        if args.command == "stats":
            write_json({"database": str(db_path.resolve()), **index_stats(connection)})
            return 0

        if args.command == "verify":
            write_json({"database": str(db_path.resolve()), **verify_index(connection)})
            return 0
    finally:
        connection.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
