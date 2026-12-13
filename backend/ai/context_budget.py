"""上下文预算 —— 给 system prompt 的所有注入块共享一份 token 额度（整改 D5）

历史窗口在 ``ai/memory.py`` 里早有限额（``MAX_HISTORY_TOKENS``），但注入块没有：
``services/ai_chat.py`` 的 ``CONTEXT_BLOCKS`` 谁大谁说了算。``kb`` 块有
``RAG_CHUNK_SIZE × RAG_TOP_K`` 兜着，``knowledge``（FAQ 答案）与 ``profile``
（画像文本）没有硬上限，三者叠加后要么撞上游的上下文窗口，要么被静默截掉后半截。

两条口径，写在这里免得各处再猜一遍：

1. **估算**：宽字符（CJK 等）1 字 ≈ 1 token，其余 4 字符 ≈ 1 token。
   不用「字符数 / 4」——那是英文口径，中文会被低估约 4 倍，等于没裁。
   这与 ``ai/memory.py`` 的「中文 1 字 ≈ 1 token」一致，也不引入 tiktoken 依赖。
2. **裁剪**：块顺序即优先级（``CONTEXT_BLOCKS`` 注册序，越基础越靠前）。按序累计，
   装不下的那个块就地截断并留标记，其后更低优先级的块全部丢弃。
   ``PROTECTED_BLOCKS`` 里的块永不裁剪：预算配错时宁可超一点，也不要丢掉
   ``date_anchor``——相对时间全靠它换算，丢了整段对话都在猜日期。
"""

import unicodedata

# 「宽字符」判定：东亚宽/全宽字符另有 2 列显示宽度，语料上基本等价于 1 token 以上
_WIDE_WIDTHS = frozenset({"W", "F"})

# 预算兜不住时可裁块的收尾标记：既提醒模型内容不完整，也便于人工排查 prompt
TRUNCATION_MARKER = "\n…（内容超出上下文预算，已截断）"

# 永不裁剪的块（按 CONTEXT_BLOCKS 的注册名）。新增块默认不保护。
PROTECTED_BLOCKS = frozenset({"date_anchor"})


def _is_wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in _WIDE_WIDTHS


def estimate_tokens(text: str | None) -> int:
    """轻量 token 估算（见模块 docstring 口径 1）。空串返回 0。"""
    if not text:
        return 0
    wide = sum(1 for ch in text if _is_wide(ch))
    return wide + (len(text) - wide + 3) // 4


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    """按 1/4 token 为单位累加，返回不超过 ``max_tokens`` 的前缀。

    以「四分之一 token」为单位做整数累加，是为了和 :func:`estimate_tokens`
    的向上取整口径对齐：这里留出的余量足以覆盖舍入误差。
    """
    limit = max_tokens * 4
    used = 0
    for idx, ch in enumerate(text):
        used += 4 if _is_wide(ch) else 1
        if used > limit:
            return text[:idx]
    return text


def truncate_with_marker(text: str, max_tokens: int) -> str:
    """截断并补收尾标记；连标记都装不下时返回空串（该块视为未注入）。"""
    marker_cost = estimate_tokens(TRUNCATION_MARKER)
    body = _truncate_to_tokens(text, max(max_tokens - marker_cost - 4, 0))
    if not body.strip():
        return ""
    return body + TRUNCATION_MARKER


def fit_context_blocks(
    blocks: list[tuple[str, str]], budget: int
) -> list[tuple[str, str]]:
    """按优先级把块裁进 ``budget``（口径 2），返回保序的 ``[(name, text)]``。

    ``budget`` 是**注入块的可用额度**，调用方需先扣掉基础 prompt 等固定开销。
    预算为负或 0 时只剩受保护块——这是配置损坏时的确定性行为，不是异常路径。
    """
    kept: list[tuple[str, str]] = []
    used = 0

    for name, text in blocks:
        if not text or not text.strip():
            continue
        cost = estimate_tokens(text)

        if used + cost <= budget:
            kept.append((name, text))
            used += cost
            continue

        if name in PROTECTED_BLOCKS:
            # 受保护块宁可超预算也要完整保留（口径 2）
            kept.append((name, text))
            used += cost
            continue

        # 装不下：就地截断这个块，再往后的低优先级块一律丢弃
        trimmed = truncate_with_marker(text, budget - used)
        if trimmed:
            kept.append((name, trimmed))
        break

    return kept
