"""D5 上下文统一预算 —— system prompt 的各注入块共享一份 token 预算

为什么需要（整改 D5 证据链）：
1. 历史窗口早有预算（`ai/memory.py` 的 `MAX_HISTORY_TOKENS`），但注入块没有：
   `services/ai_chat.py` 的 `CONTEXT_BLOCKS` 逐块拼进 system prompt，谁大谁说了算；
2. `kb` 块的上限是 `RAG_CHUNK_SIZE=500 × RAG_TOP_K=3`，但 `knowledge` 块（FAQ 答案）
   与 `profile` 块（画像文本）没有硬上限，三者叠加后再被上游模型的上下文窗口一卡，
   表现为「对话突然报上游错误」或「后半截上下文被静默截掉」；
3. 三个块都是灰度开关（默认关/开不定），所以「总能装下」不能靠配置，必须靠代码兜。

设计取舍（与整改计划的一处偏离，已实测）：
- 计划写「估算器用字符数/4」，但那是英文口径。中文在 /4 下被低估约 4 倍，
  4000 的预算实际能塞进 16000 token，等于没裁。这里按字符类别估算：
  宽字符（CJK 等）1 字 ≈ 1 token，其余 4 字符 ≈ 1 token —— 与 `ai/memory.py`
  既有的「中文 1 字 ≈ 1 token」口径一致，不引入 tiktoken 依赖。
- 块顺序即优先级（`CONTEXT_BLOCKS` 注册序，date_anchor 在最前）：按序累计，
  装不下的那个块就地截断，其后更低优先级的块全部丢弃；
  `date_anchor` 受保护，预算配错时宁可超一点也要留下时间锚点
  （相对时间的换算基准，丢了整段对话都会答错）。

覆盖三个面：
- 估算器口径（中文不被低估、ASCII 按 4 折算、空串为 0）；
- 裁剪策略（超预算时先裁谁、截断标记、受保护块）；
- 接在真实组装链路上（`build_system_prompt`）后，最终 prompt 真的不超预算，
  且 sources 只透传「实际注入了内容的块」的命中。
"""

import pytest

from ai import chat_chain
from ai.context_budget import PROTECTED_BLOCKS, estimate_tokens, fit_context_blocks
from services import ai_chat


class TestEstimateTokens:
    def test_empty_is_zero(self):
        assert estimate_tokens("") == 0
        assert estimate_tokens(None) == 0

    def test_cjk_one_char_one_token(self):
        """中文不被 /4 低估 —— 这正是计划里那个口径不可用的原因"""
        assert estimate_tokens("记账") == 2
        assert estimate_tokens("记" * 1000) == 1000

    def test_ascii_quarter(self):
        assert estimate_tokens("a" * 400) == 100
        # 不足 4 字符也向上取整（宁可高估，不要超预算）
        assert estimate_tokens("abc") == 1

    def test_mixed_text(self):
        # 2 个中文 + 4 个 ASCII = 2 + 1
        assert estimate_tokens("记账abcd") == 3

    def test_punctuation_counts(self):
        """标点也占 token，空串之外一律不得为 0"""
        assert estimate_tokens("，。！") == 3


class TestFitContextBlocks:
    def test_under_budget_keeps_all_as_is(self):
        blocks = [("date_anchor", "日期块"), ("finance", "财务块"), ("kb", "知识块")]
        assert fit_context_blocks(blocks, 100) == blocks

    def test_empty_blocks_are_skipped(self):
        blocks = [("date_anchor", "日期块"), ("finance", "   "), ("kb", "知识块")]
        assert fit_context_blocks(blocks, 100) == [("date_anchor", "日期块"), ("kb", "知识块")]

    def test_lowest_priority_block_dropped_first(self):
        """超预算时从尾部丢：kb 先走，finance 原样保留"""
        blocks = [
            ("date_anchor", "日" * 10),
            ("finance", "财" * 20),
            ("kb", "知" * 50),
        ]
        kept = fit_context_blocks(blocks, 40)
        assert [name for name, _ in kept] == ["date_anchor", "finance"]
        assert dict(kept)["finance"] == "财" * 20

    def test_oversized_block_truncated_with_marker(self):
        """装不下的那个块就地截断，并留下截断标记（模型要知道内容不完整）"""
        blocks = [("date_anchor", "日" * 10), ("kb", "知" * 500)]
        kept = fit_context_blocks(blocks, 100)

        names = [name for name, _ in kept]
        assert names == ["date_anchor", "kb"], "受保护块与截断块之前的块都要保住"
        kb_text = dict(kept)["kb"]
        assert "已截断" in kb_text
        assert len(kb_text) < 500
        # 总估算仍受预算约束
        assert sum(estimate_tokens(t) for _, t in kept) <= 100

    def test_protected_block_never_dropped(self):
        """预算小到装不下 date_anchor 时也不裁：宁可超一点，别丢时间锚点"""
        blocks = [("date_anchor", "日" * 200), ("finance", "财" * 10)]
        kept = fit_context_blocks(blocks, 50)
        assert [name for name, _ in kept] == ["date_anchor"]

    def test_protected_set_covers_date_anchor(self):
        """受保护集合是显式契约：新增块默认不保护，date_anchor 必须在内"""
        assert "date_anchor" in PROTECTED_BLOCKS

    def test_budget_zero_keeps_only_protected(self):
        blocks = [("date_anchor", "日期"), ("finance", "财务"), ("kb", "知识")]
        assert [name for name, _ in fit_context_blocks(blocks, 0)] == ["date_anchor"]


