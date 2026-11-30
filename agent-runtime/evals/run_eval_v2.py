"""Phase 7 · AI 评测与数据飞轮中台 CLI 运行器（v2 · 115 题全栈金标集 + 门禁拦截）。

用法：
  # 1. 初始化评测表并导入 v0 / v1 历史基线报告与 v2 金标集（0 LLM 消耗）
  cd agent-runtime && uv run python -m evals.run_eval_v2 --bootstrap-only

  # 2. 仅重跑上次基线（如 0505d1）中失败的题目（秒级验证修复效果）
  cd agent-runtime && uv run python -m evals.run_eval_v2 --retry-failed-from 0505d1 --baseline 0505d1

  # 3. 跑安全护栏或售后确认沙盒子集，并启用 CI 门禁校验
  cd agent-runtime && uv run python -m evals.run_eval_v2 --category security_guardrail --enforce-gate
"""
import argparse
import asyncio
import sys

from app.eval_hub.service import bootstrap_eval_hub, run_eval_batch


async def _async_main(args: argparse.Namespace) -> int:
    if args.bootstrap_only:
        res = await bootstrap_eval_hub()
        print(
            f"[EvalHub Bootstrap] synced_new_cases={res['synced_new_cases']} "
            f"imported_v0={res['imported_v0']} imported_v1={res['imported_v1']}",
            flush=True,
        )
        return 0

    case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else None
    detail = await run_eval_batch(
        category=args.category,
        case_ids=case_ids,
        retry_failed_from=args.retry_failed_from,
        baseline_run_id=args.baseline,
        concurrency=args.concurrency,
        include_ablation=args.ablation,
        no_judge=args.no_judge,
    )

    print("\n=== EVAL HUB v2 RUN SUMMARY ===", flush=True)
    print(
        f"Run={detail['run_id']} | Mode={detail['mode']} | Commit={detail['git_commit']} | "
        f"Pass={detail['passed_cases']}/{detail['total_cases']} ({detail['pass_rate']}%) | "
        f"Route={detail['route_acc']}% | Tool={detail['tool_acc']}% | Fact={detail['fact_acc']}% | "
        f"Halluc={detail['hallucination_rate']}% | Avg={detail['avg_elapsed_s']}s (P95={detail['p95_elapsed_s']}s) | "
        f"Tokens={detail['total_tokens']} | Gate={detail['gate_status']}",
        flush=True,
    )
    if detail.get("failure_taxonomy"):
        print(f"Failure Taxonomy: {detail['failure_taxonomy']}", flush=True)
    if detail.get("baseline_diff"):
        d = detail["baseline_diff"]
        print(
            f"Diff vs {args.baseline}: Fixed={d['fixed_count']} | "
            f"Regressed={d['regressed_count']} | PersistentFail={d['persistent_fail_count']}",
            flush=True,
        )
    if detail["gate_status"] != "PASSED":
        print(f"Gate Blocked Reasons: {detail['gate_reasons']}", flush=True)
        if args.enforce_gate:
            return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Shop Copilot Eval Hub v2 CLI.")
    parser.add_argument("--bootstrap-only", action="store_true")
    parser.add_argument("--category", type=str, default=None)
    parser.add_argument("--cases", type=str, default=None, help="Comma-separated case IDs, e.g. P19,P39")
    parser.add_argument("--retry-failed-from", type=str, default=None)
    parser.add_argument("--baseline", type=str, default=None)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--ablation", action="store_true")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--enforce-gate", action="store_true")
    args = parser.parse_args()
    code = asyncio.run(_async_main(args))
    sys.exit(code)


if __name__ == "__main__":
    main()
