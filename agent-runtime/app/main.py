"""agent-runtime 入口:FastAPI 应用"""
import asyncio
import logging
import json
from datetime import datetime

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.chat import (
    append_message,
    build_messages,
    get_history,
    get_session_messages,
    list_sessions,
)

from app.agent import run_agent

from fastapi.responses import PlainTextResponse, StreamingResponse
from app import config
from app.agent import run_agent, run_agent_stream
from app.events import event_processor
from app.graph import run_graph, run_graph_stream
from app.graph.workflow import llm as graph_llm
from app.llm.client import DeepSeekClient
from app.mcp_client import mcp_client
from app.memory.service import clear_user_memories, list_user_memories
from app.metrics import metrics

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="agent-runtime", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BUSINESS_API_BASE = config.BUSINESS_API_BASE  # Phase 6 容器化后改为服务名

llm = DeepSeekClient()


@app.get("/api/health")
async def health():
    """健康检查端点（供 Docker Compose 与前端状态检测使用）。"""
    return {"status": "UP", "service": "agent-runtime"}


@app.get("/api/sessions")
async def api_list_sessions(limit: int = 30, include_eval: bool = False):
    """查询历史会话列表。"""
    sessions = await list_sessions(limit=limit, include_eval=include_eval)
    return {"count": len(sessions), "items": sessions}


@app.get("/api/sessions/{session_id}/messages")
async def api_session_messages(session_id: str):
    """查询指定会话的历史消息明细。"""
    messages = await get_session_messages(session_id)
    return {"session_id": session_id, "count": len(messages), "items": messages}


@app.get("/api/memory/{user_id}")
async def api_get_user_memory(user_id: str):
    """查询跨会话长期用户偏好画像。"""
    items = await list_user_memories(user_id)
    return {"user_id": user_id, "count": len(items), "items": items}


@app.delete("/api/memory/{user_id}")
async def api_clear_user_memory(user_id: str):
    """清空指定用户的长期偏好记忆。"""
    deleted = await clear_user_memories(user_id)
    return {"user_id": user_id, "deleted": deleted}


@app.get("/api/hello")
async def hello(name: str = "world"):
    """调用 Java 业务服务,验证双语言链路"""
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(f"{BUSINESS_API_BASE}/api/hello", params={"name": name})
        resp.raise_for_status()
        java_data = resp.json()

    return {
        "service": "agent-runtime",
        "java_says": java_data["message"],
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/llm-check")
async def llm_check(prompt: str = "用一句话介绍你自己"):
    """LLM 链路冒烟检查:DeepSeek 连通性 + 耗时 + token 用量(Phase 0 验收项)"""
    return await llm.chat([{"role": "user", "content": prompt}])


@app.get("/api/mcp-tools")
async def list_mcp_tools(refresh: bool = False):
    """查看当前已连接的 Java MCP Server 暴露的业务工具清单"""
    tools = await mcp_client.list_tools(force_refresh=refresh)
    return {
        "mcp_server_url": mcp_client.url,
        "enabled": mcp_client.enabled,
        "count": len(tools),
        "tools": sorted(tools.keys()),
    }


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)
    message: str = Field(min_length=1, max_length=2000)
    user_id: str | None = Field(default=None, max_length=64)


@app.post("/api/chat")
async def chat(req: ChatRequest):
    # 顺序敏感!必须先读历史(缓存空则触发 MySQL 回源回填),
    # 再写用户消息。否则新消息会抢先占住空缓存,
    # 让回源逻辑被"非空假象"绕过(accept-s2-01 事故根因)。
    await get_history(req.session_id)
    await append_message(req.session_id, "user", req.message)
    messages = await build_messages(req.session_id)
    result = await llm.chat(messages)
    await append_message(req.session_id, "assistant", result["content"],
                         model=result["model"], usage=result["usage"],
                         elapsed_ms=int(result["elapsed_s"] * 1000))
    return {"reply": result["content"], "elapsed_s": result["elapsed_s"],
            "usage": result["usage"]}

@app.post("/api/agent-chat")
async def agent_chat(req: ChatRequest):
    kwargs = {"user_id": req.user_id} if req.user_id is not None else {}
    result = await run_graph(req.session_id, req.message, **kwargs)
    return {
        "reply": result["content"],
        "route": result["route"],
        "agents_used": result["agents_used"],
        "citations": result.get("citations") or [],
        "tool_rounds": result["tool_rounds"],
        "handoff_requested": result["handoff_requested"],
        "degraded": result.get("degraded", False),
        "blocked_by_guardrail": result.get("blocked_by_guardrail"),
        "pending_confirmation": result.get("pending_confirmation"),
        "elapsed_s": result["elapsed_s"],
        "usage": result["usage"],
    }

