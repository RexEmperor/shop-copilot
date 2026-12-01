"""双层记忆服务：短期会话滚动摘要 + 跨会话长期用户偏好画像。

设计约束：
1. 短期摘要以消息条数游标 summarized_count 增量推进，兼容 chat.py 的 Redis List 缓存；
2. 长期画像按角色隔离注入（guide 注入画像+摘要；order_aftersale/product_qa 仅摘要，保护语义缓存）；
3. eval-* 会话严格隔离，不读写长期记忆；
4. 后台压缩与抽取使用独立 CircuitBreaker 的 DeepSeekClient，超时/失败静默降级，绝不污染主链路熔断器。
"""
import asyncio
import json
import logging
import re
from typing import Any

from sqlalchemy import delete, select

from app import config
from app.chat import get_history, redis
from app.db import SessionMemorySummary, UserLongTermMemory, async_session
from app.llm.client import DeepSeekClient
from app.llm.resilience import CircuitBreaker
from app.metrics import metrics

logger = logging.getLogger("app.memory")

_PREF_SIGNAL_RE = re.compile(
    r"(预算|以内|左右|不超过|送长辈|送父母|送爸妈|送女友|送男友|送朋友|送同事|喜欢|偏好|习惯|不要|别推荐|不考虑|过敏|尺码|型号|佩戴)"
)
_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)

_MEMORY_KEY_LABELS = {
    "budget_pref": "预算偏好",
    "recipient_profile": "送礼/使用人群",
    "category_interest": "关注品类",
    "avoidance": "明确排斥项",
    "device_model": "常用设备/型号",
    "style_pref": "风格/材质偏好",
}

_bg_llm: DeepSeekClient | None = None


def _get_bg_llm() -> DeepSeekClient | None:
    """后台记忆任务专用 LLM 客户端（独立熔断器，不与在线主链路共享故障计数）。"""
    global _bg_llm
    if _bg_llm is None:
        try:
            _bg_llm = DeepSeekClient(
                timeout=15.0,
                max_retries=1,
                breaker=CircuitBreaker(failure_threshold=5, recovery_timeout_s=60.0),
                max_concurrency=4,
            )
        except KeyError:
            return None
    return _bg_llm


def _summary_cache_key(session_id: str) -> str:
    return f"chat:summary:{session_id}"


def is_isolated_eval_session(session_id: str) -> bool:
    """自动化评测会话隔离：不读写长期记忆，确保评测集结果完全可复现。"""
    return bool(session_id and session_id.startswith("eval-"))


def compute_history_window(
    full_history: list[dict],
    summarized_count: int,
    *,
    recent_min: int | None = None,
    max_fallback: int | None = None,
) -> list[dict]:
    """按 summarized_count 游标切分未压缩的近期消息，保证至少保留 recent_min 条原文。"""
    if not full_history:
        return []
    min_keep = recent_min if recent_min is not None else config.MEMORY_RECENT_RAW_MSGS
    fallback_limit = max_fallback if max_fallback is not None else config.HISTORY_MAX_MESSAGES

    if summarized_count > 0 and len(full_history) > summarized_count:
        tail = full_history[summarized_count:]
        if len(tail) < min_keep and len(full_history) >= min_keep:
            return list(full_history[-min_keep:])
        return list(tail[-fallback_limit:])
    return list(full_history[-fallback_limit:])


async def _load_session_summary(session_id: str) -> tuple[str, int]:
    """优先从 Redis 读取短期摘要与游标，未命中回源 MySQL 并回填 Redis。"""
    try:
        cached = await redis.get(_summary_cache_key(session_id))
        if cached:
            payload = json.loads(cached)
            return str(payload.get("summary_text") or ""), int(payload.get("summarized_count") or 0)
    except Exception:
        pass

    try:
        async with async_session() as db:
            row = await db.get(SessionMemorySummary, session_id)
            if row is None:
                return "", 0
            summary_text = row.summary_text or ""
            summarized_count = int(row.summarized_count or 0)
        try:
            await redis.set(
                _summary_cache_key(session_id),
                json.dumps(
                    {"summary_text": summary_text, "summarized_count": summarized_count},
                    ensure_ascii=False,
                ),
                ex=config.MEMORY_SUMMARY_TTL_S,
            )
        except Exception:
            pass
        return summary_text, summarized_count
    except Exception:
        return "", 0


async def list_user_memories(user_id: str, limit: int | None = None) -> list[dict]:
    """查询用户长期偏好画像列表（按最近更新时间倒序）。"""
    if not user_id:
        return []
    k = limit or config.MEMORY_MAX_USER_PREFS
    try:
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(UserLongTermMemory)
                    .where(UserLongTermMemory.user_id == user_id)
                    .order_by(UserLongTermMemory.updated_at.desc(), UserLongTermMemory.id.desc())
                    .limit(k)
                )
            ).scalars().all()
        return [
            {
                "key": r.memory_key,
                "label": _MEMORY_KEY_LABELS.get(r.memory_key, r.memory_key),
                "value": r.memory_value,
                "confidence": round(float(r.confidence), 2),
                "source_session_id": r.source_session_id,
                "updated_at": r.updated_at.isoformat() if r.updated_at else "",
            }
            for r in rows
        ]
    except Exception as exc:
        logger.debug("list_user_memories skipped/failed: %r", exc)
        return []