# ── 接在真实组装链路上 ────────────────────────────────────────────────────


def _base_tokens() -> int:
    """基础约束 + 注入块分隔标记的固定开销，预算必须先把这块扣掉"""
    return estimate_tokens(chat_chain.SYSTEM_PROMPT) + estimate_tokens(
        chat_chain.BLOCK_SEPARATOR
    )


def _patch_blocks(monkeypatch, blocks):
    monkeypatch.setattr(ai_chat, "CONTEXT_BLOCKS", blocks)


class _FakeDB:
    """build_system_prompt 的 db 参数原样透传给块构造器，这里全部打桩，不许触库"""


class TestBuildSystemPromptBudget:
    @pytest.mark.asyncio
    async def test_huge_kb_block_trimmed_to_budget(self, monkeypatch):
        """超长 kb content（远超 RAG_CHUNK_SIZE）→ 最终 system prompt 不超预算"""

        async def _anchor(db, user_id, query):
            return ("\n\n[当前日期] 2026-11-18\n", [])

        async def _finance(db, user_id, query):
            return ("[财务数据] 本月支出 1200 元", [])

        async def _huge(db, user_id, query):
            return ("[财务知识] " + "长" * 8000, [{"id": 9, "question": "预算怎么定", "score": 0.8}])

        _patch_blocks(
            monkeypatch,
            [("date_anchor", _anchor), ("finance", _finance), ("kb", _huge)],
        )
        budget = _base_tokens() + 600
        monkeypatch.setattr(ai_chat, "CONTEXT_TOTAL_TOKEN_BUDGET", budget)

        prompt, sources = await ai_chat.build_system_prompt(_FakeDB(), 1, "预算怎么定")

        assert estimate_tokens(prompt) <= budget, "system prompt 必须落在统一预算内"
        assert "[当前日期] 2026-11-18" in prompt, "受保护的日期锚点被裁了"
        assert "[财务数据] 本月支出 1200 元" in prompt, "高优先级块被更低优先级的 kb 挤掉了"
        assert "长" in prompt, "kb 块应保留截断后的开头，而不是整块消失"
        assert prompt.count("长") < 8000
        # 被截断的块内容还在 prompt 里，它的来源就该透传（前端要能溯源）
        assert sources == [{"id": 9, "question": "预算怎么定", "score": 0.8}]

    @pytest.mark.asyncio
    async def test_dropped_block_sources_not_forwarded(self, monkeypatch):
        """内容整块没进 prompt 的块，其 sources 也不许透传（否则前端展示未注入的来源）"""

        async def _anchor(db, user_id, query):
            return ("\n\n[当前日期] 2026-11-18\n", [])

        async def _finance(db, user_id, query):
            return ("[财务数据] " + "财" * 400, [])

        async def _profile(db, user_id, query):
            return ("[用户画像] 按月储蓄型", [])

        async def _kb(db, user_id, query):
            return ("[财务知识] 条目", [{"id": 7, "question": "什么是储蓄率", "score": 0.9}])

        _patch_blocks(
            monkeypatch,
            [
                ("date_anchor", _anchor),
                ("finance", _finance),
                ("profile", _profile),
                ("kb", _kb),
            ],
        )
        # 刚好只够 date_anchor + finance：profile 及其后的块都要被丢掉
        budget = _base_tokens() + estimate_tokens("日" * 0) + 420
        monkeypatch.setattr(ai_chat, "CONTEXT_TOTAL_TOKEN_BUDGET", budget)

        prompt, sources = await ai_chat.build_system_prompt(_FakeDB(), 1, "什么是储蓄率")

        assert estimate_tokens(prompt) <= budget
        assert "[财务数据]" in prompt
        assert "[用户画像]" not in prompt
        assert sources == [], "未注入的块不得透传来源"

    @pytest.mark.asyncio
    async def test_block_failure_does_not_break_budget(self, monkeypatch):
        """既有契约不变：单块构造失败只跳过该块，不影响其它块与预算"""

        async def _anchor(db, user_id, query):
            return ("\n\n[当前日期] 2026-11-18\n", [])

        async def _boom(db, user_id, query):
            raise RuntimeError("db exploded")

        _patch_blocks(monkeypatch, [("date_anchor", _anchor), ("finance", _boom)])
        budget = _base_tokens() + 100
        monkeypatch.setattr(ai_chat, "CONTEXT_TOTAL_TOKEN_BUDGET", budget)

        prompt, sources = await ai_chat.build_system_prompt(_FakeDB(), 1, "你好")

        assert "[当前日期] 2026-11-18" in prompt
        assert sources == []
        assert estimate_tokens(prompt) <= budget