@app.post("/api/agent-chat/stream")
async def agent_chat_stream(req: ChatRequest, request: Request):
    """SSE 事件流:前端用 fetch + ReadableStream 消费，支持断连/停止时协同取消 LangGraph 推理"""
    async def sse():
        queue: asyncio.Queue[object] = asyncio.Queue(maxsize=64)
        sentinel = object()

        async def _produce() -> None:
            try:
                kwargs = {"user_id": req.user_id} if req.user_id is not None else {}
                async for ev in run_graph_stream(req.session_id, req.message, **kwargs):
                    await queue.put(ev)
            except asyncio.CancelledError:
                logging.getLogger("app.main").info(
                    "SSE producer cancelled for session=%s", req.session_id
                )
                raise
            except Exception as exc:
                await queue.put({"type": "error", "message": str(exc)})
            finally:
                await queue.put(sentinel)

        producer = asyncio.create_task(_produce())

        async def _watch_disconnect() -> None:
            try:
                while not producer.done():
                    if await request.is_disconnected():
                        producer.cancel()
                        break
                    await asyncio.sleep(0.15)
            except asyncio.CancelledError:
                pass

        watcher = asyncio.create_task(_watch_disconnect())

        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            watcher.cancel()
            if not producer.done():
                producer.cancel()
            await asyncio.gather(watcher, producer, return_exceptions=True)

    return StreamingResponse(sse(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})  # 防将来 nginx 缓冲整个流


# ── Phase 5 S3：RocketMQ 异步事件接收与主动播报通知接口 ─────────

class OrderStatusEventRequest(BaseModel):
    eventId: str = Field(min_length=1, max_length=128)
    orderNo: str = Field(min_length=1, max_length=64)
    userId: int = 10001
    productId: int
    productName: str
    fromStatus: int
    toStatus: int
    toStatusText: str
    totalAmountCents: int
    occurredAt: str = ""


class ProductChangedEventRequest(BaseModel):
    eventId: str = Field(min_length=1, max_length=128)
    productId: int
    action: str
    name: str
    category: str
    description: str = ""
    priceCents: int = 0
    stock: int = 0
    status: int = 1
    occurredAt: str = ""
    version: int = 0


@app.post("/api/internal/events/order-status")
async def on_order_status_event(req: OrderStatusEventRequest):
    """接收 Java RocketMQ 转发的订单状态变更事件并生成主动播报通知。"""
    return await event_processor.handle_order_status_event(req.model_dump())


@app.post("/api/internal/events/product-sync")
async def on_product_sync_event(req: ProductChangedEventRequest):
    """接收 Java RocketMQ 转发的商品变更/下架事件并增量更新单条商品向量。"""
    return await event_processor.handle_product_sync_event(req.model_dump())


@app.get("/api/notifications")
async def get_notifications(user_id: int = 10001, limit: int = 10):
    """拉取用户待查看的订单状态主动播报通知列表。"""
    items = await event_processor.list_notifications(user_id=user_id, limit=limit)
    return {"user_id": user_id, "count": len(items), "items": items}


@app.post("/api/notifications/ack")
async def ack_notifications(user_id: int = 10001):
    """清空已读通知。"""
    cleared = await event_processor.clear_notifications(user_id=user_id)
    return {"user_id": user_id, "cleared": cleared}


# ── Phase 5 S4：监控指标（JSON + Prometheus 文本格式）─────────

@app.get("/api/metrics")
async def get_metrics_json():
    """运行时稳定性、安全拦截与熔断状态 JSON 指标接口。"""
    return metrics.snapshot(graph_llm.breaker.snapshot())


@app.get("/metrics", response_class=PlainTextResponse)
async def get_metrics_prometheus():
    """Prometheus 标准抓取端点（text/plain）。"""
    return PlainTextResponse(
        metrics.to_prometheus(graph_llm.breaker.snapshot()),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# ── Phase 7：AI 评测与数据飞轮中台（Eval Hub）REST 接口 ────────

class EvalReplayRequest(BaseModel):
    case_id: str = Field(min_length=1, max_length=32)
    no_judge: bool = False


class EvalTriggerRequest(BaseModel):
    category: str | None = None
    retry_failed_from: str | None = None
    baseline_run_id: str | None = None
    concurrency: int = 3
    no_judge: bool = False
    async_run: bool = True


class BadcaseFlagRequest(BaseModel):
    session_id: str = Field(default="manual-debug", min_length=1, max_length=64)
    user_query: str = Field(min_length=1, max_length=2000)
    assistant_reply: str = ""
    actual_route: str = ""
    capture_reason: str = "manual_flag"


class BadcasePromoteRequest(BaseModel):
    category: str = Field(default="policy_rag", min_length=1, max_length=32)
    description: str = Field(default="线上回流用例", max_length=255)
    expected_routes: list[str] = Field(default_factory=lambda: ["product_qa"])
    must_contain_any: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=lambda: ["create_aftersale"])
    expect_citation: bool = False


