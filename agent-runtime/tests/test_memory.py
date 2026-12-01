"""双层记忆与上下文工程单元测试。"""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.memory import service as mem_svc


def test_compute_history_window_respects_summarized_count():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(16)]

    # 未压缩过：按 max_fallback 截断
    w0 = mem_svc.compute_history_window(history, 0, recent_min=6, max_fallback=10)
    assert len(w0) == 10
    assert w0[0]["content"] == "m6"

    # 前 10 条已压缩：只取第 10..15 条（共 6 条）
    w1 = mem_svc.compute_history_window(history, 10, recent_min=6, max_fallback=20)
    assert len(w1) == 6
    assert w1[0]["content"] == "m10"

    # 前 13 条已压缩，剩余仅 3 条 < recent_min=6：保底保留末尾 6 条
    w2 = mem_svc.compute_history_window(history, 13, recent_min=6, max_fallback=20)
    assert len(w2) == 6
    assert w2[0]["content"] == "m10"


def test_format_memory_block_role_isolation():
    mem_ctx = {
        "session_summary": "用户预算800以内，关注送长辈礼物，曾询问订单 SC2026111201。",
        "user_memories": [
            {"key": "budget_pref", "label": "预算偏好", "value": "800元以内"},
            {"key": "avoidance", "label": "明确排斥项", "value": "不要入耳式耳机"},
        ],
    }

    guide_block = mem_svc.format_memory_block_for_role("guide", mem_ctx)
    assert "用户历史购物偏好" in guide_block
    assert "不要入耳式耳机" in guide_block
    assert "本轮对话前情摘要" in guide_block

    order_block = mem_svc.format_memory_block_for_role("order_aftersale", mem_ctx)
    assert "SC2026111201" in order_block
    assert "用户历史购物偏好" not in order_block
    assert "不要入耳式耳机" not in order_block

    qa_block = mem_svc.format_memory_block_for_role("product_qa", mem_ctx)
    assert "本轮对话前情摘要" in qa_block
    assert "用户历史购物偏好" not in qa_block
    assert "800元以内" not in qa_block

    router_block = mem_svc.format_memory_block_for_role("router", mem_ctx)
    assert router_block.startswith("【前情摘要】")
    assert "不要入耳式耳机" not in router_block


def test_eval_session_and_preference_filter():
    assert mem_svc.is_isolated_eval_session("eval-v2-001") is True
    assert mem_svc.is_isolated_eval_session("web-abc12345") is False

    assert mem_svc.should_extract_preferences("guide", "我想买个送长辈的礼物，预算800以内", "web-1") is True
    assert mem_svc.should_extract_preferences("guide", "预算800以内", "eval-v2-001") is False
    assert mem_svc.should_extract_preferences("chitchat", "你好呀，喜欢跟你聊天", "web-1") is False
    assert mem_svc.should_extract_preferences("product_qa", "七天无理由退货怎么算运费", "web-1") is False
    assert mem_svc.should_extract_preferences("order_aftersale", "我以后不要入耳式耳机", "web-1") is True


def test_parse_extracted_memories_handles_code_fence():
    raw = """```json
[
  {"key": "budget_pref", "value": "800元以内", "confidence": 0.95},
  {"key": "avoidance", "value": "不要入耳式", "confidence": 0.9},
  {"key": "", "value": "invalid"}
]
```"""
    parsed = mem_svc.parse_extracted_memories(raw)
    assert len(parsed) == 2
    assert parsed[0]["key"] == "budget_pref"
    assert parsed[1]["value"] == "不要入耳式"


async def test_load_memory_context_isolates_eval_session():
    history = [{"role": "user", "content": "hi"}]
    with (
        patch.object(mem_svc, "_load_session_summary", AsyncMock(return_value=("前情", 0))),
        patch.object(mem_svc, "list_user_memories", AsyncMock(return_value=[{"key": "k", "value": "v"}])) as mock_list,
    ):
        ctx_eval = await mem_svc.load_memory_context("eval-v2-01", "u-123", history)
        assert ctx_eval["user_memories"] == []
        mock_list.assert_not_awaited()

        ctx_web = await mem_svc.load_memory_context("web-12345678", "u-123", history)
        assert len(ctx_web["user_memories"]) == 1
        mock_list.assert_awaited_once()


async def test_maybe_compress_session_updates_cursor_and_cache():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i}"} for i in range(14)]
    fake_db = AsyncMock()
    fake_db.get = AsyncMock(return_value=None)
    fake_db.add = lambda obj: None
    fake_db.commit = AsyncMock()

    @asynccontextmanager
    async def _fake_session():
        yield fake_db

    fake_llm = SimpleNamespace(chat=AsyncMock(return_value={"content": "用户预算800内，送长辈礼物。"}))
    fake_redis = AsyncMock()

    with (
        patch.object(mem_svc, "_load_session_summary", AsyncMock(return_value=("", 0))),
        patch.object(mem_svc, "async_session", _fake_session),
        patch.object(mem_svc, "redis", fake_redis),
    ):
        ok = await mem_svc.maybe_compress_session("web-compress-1", history, llm_client=fake_llm)

    assert ok is True
    fake_llm.chat.assert_awaited_once()
    fake_db.commit.assert_awaited_once()
    fake_redis.set.assert_awaited_once()


def test_bg_llm_uses_isolated_circuit_breaker(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    mem_svc._bg_llm = None
    bg = mem_svc._get_bg_llm()
    assert bg is not None
    from app.graph.workflow import llm as main_llm
    assert bg.breaker is not main_llm.breaker
