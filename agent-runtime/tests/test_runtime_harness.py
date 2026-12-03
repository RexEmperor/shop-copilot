"""Agent Runtime Harness 单元测试（并发只读调度 + JSON 安全裁剪 + 图单例复用）。"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.graph import workflow
from app.graph.workers import run_worker_node
from app.runtime import harness


async def test_execute_tool_calls_batch_runs_readonly_in_parallel():
    calls = [
        {"id": "c1", "name": "get_product_detail", "args": {"product_id": 1}},
        {"id": "c2", "name": "get_product_detail", "args": {"product_id": 2}},
        {"id": "c3", "name": "search_knowledge_base", "args": {"query": "退货"}},
    ]

    async def _slow_execute(name: str, args: dict, context: dict) -> str:
        await asyncio.sleep(0.15)
        return json.dumps({"tool": name, "args": args})

    start = time.perf_counter()
    with patch.object(harness, "execute", side_effect=_slow_execute):
        results, was_parallel = await harness.execute_tool_calls_batch(
            calls, context={"session_id": "sess-1"}
        )
    elapsed = time.perf_counter() - start

    assert was_parallel is True
    assert len(results) == 3
    assert elapsed < 0.30  # 3 * 0.15s 并发应接近 0.15s，远小于串行 0.45s
    assert json.loads(results[0][1])["args"]["product_id"] == 1
    assert json.loads(results[1][1])["args"]["product_id"] == 2
    assert json.loads(results[2][1])["tool"] == "search_knowledge_base"


async def test_execute_tool_calls_batch_isolates_single_tool_exception():
    calls = [
        {"id": "c1", "name": "get_product_detail", "args": {"product_id": 1}},
        {"id": "c2", "name": "search_knowledge_base", "args": {"query": "保修"}},
    ]

    async def _flaky_execute(name: str, args: dict, context: dict) -> str:
        if name == "get_product_detail":
            raise RuntimeError("boom")
        return '{"ok": true}'

    with patch.object(harness, "execute", side_effect=_flaky_execute):
        results, was_parallel = await harness.execute_tool_calls_batch(
            calls, context={"session_id": "sess-2"}
        )

    assert was_parallel is True
    assert results[0][1].startswith("工具执行失败:")
    assert results[1][1] == '{"ok": true}'


def test_is_parallel_safe_batch_rejects_write_tools():
    assert "create_order" not in harness.READ_ONLY_TOOLS
    assert harness.is_parallel_safe_batch([
        {"name": "get_order_detail"},
        {"name": "create_aftersale"},
    ]) is False
    assert harness.is_parallel_safe_batch([
        {"name": "get_product_detail"},
        {"name": "create_order"},
    ]) is False
    assert harness.is_parallel_safe_batch([{"name": "get_order_detail"}]) is False
    assert harness.is_parallel_safe_batch([
        {"name": "get_order_detail"},
        {"name": "list_aftersales"},
    ]) is True


def test_compact_tool_output_preserves_valid_json():
    huge_payload = json.dumps({
        "success": True,
        "items": [
            {"id": i, "title": f"商品{i}", "description": "很长的描述" * 180}
            for i in range(15)
        ],
    }, ensure_ascii=False)

    compacted, saved = harness.compact_tool_output_for_llm(huge_payload, max_chars=2500)
    assert saved > 0
    assert len(compacted) <= 2500
    parsed = json.loads(compacted)  # 必须保持合法 JSON
    assert parsed["success"] is True
    assert len(parsed["items"]) < 15


async def test_worker_extracts_citations_before_compaction():
    huge_rag_out = json.dumps({
        "success": True,
        "citations": [{
            "doc_key": "policy_return",
            "title": "七天无理由退货规则",
            "heading_path": "退货运费",
            "source_path": "policies/return.md",
            "vector_score": 0.91,
        }],
        "chunks": [{"content": "规则正文" * 600} for _ in range(10)],
    }, ensure_ascii=False)

    fake_llm = SimpleNamespace(
        chat=AsyncMock(side_effect=[
            {
                "content": "",
                "raw_assistant_message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_knowledge_base", "arguments": '{"query": "退货"}'},
                    }],
                },
                "tool_calls": [{"id": "call_1", "name": "search_knowledge_base", "args": {"query": "退货"}}],
                "usage": {"total_tokens": 100},
            },
            {
                "content": "七天无理由退货规则如下。",
                "raw_assistant_message": {"content": "七天无理由退货规则如下。"},
                "tool_calls": [],
                "usage": {"total_tokens": 120},
            },
        ])
    )

    state = {
        "session_id": "sess-cite-1",
        "user_message": "退货运费怎么算",
        "history": [{"role": "user", "content": "退货运费怎么算"}],
        "plan": ["product_qa"],
        "step_index": 0,
        "stream_tokens": False,
        "usage": {},
    }

    with (
        patch("app.graph.workers.all_schemas", AsyncMock(return_value=[])),
        patch("app.graph.workers.semantic_cache.lookup", AsyncMock(return_value=None)),
        patch("app.graph.workers.semantic_cache.store", AsyncMock()),
        patch("app.graph.workers.execute", AsyncMock(return_value=huge_rag_out)),
    ):
        res = await run_worker_node("product_qa", state, fake_llm)

    assert len(res["citations"]) == 1
    assert res["citations"][0]["doc_key"] == "policy_return"
    # 第二次 LLM 调用看到的 tool content 已经被裁剪
    second_call_msgs = fake_llm.chat.call_args_list[1].args[0]
    tool_msg = [m for m in second_call_msgs if m["role"] == "tool"][0]
    assert len(tool_msg["content"]) <= 3500
    assert json.loads(tool_msg["content"])["success"] is True


def test_build_graph_caches_default_singleton():
    workflow._DEFAULT_GRAPH = None
    g1 = workflow.build_graph()
    g2 = workflow.build_graph(workflow.llm)
    custom_client = SimpleNamespace()
    g3 = workflow.build_graph(custom_client)

    assert g1 is g2
    assert g3 is not g1
