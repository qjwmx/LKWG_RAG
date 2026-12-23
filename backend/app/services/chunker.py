"""文本切分（支持 Markdown 标题层级感知与零成本上下文前缀增强）。

核心策略
--------
1. **结构感知切分（Markdown Header-Aware）**：
   先按 ``# / ## / ### / ####`` 标题边界切分章节并维护章节路径栈
   （如 ``PvP基础规则 > 双属性克制``），避免把标题和正文硬生生拆成两半。
2. **零成本上下文增强（Lightweight Contextual Retrieval）**：
   借鉴 Anthropic Contextual Retrieval 思路，在不消耗额外 LLM Token 的前提下，
   为每个切片自动附加 ``[文档：xxx | 章节：A > B]`` 前缀后再做向量化与 BM25 建索引，
   防止靠后切片脱离主语导致召回偏移。
3. **短文本不切**：
   无章节结构且短于 ``min_chunk_length`` 的文本整篇作为一个切片，保留完整语义。
"""

from __future__ import annotations

import re

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.config import settings

# 顺序即优先级。中文标点在英文之前是刻意的。
_SEPARATORS = [
    "\n\n",
    "\n",
    "。",
    "！",
    "？",
    "；",
    ".",
    "!",
    "?",
    ";",
    "，",
    ",",
    " ",
    "",
]

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
# CommonMark 围栏代码块：由至少 3 个连续 ` 或 ~ 开启；闭合必须使用同一种符号、
# 长度 >= 开启长度，且行尾不能带其他字符（如语言名）。
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def _build_splitter(chunk_size: int, chunk_overlap: int) -> RecursiveCharacterTextSplitter:
    return RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=_SEPARATORS,
        keep_separator=True,
        length_function=len,
    )


def _split_markdown_sections(text: str) -> list[tuple[str, str]]:
    """按 Markdown 标题（#..####）分节，返回 ``[(章节路径, 原始章节文本), ...]``。

    原文中的 ``# 标题`` 行会原样保留在章节文本中，不破坏 Markdown 语法。
    """
    lines = text.splitlines()
    stack: list[tuple[int, str]] = []
    sections: list[tuple[str, list[str]]] = []
    current_path = ""
    current_lines: list[str] = []
    has_any_heading = False
    fence_char = ""
    fence_len = 0

    for line in lines:
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker, info = fence_match.group(1), fence_match.group(2)
            if not fence_char:
                # CommonMark：反引号围栏的 info string 不能包含反引号（避免误判行内代码）
                if marker[0] == "~" or "`" not in info:
                    fence_char = marker[0]
                    fence_len = len(marker)
                    current_lines.append(line)
                    continue
            elif marker[0] == fence_char and len(marker) >= fence_len and not info.strip():
                fence_char = ""
                fence_len = 0
                current_lines.append(line)
                continue
        match = None if fence_char else _HEADING_RE.match(line)
        if match:
            has_any_heading = True
            # 若当前缓冲里已有非标题正文，先落成一节；若只有父标题（如 # H1 紧跟 ## H2），
            # 则并入子节，避免切出只有一行空标题的碎片切片。
            has_body = any(l.strip() and not _HEADING_RE.match(l) for l in current_lines)
            if current_lines and has_body:
                sections.append((current_path, current_lines))
                current_lines = []
            level = len(match.group(1))
            heading = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
            current_path = " > ".join(h for _, h in stack)
            current_lines.append(line)
        else:
            current_lines.append(line)

    if current_lines and any(l.strip() for l in current_lines):
        sections.append((current_path, current_lines))

    if not has_any_heading:
        return [("", text)]
    return [(path, "\n".join(buf).strip()) for path, buf in sections if any(l.strip() for l in buf)]


def _format_prefix(doc_title: str, section_path: str) -> str:
    parts: list[str] = []
    if doc_title:
        parts.append(f"文档：{doc_title}")
    if section_path:
        parts.append(f"章节：{section_path}")
    if not parts:
        return ""
    return f"[{' | '.join(parts)}]\n"


def split_text(
    text: str,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    *,
    doc_title: str = "",
) -> list[str]:
    """把长文本切成带上下文前缀的重叠片段。"""
    text = (text or "").strip()
    if not text:
        return []

    effective_size = chunk_size or settings.chunk_size
    effective_overlap = chunk_overlap or settings.chunk_overlap
    title = (doc_title or "").strip()

    sections = _split_markdown_sections(text)
    has_headings = any(path for path, _ in sections)

    # 无标题结构的短文本整篇保留，不硬切
    if not has_headings and len(text) <= settings.min_chunk_length:
        prefix = _format_prefix(title, "")
        return [f"{prefix}{text}" if prefix and not text.startswith(prefix) else text]

    splitter = _build_splitter(effective_size, effective_overlap)
    chunks: list[str] = []

    for section_path, section_body in sections:
        section_body = section_body.strip()
        if not section_body:
            continue
        pieces = (
            [section_body]
            if len(section_body) <= effective_size
            else [p.strip() for p in splitter.split_text(section_body) if p.strip()]
        )
        prefix = _format_prefix(title, section_path)
        for piece in pieces:
            if prefix and not piece.startswith(prefix):
                chunks.append(f"{prefix}{piece}")
            else:
                chunks.append(piece)

    return chunks
