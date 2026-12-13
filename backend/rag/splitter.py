"""结构感知切分 — markdown 标题 → 段落 → 句子 → 硬切重叠（RAG 方案 §5.1）

策略（结构优先、递归回退）：
1. 先按 markdown 标题（#/##/…）切大节，记录 heading_path（引用展示用）；
2. 节内按空行切段落；
3. 段落超限时按中文/英文句末标点切句子，句子尽量成组不拆散；
4. 单句仍超限才按窗口硬切，保留 overlap 重叠保证跨段语义连续。

质量检查：去空白后 < RAG_CHUNK_MIN 的碎片合并到相邻块；纯符号/纯数字丢弃；
每条目 chunk 数有上限（成本护栏，超出截断并告警）。
"""

import logging
import re

from config.settings import (
    RAG_CHUNK_MIN, RAG_CHUNK_OVERLAP, RAG_CHUNK_SIZE, RAG_MAX_CHUNKS_PER_ENTRY,
)

logger = logging.getLogger(__name__)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])\s*")
_PUNCT_ONLY_RE = re.compile(r"^[\s\d\W_]+$", re.UNICODE)


def clean_text(text: str) -> str:
    """入库前清洗：NFKC、去零宽字符、折叠 3+ 连续空行为 2、去首尾空白"""
    import unicodedata

    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def is_noise(text: str) -> bool:
    """纯符号/纯数字/空文本 → 丢弃（不浪费 Embedding 计费）"""
    return not text or bool(_PUNCT_ONLY_RE.match(text.strip()))


def split_entry(content: str, *, title: str = "") -> list[dict]:
    """知识条目正文 → chunk 列表。

    返回 ``[{content, heading_path, char_count, chunk_index}]``，chunk_index 依序。
    title 不参与切分（单条 chunk 语义由标题+正文共同承载，标题拼进每个 chunk
    的向量化文本由 ingest 层决定；这里只切正文）。
    """
    content = clean_text(content)
    if not content or is_noise(content):
        return []

    sections = _split_by_headings(content)
    raw: list[tuple[str, str]] = []   # (text, heading_path)
    for path, body in sections:
        for para in _split_paragraphs(body):
            raw.append((para, path))

    # 短于 MIN 的碎片并入相邻块（尽量保住语义完整性，减少碎片 chunk）
    raw = _merge_tiny(raw)

    chunks: list[dict] = []
    for text, path in raw:
        if is_noise(text):
            continue
        if len(text) <= RAG_CHUNK_SIZE:
            chunks.append({
                "content": text, "heading_path": path,
                "char_count": len(text),
            })
            continue
        chunks.extend({
            "content": piece, "heading_path": path, "char_count": len(piece),
        } for piece in _hard_split(text))

    if len(chunks) > RAG_MAX_CHUNKS_PER_ENTRY:
        logger.warning(
            "kb entry chunks=%d 超过上限 %d，已截断（请拆分条目）",
            len(chunks), RAG_MAX_CHUNKS_PER_ENTRY,
        )
        chunks = chunks[:RAG_MAX_CHUNKS_PER_ENTRY]

    for i, c in enumerate(chunks):
        c["chunk_index"] = i
    return chunks


def _split_by_headings(content: str) -> list[tuple[str, str]]:
    """按 markdown 标题切节。返回 [(heading_path, body)]；无标题时整篇一节。"""
    sections: list[tuple[str, str]] = []
    path: list[str] = []
    buf: list[str] = []

    def _flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append((" / ".join(path[-2:]) if path else "", body))
        buf.clear()

    for line in content.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            _flush()
            level = len(m.group(1))
            # 维护标题层级栈：level 回退到对应深度再追加
            del path[level - 1:]
            path.append(m.group(2))
            continue
        buf.append(line)
    _flush()
    if not sections:
        sections.append(("", content))
    return sections


def _split_paragraphs(body: str) -> list[str]:
    """段落切分；超长段落继续切句子，单句超限交给硬切。"""
    out: list[str] = []
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        out.append(para)
    return out


def _merge_tiny(raw: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """长度 < RAG_CHUNK_MIN 的碎片并入相邻同 path 的块；全部碎片则原样保留"""
    merged: list[tuple[str, str]] = []
    for text, path in raw:
        if merged and len(text) < RAG_CHUNK_MIN and merged[-1][1] == path:
            prev_text, prev_path = merged[-1]
            merged[-1] = (f"{prev_text}\n{text}", prev_path)
        elif merged and len(merged[-1][0]) < RAG_CHUNK_MIN and merged[-1][1] == path:
            prev_text, prev_path = merged[-1]
            merged[-1] = (f"{prev_text}\n{text}", prev_path)
        else:
            merged.append((text, path))
    return merged


def _hard_split(text: str) -> list[str]:
    """超长文本：先按句子聚合成 ≤SIZE 的块，单句超限再按窗口硬切（带 overlap）"""
    sentences = [s for s in _SENT_SPLIT_RE.split(text) if s.strip()]
    pieces: list[str] = []
    buf = ""
    for s in sentences:
        if len(s) > RAG_CHUNK_SIZE:
            if buf:
                pieces.append(buf)
                buf = ""
            pieces.extend(_window_split(s))
            continue
        if len(buf) + len(s) > RAG_CHUNK_SIZE and buf:
            pieces.append(buf)
            buf = s
        else:
            buf = f"{buf}{s}" if not buf or buf.endswith(("\n",)) else f"{buf}{s}"
    if buf:
        pieces.append(buf)
    return pieces


def _window_split(text: str) -> list[str]:
    step = max(RAG_CHUNK_SIZE - RAG_CHUNK_OVERLAP, 1)
    return [text[i:i + RAG_CHUNK_SIZE] for i in range(0, len(text), step)]
