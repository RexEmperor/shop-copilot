"""Agent Runtime Harness：只读工具并发调度 + JSON 结构安全裁剪。

核心约束：
1. 仅当同轮全部 tool_calls 均为只读工具且不在 HIGH_RISK_WRITE_TOOLS 中时，才走 asyncio.gather 并发；
2. 任何工具异常在批内捕获为错误字符串，绝不因单个工具失败中断整批并发；
3. 输出裁剪必须保证返回值依然是合法 JSON，且必须在 citations 提取与故障判定之后再喂给 LLM。
"""
import asyncio
import json
from typing import Any

from app import config
from app.guardrails.confirmation import HIGH_RISK_WRITE_TOOLS
from app.metrics import metrics
from app.tools import execute

READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "list_categories",
    "search_products",
    "get_product_detail",
    "semantic_search_products",
    "list_orders",
    "get_order_detail",
    "list_aftersales",
    "search_knowledge_base",
    "get_current_time",
    "count_chat_history",
})

_DEFAULT_TOOL_MAX_CHARS = int(getattr(config, "HARNESS_TOOL_MAX_CHARS", 3500))


def is_parallel_safe_batch(tool_calls: list[dict[str, Any]]) -> bool:
    """仅当本轮有 >=2 个工具调用且全部为只读安全工具时才并发。"""
    if len(tool_calls) < 2:
        return False
    return all(
        (c.get("name") in READ_ONLY_TOOLS) and (c.get("name") not in HIGH_RISK_WRITE_TOOLS)
        for c in tool_calls
    )


async def execute_tool_calls_batch(
    tool_calls: list[dict[str, Any]],
    *,
    context: dict[str, Any],
) -> tuple[list[tuple[dict[str, Any], str]], bool]:
    """执行同轮工具调用；全只读多工具时并发执行，否则按原顺序串行返回。

    Note: 含 HIGH_RISK_WRITE_TOOLS 的拦截逻辑仍在调用方按单条处理，
    本函数仅负责安全工具的实际执行。
    """
    if not tool_calls:
        return [], False

    if is_parallel_safe_batch(tool_calls):
        async def _run_one(call: dict[str, Any]) -> str:
            try:
                return await execute(call["name"], call.get("args") or {}, context=context)
            except Exception as exc:
                return f"工具执行失败: {exc!r}"

        outputs = await asyncio.gather(*(_run_one(c) for c in tool_calls))
        metrics.inc_tool_parallel_batch()
        return list(zip(tool_calls, outputs)), True

    results: list[tuple[dict[str, Any], str]] = []
    for call in tool_calls:
        try:
            out = await execute(call["name"], call.get("args") or {}, context=context)
        except Exception as exc:
            out = f"工具执行失败: {exc!r}"
        results.append((call, out))
    return results, False


def _shrink_json_value(val: Any, *, max_str: int = 420, max_list: int = 8) -> Any:
    if isinstance(val, str):
        return val if len(val) <= max_str else f"{val[:max_str]}…(已截断)"
    if isinstance(val, list):
        kept = [_shrink_json_value(item, max_str=max_str, max_list=max_list) for item in val[:max_list]]
        if len(val) > max_list:
            kept.append({"_truncated_items": len(val) - max_list})
        return kept
    if isinstance(val, dict):
        return {
            k: _shrink_json_value(v, max_str=max_str, max_list=max_list)
            for k, v in val.items()
        }
    return val


def compact_tool_output_for_llm(
    raw_output: str,
    *,
    max_chars: int = _DEFAULT_TOOL_MAX_CHARS,
) -> tuple[str, int]:
    """对超长工具输出做 JSON 结构感知裁剪，保证返回仍是合法 JSON。

    返回 (compacted_text, saved_chars)。
    """
    if not raw_output or len(raw_output) <= max_chars:
        return raw_output, 0

    try:
        parsed = json.loads(raw_output)
        shrunk = _shrink_json_value(parsed, max_str=360, max_list=8)
        compacted = json.dumps(shrunk, ensure_ascii=False)
        if len(compacted) <= max_chars:
            return compacted, max(0, len(raw_output) - len(compacted))

        # 进一步收紧列表与字符串长度
        shrunk_tight = _shrink_json_value(parsed, max_str=160, max_list=5)
        compacted = json.dumps(shrunk_tight, ensure_ascii=False)
        if len(compacted) <= max_chars:
            return compacted, max(0, len(raw_output) - len(compacted))
    except json.JSONDecodeError:
        pass

    fallback_payload = json.dumps(
        {
            "truncated": True,
            "original_chars": len(raw_output),
            "preview": raw_output[: max(200, max_chars - 80)],
        },
        ensure_ascii=False,
    )
    return fallback_payload, max(0, len(raw_output) - len(fallback_payload))