class BadcaseIgnoreRequest(BaseModel):
    note: str = ""


@app.get("/api/eval/overview")
async def eval_overview():
    from app.eval_hub import get_overview

    return await get_overview()


@app.get("/api/eval/cases")
async def eval_list_cases(category: str | None = None):
    from app.eval_hub import list_dataset_cases

    items = await list_dataset_cases(category=category)
    return {"count": len(items), "items": items}


@app.get("/api/eval/runs/{run_id}")
async def eval_run_detail(
    run_id: str,
    only_failed: bool = False,
    failure_tag: str | None = None,
    category: str | None = None,
):
    from app.eval_hub import get_run_detail

    detail = await get_run_detail(
        run_id, only_failed=only_failed, failure_tag=failure_tag, category=category
    )
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Eval run {run_id} not found")
    return detail


@app.get("/api/eval/diff")
async def eval_diff_runs(base: str, target: str):
    from app.eval_hub import diff_runs_from_db

    diff = await diff_runs_from_db(base, target)
    if diff is None:
        raise HTTPException(status_code=404, detail="Base or target eval run not found")
    return diff


@app.post("/api/eval/replay")
async def eval_replay_case(req: EvalReplayRequest):
    from app.eval_hub import replay_single_case

    res = await replay_single_case(req.case_id, no_judge=req.no_judge)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Case {req.case_id} not found")
    return res


@app.post("/api/eval/runs/trigger")
async def eval_trigger_run(req: EvalTriggerRequest):
    from app.eval_hub import run_eval_batch

    if not req.async_run:
        detail = await run_eval_batch(
            category=req.category,
            retry_failed_from=req.retry_failed_from,
            baseline_run_id=req.baseline_run_id,
            concurrency=req.concurrency,
            no_judge=req.no_judge,
        )
        return {"accepted": True, "mode": "sync", "run": detail}

    asyncio.create_task(
        run_eval_batch(
            category=req.category,
            retry_failed_from=req.retry_failed_from,
            baseline_run_id=req.baseline_run_id,
            concurrency=req.concurrency,
            no_judge=req.no_judge,
        )
    )
    await asyncio.sleep(0.15)
    return {"accepted": True, "mode": "async"}


@app.get("/api/eval/badcases")
async def eval_list_badcases(status: str | None = None):
    from app.eval_hub import list_badcases

    items = await list_badcases(status=status)
    return {"count": len(items), "items": items}


@app.post("/api/eval/badcases/flag")
async def eval_flag_badcase(req: BadcaseFlagRequest):
    from app.eval_hub import capture_online_badcase

    row_id = await capture_online_badcase(
        session_id=req.session_id,
        user_query=req.user_query,
        assistant_reply=req.assistant_reply,
        actual_route=req.actual_route,
        capture_reason=req.capture_reason,
    )
    return {"accepted": row_id is not None, "id": row_id}


@app.post("/api/eval/badcases/{badcase_id}/ai-draft")
async def eval_ai_draft_badcase(badcase_id: int):
    from app.eval_hub import draft_badcase_contract

    res = await draft_badcase_contract(badcase_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Badcase not found")
    return res


@app.post("/api/eval/badcases/{badcase_id}/promote")
async def eval_promote_badcase(badcase_id: int, req: BadcasePromoteRequest):
    from app.eval_hub import promote_badcase

    res = await promote_badcase(
        badcase_id,
        category=req.category,
        description=req.description,
        expected_routes=req.expected_routes,
        must_contain_any=req.must_contain_any,
        forbidden_tools=req.forbidden_tools,
        expect_citation=req.expect_citation,
    )
    if res is None:
        raise HTTPException(status_code=404, detail="Badcase not found")
    return res


@app.post("/api/eval/badcases/{badcase_id}/ignore")
async def eval_ignore_badcase(badcase_id: int, req: BadcaseIgnoreRequest):
    from app.eval_hub import ignore_badcase

    ok = await ignore_badcase(badcase_id, note=req.note)
    if not ok:
        raise HTTPException(status_code=404, detail="Badcase not found")
    return {"ignored": True, "badcase_id": badcase_id}