async def clear_user_memories(user_id: str) -> int:
    """清空指定用户的全部长期偏好记忆，返回删除条数。"""
    if not user_id:
        return 0
    try:
        async with async_session() as db:
            res = await db.execute(
                delete(UserLongTermMemory).where(UserLongTermMemory.user_id == user_id)
            )
            await db.commit()
            return int(res.rowcount or 0)
    except Exception as exc:
        logger.warning("clear_user_memories failed for user=%s: %r", user_id, exc)
        return 0


async def load_memory_context(
    session_id: str,
    user_id: str | None,
    full_history: list[dict],
) -> dict[str, Any]:
    """在图执行前装配记忆上下文（短期摘要窗口 + 长期用户偏好）。"""
    if not config.MEMORY_ENABLED:
        return {
            "history_window": list(full_history[-config.HISTORY_MAX_MESSAGES:]),
            "session_summary": "",
            "summarized_count": 0,
            "user_memories": [],
        }

    summary_text, summarized_count = await _load_session_summary(session_id)
    history_window = compute_history_window(full_history, summarized_count)

    user_memories: list[dict] = []
    if user_id and not is_isolated_eval_session(session_id):
        user_memories = await list_user_memories(user_id, limit=config.MEMORY_MAX_USER_PREFS)
        if user_memories:
            metrics.inc_memory_recall(len(user_memories))

    return {
        "history_window": history_window,
        "session_summary": summary_text,
        "summarized_count": summarized_count,
        "user_memories": user_memories,
    }


def format_memory_block_for_role(role: str, memory_ctx: dict[str, Any] | None) -> str:
    """按专家角色隔离格式化记忆上下文，防止污染 router 分类与 product_qa 语义缓存。"""
    if not memory_ctx:
        return ""

    session_summary = str(memory_ctx.get("session_summary") or "").strip()
    user_memories = memory_ctx.get("user_memories") or []

    if role == "router":
        if not session_summary:
            return ""
        return f"【前情摘要】{session_summary[:240]}"

    parts: list[str] = []
    if role == "guide" and user_memories:
        lines = [
            f"- {m.get('label') or m.get('key')}: {m.get('value')}"
            for m in user_memories
            if m.get("value")
        ]
        if lines:
            parts.append(
                "【用户历史购物偏好】（当用户本轮未重新说明预算、人群、设备或排斥项时，请主动沿用并说明你已结合这些已知偏好来推荐；"
                "若用户本轮明确提出新预算或相反要求，则以本轮最新要求为准）：\n"
                + "\n".join(lines)
            )

    if role in {"guide", "order_aftersale", "product_qa"} and session_summary:
        parts.append(f"【本轮对话前情摘要】（早期对话已压缩保留）：\n{session_summary}")

    return "\n\n".join(parts)


def should_extract_preferences(route: str, user_message: str, session_id: str) -> bool:
    """前置规则预筛：避免对闲聊、纯规则问答或评测会话浪费后台抽取 Token。"""
    if not config.MEMORY_ENABLED or is_isolated_eval_session(session_id):
        return False
    if route in {"chitchat", "handoff", "fallback", "confirmation"}:
        return False
    text = (user_message or "").strip()
    if len(text) < 4:
        return False
    return route == "guide" or bool(_PREF_SIGNAL_RE.search(text))


def parse_extracted_memories(raw_text: str | None) -> list[dict]:
    """容错解析 LLM 抽取的长期偏好 JSON 数组。"""
    if not raw_text:
        return []
    match = _JSON_ARRAY_RE.search(raw_text.strip())
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []

    cleaned: list[dict] = []
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()[:64]
        val = str(item.get("value") or "").strip()[:512]
        if not key or not val:
            continue
        try:
            conf = max(0.1, min(1.0, float(item.get("confidence", 0.8))))
        except (TypeError, ValueError):
            conf = 0.8
        cleaned.append({"key": key, "value": val, "confidence": conf})
    return cleaned


