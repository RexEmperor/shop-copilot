"""Phase 5 S4 轻量级监控指标收集器（同时支持 JSON 与 Prometheus 文本暴露格式）。"""
from collections import Counter
import time
from typing import Any


class RuntimeMetrics:
    def __init__(self):
        self.started_at = time.time()
        self.requests_total = 0
        self.degraded_total = 0
        self.guardrail_blocked_total = 0
        self.confirmation_required_total = 0
        self.confirmation_executed_total = 0
        self.semantic_cache_hits_total = 0
        self.memory_recalls_total = 0
        self.context_compressions_total = 0
        self.tool_parallel_batches_total = 0
        self.tokens_total = 0
        self.latency_sum_s = 0.0
        self.route_counts: Counter[str] = Counter()
        self.guardrail_categories: Counter[str] = Counter()

    def record_chat(
        self,
        *,
        route: str,
        elapsed_s: float,
        usage: dict[str, Any] | None = None,
        degraded: bool = False,
        blocked_by_guardrail: str | None = None,
        pending_confirmation: dict[str, Any] | None = None,
        executed_confirmation: bool = False,
        cache_hit: bool = False,
    ) -> None:
        self.requests_total += 1
        self.route_counts[route or "unknown"] += 1
        self.latency_sum_s += max(0.0, float(elapsed_s))
        self.tokens_total += int((usage or {}).get("total_tokens", 0))
        if degraded:
            self.degraded_total += 1
        if blocked_by_guardrail:
            self.guardrail_blocked_total += 1
            self.guardrail_categories[blocked_by_guardrail] += 1
        if pending_confirmation:
            self.confirmation_required_total += 1
        if executed_confirmation:
            self.confirmation_executed_total += 1
        if cache_hit:
            self.semantic_cache_hits_total += 1

    def inc_memory_recall(self, count: int = 1) -> None:
        if count > 0:
            self.memory_recalls_total += 1

    def inc_context_compression(self) -> None:
        self.context_compressions_total += 1

    def inc_tool_parallel_batch(self) -> None:
        self.tool_parallel_batches_total += 1

    def snapshot(self, breaker_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
        avg_latency = round(self.latency_sum_s / self.requests_total, 3) if self.requests_total else 0.0
        return {
            "uptime_s": round(time.time() - self.started_at, 1),
            "requests_total": self.requests_total,
            "degraded_total": self.degraded_total,
            "guardrail_blocked_total": self.guardrail_blocked_total,
            "confirmation_required_total": self.confirmation_required_total,
            "confirmation_executed_total": self.confirmation_executed_total,
            "semantic_cache_hits_total": self.semantic_cache_hits_total,
            "memory_recalls_total": self.memory_recalls_total,
            "context_compressions_total": self.context_compressions_total,
            "tool_parallel_batches_total": self.tool_parallel_batches_total,
            "tokens_total": self.tokens_total,
            "avg_latency_s": avg_latency,
            "route_counts": dict(self.route_counts),
            "guardrail_categories": dict(self.guardrail_categories),
            "llm_circuit_breaker": breaker_snapshot or {},
        }

    def to_prometheus(self, breaker_snapshot: dict[str, Any] | None = None) -> str:
        snap = self.snapshot(breaker_snapshot)
        cb_state = snap["llm_circuit_breaker"].get("state", "CLOSED")
        cb_val = {"CLOSED": 0, "HALF_OPEN": 1, "OPEN": 2}.get(cb_state, 0)
        lines = [
            "# HELP shop_copilot_agent_requests_total Total agent chat requests",
            "# TYPE shop_copilot_agent_requests_total counter",
            f"shop_copilot_agent_requests_total {snap['requests_total']}",
            "# HELP shop_copilot_agent_degraded_total Total requests handled by rule fallback",
            "# TYPE shop_copilot_agent_degraded_total counter",
            f"shop_copilot_agent_degraded_total {snap['degraded_total']}",
            "# HELP shop_copilot_guardrail_blocked_total Total requests blocked by input guardrails",
            "# TYPE shop_copilot_guardrail_blocked_total counter",
            f"shop_copilot_guardrail_blocked_total {snap['guardrail_blocked_total']}",
            "# HELP shop_copilot_confirmation_required_total Total high-risk writes paused for confirmation",
            "# TYPE shop_copilot_confirmation_required_total counter",
            f"shop_copilot_confirmation_required_total {snap['confirmation_required_total']}",
            "# HELP shop_copilot_confirmation_executed_total Total confirmed high-risk writes executed",
            "# TYPE shop_copilot_confirmation_executed_total counter",
            f"shop_copilot_confirmation_executed_total {snap['confirmation_executed_total']}",
            "# HELP shop_copilot_semantic_cache_hits_total Total product QA requests served by semantic cache",
            "# TYPE shop_copilot_semantic_cache_hits_total counter",
            f"shop_copilot_semantic_cache_hits_total {snap['semantic_cache_hits_total']}",
            "# HELP shop_copilot_memory_recalls_total Total turns with long-term memory recall",
            "# TYPE shop_copilot_memory_recalls_total counter",
            f"shop_copilot_memory_recalls_total {snap['memory_recalls_total']}",
            "# HELP shop_copilot_context_compressions_total Total rolling session summary compressions",
            "# TYPE shop_copilot_context_compressions_total counter",
            f"shop_copilot_context_compressions_total {snap['context_compressions_total']}",
            "# HELP shop_copilot_tool_parallel_batches_total Total parallel read-only tool batches executed",
            "# TYPE shop_copilot_tool_parallel_batches_total counter",
            f"shop_copilot_tool_parallel_batches_total {snap['tool_parallel_batches_total']}",
            "# HELP shop_copilot_llm_tokens_total Total LLM tokens consumed",
            "# TYPE shop_copilot_llm_tokens_total counter",
            f"shop_copilot_llm_tokens_total {snap['tokens_total']}",
            "# HELP shop_copilot_agent_latency_seconds_sum Cumulative agent chat latency in seconds",
            "# TYPE shop_copilot_agent_latency_seconds_sum counter",
            f"shop_copilot_agent_latency_seconds_sum {round(self.latency_sum_s, 3)}",
            "# HELP shop_copilot_llm_circuit_breaker_state 0=CLOSED 1=HALF_OPEN 2=OPEN",
            "# TYPE shop_copilot_llm_circuit_breaker_state gauge",
            f"shop_copilot_llm_circuit_breaker_state {cb_val}",
        ]
        for route, count in sorted(snap["route_counts"].items()):
            lines.append(f'shop_copilot_route_requests_total{{route="{route}"}} {count}')
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        self.started_at = time.time()
        self.requests_total = 0
        self.degraded_total = 0
        self.guardrail_blocked_total = 0
        self.confirmation_required_total = 0
        self.confirmation_executed_total = 0
        self.semantic_cache_hits_total = 0
        self.memory_recalls_total = 0
        self.context_compressions_total = 0
        self.tool_parallel_batches_total = 0
        self.tokens_total = 0
        self.latency_sum_s = 0.0
        self.route_counts.clear()
        self.guardrail_categories.clear()


metrics = RuntimeMetrics()
