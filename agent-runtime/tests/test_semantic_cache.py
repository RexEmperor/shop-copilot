"""Phase 7 语义缓存层（Semantic Cache）单元测试：验证边界隔离、阈值命中、失效与零 LLM 复用。"""
import json

import pytest

from app.graph import workers, workflow
from app.rag.semantic_cache import SemanticCache


class _FakeEmbedder:
    def __init__(self):
        self.calls = 0

    async def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        # 同义退货运费问题映射到相近向量；其他问题正交
        if "退货" in text and ("运费" in text or "邮费" in text):
            if "邮费" in text:
                return [0.99, 0.14, 0.0]
            return [1.0, 0.0, 0.0]
        if "保修" in text:
            return [0.0, 1.0, 0.0]
        return [0.0, 0.0, 1.0]


@pytest.mark.asyncio
async def test_semantic_cache_hit_miss_context_filter_and_invalidate():
    embedder = _FakeEmbedder()
    cache = SemanticCache(dsn="", embedder=embedder, threshold=0.94, ttl_seconds=60.0, enabled=True)

    # 1) 上下文指代追问禁止走语义缓存
    assert cache.is_cacheable_query("刚才那款有货吗") is False
    assert cache.is_cacheable_query("7天无理由退货运费谁出？") is True

    # 2) 首次未命中 -> 写入 -> 同义改写高相似命中 -> 低相似不命中
    assert await cache.lookup("7天无理由退货运费谁出？") is None
    citations = [{"doc_key": "policy:return", "title": "退换货规则", "heading_path": "运费说明"}]
    await cache.store("7天无理由退货运费谁出？", "非质量问题由买家承担退货运费[来源: 退换货规则]。", citations)

    hit = await cache.lookup("七天无理由退货邮费怎么算")
    assert hit is not None
    assert hit["similarity"] >= 0.94
    assert "买家承担" in hit["answer"]
    assert hit["citations"] == citations

    # 不同语义问题不应误命中
    assert await cache.lookup("耳机保修几年？") is None

    # 3) 知识库更新触发 invalidate 后应清空
    await cache.invalidate()
    assert await cache.lookup("七天无理由退货邮费怎么算") is None


@pytest.mark.asyncio
async def test_workflow_product_qa_hits_semantic_cache_with_zero_worker_llm(monkeypatch):
    embedder = _FakeEmbedder()
    cache = SemanticCache(dsn="", embedder=embedder, threshold=0.94, ttl_seconds=60.0, enabled=True)
    monkeypatch.setattr(workers, "semantic_cache", cache)

    async def _nop_history(*_a, **_kw):
        return []

    async def _nop_append(*_a, **_kw):
        return None

    monkeypatch.setattr(workflow, "get_history", _nop_history)
    monkeypatch.setattr(workflow, "append_message", _nop_append)

    worker_llm_calls = 0

    class _FakeLLM:
        model = "fake-chat"

        async def chat(self, messages, tools=None):
            nonlocal worker_llm_calls
            sys_prompt = messages[0]["content"]
            # Router 分类为 product_qa
            if "意图路由" in sys_prompt or "route" in sys_prompt:
                return {
                    "content": json.dumps({"route": "product_qa", "plan": ["product_qa"], "reason": "规则咨询"}),
                    "tool_calls": [],
                    "usage": {"total_tokens": 20},
                }
            worker_llm_calls += 1
            if tools and worker_llm_calls == 1:
                tc = {
                    "id": "tc1",
                    "name": "search_policy_docs",
                    "args": {"query": "退货运费"},
                }
                return {
                    "content": "",
                    "tool_calls": [tc],
                    "raw_assistant_message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc1",
                                "type": "function",
                                "function": {"name": "search_policy_docs", "arguments": '{"query":"退货运费"}'},
                            }
                        ],
                    },
                    "usage": {"total_tokens": 30},
                }
            return {
                "content": "非质量问题退货由买家承担运费[来源: 退换货规则]。",
                "tool_calls": [],
                "usage": {"total_tokens": 40},
            }

    async def _fake_execute(name, args, context=None):
        return json.dumps({
            "success": True,
            "citations": [{"doc_key": "policy:return", "title": "退换货规则", "heading_path": "运费"}],
            "hits": [{"content": "非质量问题退货由买家承担运费"}],
        }, ensure_ascii=False)

    monkeypatch.setattr(workers, "execute", _fake_execute)

    # 第 1 次：未命中缓存 -> 调 worker LLM + RAG 并写入语义缓存
    r1 = await workflow.run_graph("sc-sess-1", "7天无理由退货运费谁出？", llm_client=_FakeLLM())
    assert r1["cache_hit"] is False
    assert worker_llm_calls == 2
    assert "买家承担" in r1["content"]

    # 第 2 次：同义问法 -> 命中语义缓存，worker_llm_calls 保持 2（0 次额外 worker LLM 调用）
    r2 = await workflow.run_graph("sc-sess-2", "七天无理由退货邮费怎么算", llm_client=_FakeLLM())
    assert r2["cache_hit"] is True
    assert r2["agents_used"] == ["semantic_cache"]
    assert worker_llm_calls == 2
    assert "买家承担" in r2["content"]


async def test_semantic_cache_blocks_numeric_and_boundary_opposites():
    """高余弦相似度（甚至 1.0）下，核心数字、边界方向或否定极性不同时必须拒绝复用。"""
    cache = SemanticCache(dsn="", embedder=_FakeEmbedder(), threshold=0.94, enabled=True)

    await cache.store(
        "买满 200 元能用满减券吗？",
        "订单满 200 元可使用满减券。",
        [{"doc_key": "coupon", "title": "优惠券规则"}],
    )
    # 满 100 vs 满 200：即使向量完全一致，数字不同也绝不能命中
    assert await cache.lookup("买满 100 元能用满减券吗？") is None

    await cache.store(
        "7 天内支持无理由退货吗？",
        "签收 7 天内支持无理由退货。",
        [{"doc_key": "return", "title": "退货规则"}],
    )
    # 中文数字等价 + 边界一致 -> 允许命中
    hit = await cache.lookup("七天内可以无理由退货吗？")
    assert hit is not None
    # 超过 7 天 vs 7 天内 -> 边界方向相反，绝不能命中
    assert await cache.lookup("超过 7 天还能无理由退货吗？") is None
    # 否定极性相反 -> 绝不能命中
    assert await cache.lookup("7 天内不支持无理由退货吗？") is None