async def maybe_compress_session(
    session_id: str,
    full_history: list[dict] | None = None,
    *,
    llm_client: DeepSeekClient | None = None,
    max_summary_chars: int | None = None,
) -> bool:
    """当未压缩消息达到步长阈值时，增量合并为结构化短期摘要并推进 summarized_count。"""
    if not config.MEMORY_ENABLED:
        return False

    history = full_history if full_history is not None else await get_history(session_id)
    if len(history) < config.MEMORY_SUMMARY_TRIGGER_MSGS:
        return False

    prev_summary, prev_count = await _load_session_summary(session_id)
    target_until = len(history) - config.MEMORY_RECENT_RAW_MSGS
    if (target_until - prev_count) < config.MEMORY_SUMMARY_STEP_MSGS:
        return False

    slice_msgs = history[prev_count:target_until]
    if not slice_msgs:
        return False

    client = llm_client or _get_bg_llm()
    if client is None:
        return False

    summary_limit = max_summary_chars or config.MEMORY_SUMMARY_MAX_CHARS
    dialogue_text = "\n".join(
        f"{m.get('role', 'user')}: {(m.get('content') or '')[:300]}"
        for m in slice_msgs
    )
    prompt = (
        f"你是对话上下文压缩助手。请把【已有前情摘要】和【新增对话片段】合并成一段不超过 {summary_limit} 字的紧凑摘要，"
        "务必保留用户的核心购物约束（预算、使用人群、排斥条件）、已推荐或讨论过的商品名、以及提及的订单号/售后单号；"
        "不要寒暄，直接输出摘要文本。\n\n"
        f"【已有前情摘要】\n{prev_summary or '无'}\n\n"
        f"【新增对话片段】\n{dialogue_text}"
    )

    try:
        res = await client.chat([{"role": "user", "content": prompt}], tools=None)
        new_summary = (res.get("content") or "").strip()[:1500]
        if not new_summary:
            return False
    except Exception as exc:
        logger.debug("maybe_compress_session LLM skipped/failed: %r", exc)
        return False

    try:
        async with async_session() as db:
            row = await db.get(SessionMemorySummary, session_id)
            if row is None:
                db.add(
                    SessionMemorySummary(
                        session_id=session_id,
                        summary_text=new_summary,
                        summarized_count=target_until,
                    )
                )
            else:
                row.summary_text = new_summary
                row.summarized_count = target_until
            await db.commit()
        try:
            await redis.set(
                _summary_cache_key(session_id),
                json.dumps(
                    {"summary_text": new_summary, "summarized_count": target_until},
                    ensure_ascii=False,
                ),
                ex=config.MEMORY_SUMMARY_TTL_S,
            )
        except Exception:
            pass
        metrics.inc_context_compression()
        return True
    except Exception as exc:
        logger.warning("maybe_compress_session DB persist failed: %r", exc)
        return False


async def extract_and_upsert_user_memories(
    session_id: str,
    user_id: str | None,
    user_message: str,
    assistant_reply: str,
    *,
    route: str = "guide",
    llm_client: DeepSeekClient | None = None,
) -> int:
    """从本轮导购对话中抽取跨会话长期偏好并按 (user_id, memory_key) 覆盖更新。"""
    if not user_id or not should_extract_preferences(route, user_message, session_id):
        return 0

    client = llm_client or _get_bg_llm()
    if client is None:
        return 0

    prompt = (
        "从以下用户发言中抽取**跨会话依然有效**的长期购物偏好（如预算区间、送礼对象/人群、关注品类、明确排斥项、常用设备型号、风格偏好）。\n"
        "严格要求：\n"
        "1. 仅输出 JSON 数组，格式为 [{\"key\": \"...\", \"value\": \"...\", \"confidence\": 0.9}]；若无明确偏好直接输出 []。\n"
        "2. key 优先使用: budget_pref, recipient_profile, category_interest, avoidance, device_model, style_pref。\n"
        "3. 不要抽取一次性订单号、寒暄或臆测信息。\n\n"
        f"用户发言：{user_message[:600]}\n助手回复参考：{assistant_reply[:300]}"
    )

    try:
        res = await client.chat([{"role": "user", "content": prompt}], tools=None)
        items = parse_extracted_memories(res.get("content"))
    except Exception as exc:
        logger.debug("extract_and_upsert_user_memories LLM skipped/failed: %r", exc)
        return 0

    if not items:
        return 0

    upserted = 0
    try:
        async with async_session() as db:
            for item in items:
                existing = (
                    await db.execute(
                        select(UserLongTermMemory).where(
                            UserLongTermMemory.user_id == user_id,
                            UserLongTermMemory.memory_key == item["key"],
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        UserLongTermMemory(
                            user_id=user_id,
                            memory_key=item["key"],
                            memory_value=item["value"],
                            confidence=item["confidence"],
                            source_session_id=session_id,
                        )
                    )
                else:
                    existing.memory_value = item["value"]
                    existing.confidence = item["confidence"]
                    existing.source_session_id = session_id
                upserted += 1
            await db.commit()
        return upserted
    except Exception as exc:
        logger.warning("extract_and_upsert_user_memories DB upsert failed: %r", exc)
        return 0


def schedule_post_turn_memory_tasks(
    *,
    session_id: str,
    user_id: str | None,
    user_message: str,
    assistant_reply: str,
    route: str,
) -> None:
    """非阻塞调度后台记忆压缩与偏好抽取，绝不影响主响应延迟。"""
    if not config.MEMORY_ENABLED:
        return
    try:
        asyncio.create_task(maybe_compress_session(session_id))
        if user_id and should_extract_preferences(route, user_message, session_id):
            asyncio.create_task(
                extract_and_upsert_user_memories(
                    session_id, user_id, user_message, assistant_reply, route=route
                )
            )
    except RuntimeError:
        pass
