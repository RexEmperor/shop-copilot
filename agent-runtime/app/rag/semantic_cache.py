"""Phase 7 语义缓存层（Semantic Cache）：基于 bge-m3 + pgvector（带内存兜底）缓存高频无状态规则问答。

设计边界：
1. 仅用于无状态规则问答（product_qa 单域且无上下文指代），绝不缓存订单/售后/实时库存等个性化或有副作用的请求。
2. 默认余弦相似度阈值 0.94（宁可漏命中走大模型，也绝不张冠李戴）。
3. 知识库 ingest 更新或显式失效时递增/清空缓存，保证规则变更后秒级生效。
"""
from contextlib import asynccontextmanager
import json
import logging
import math
import re
import time
from typing import Any

from pgvector import Vector
from pgvector.psycopg import register_vector_async
import psycopg
from psycopg.rows import dict_row

from app import config
from app.rag.embedder import OllamaEmbedder

logger = logging.getLogger("rag.semantic_cache")

_CONTEXT_REF_RE = re.compile(
    r"(刚才|刚刚|上面|上一个|上一条|那款|这款|那个|这个|它|它们|还有吗|还有呢|多少钱|有货吗)"
)
_CN_UNIT_NUM_RE = re.compile(r"(三十|十五|[一二三四五六七八九十两])(?=(?:天|日|小时|元|块|折|次|件|个月|年))")
_CN_NUM_MAP = {
    "一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
    "十五": "15", "三十": "30",
}
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_EXCEED_BOUNDARY_RE = re.compile(r"(超过|超出|大于|高于|多于|以上|以外|过了)")
_WITHIN_BOUNDARY_RE = re.compile(r"(以内|不超过|不到|低于|少于|以下|未满|(?<!以)内)")
_NEGATION_RE = re.compile(r"(不支持|不能|不可|不可以|不包|不算|不是|没有|禁止)")


def _normalize_query_numbers(text: str) -> list[str]:
    normalized = _CN_UNIT_NUM_RE.sub(lambda m: _CN_NUM_MAP.get(m.group(1), m.group(1)), text or "")
    return _NUMBER_RE.findall(normalized)


def _extract_boundary_tags(text: str) -> tuple[str, ...]:
    tags: set[str] = set()
    if _EXCEED_BOUNDARY_RE.search(text):
        tags.add("exceed")
    if _WITHIN_BOUNDARY_RE.search(text):
        tags.add("within")
    return tuple(sorted(tags))


def _extract_negation_tags(text: str) -> tuple[str, ...]:
    return tuple(sorted(set(_NEGATION_RE.findall(text or ""))))


def is_semantically_equivalent_candidate(query: str, cached_query: str) -> bool:
    """二次符号校验：拦截余弦相似度极高但核心数字、边界方向或否定极性相反的缓存错命中。"""
    if _normalize_query_numbers(query) != _normalize_query_numbers(cached_query):
        return False
    if _extract_boundary_tags(query) != _extract_boundary_tags(cached_query):
        return False
    if _extract_negation_tags(query) != _extract_negation_tags(cached_query):
        return False
    return True


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class SemanticCache:
    """双模语义缓存：优先使用 PostgreSQL pgvector HNSW，不可用时自动退化为进程内向量检索。"""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        embedder: OllamaEmbedder | None = None,
        threshold: float | None = None,
        ttl_seconds: float | None = None,
        enabled: bool | None = None,
    ):
        self.dsn = config.RAG_DATABASE_URL if dsn is None else dsn
        self.embedder = embedder or OllamaEmbedder()
        self.threshold = (
            config.SEMANTIC_CACHE_THRESHOLD if threshold is None else float(threshold)
        )
        self.ttl_seconds = (
            config.SEMANTIC_CACHE_TTL_S if ttl_seconds is None else float(ttl_seconds)
        )
        self.enabled = config.SEMANTIC_CACHE_ENABLED if enabled is None else bool(enabled)
        self._schema_ready = False
        self._kb_version = "v1"
        # 进程内兜底缓存
        self._mem_entries: list[dict[str, Any]] = []

    @staticmethod
    def is_cacheable_query(query: str) -> bool:
        """过滤带上下文指代的多轮追问，仅允许独立无状态规则问答走语义缓存。"""
        text = (query or "").strip()
        if len(text) < 4:
            return False
        return not bool(_CONTEXT_REF_RE.search(text))

    @asynccontextmanager
    async def _connect(self):
        conn = await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row)
        try:
            await register_vector_async(conn)
            yield conn
        finally:
            await conn.close()

    async def _ensure_schema(self) -> bool:
        if self._schema_ready:
            return True
        if not self.dsn:
            return False
        try:
            async with self._connect() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS semantic_cache (
                            id BIGSERIAL PRIMARY KEY,
                            kb_version VARCHAR(32) NOT NULL DEFAULT 'v1',
                            query_text TEXT NOT NULL,
                            query_embedding vector(1024) NOT NULL,
                            answer_text TEXT NOT NULL,
                            citations JSONB NOT NULL DEFAULT '[]'::jsonb,
                            hit_count INT NOT NULL DEFAULT 0,
                            expires_at TIMESTAMPTZ NOT NULL,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        );
                        """
                    )
                    await cur.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_semantic_cache_hnsw
                        ON semantic_cache USING hnsw (query_embedding vector_cosine_ops);
                        """
                    )
                await conn.commit()
            self._schema_ready = True
            return True
        except Exception as exc:
            logger.warning("Semantic cache schema init skipped, using memory fallback: %r", exc)
            return False

    async def lookup(self, query: str) -> dict[str, Any] | None:
        if not self.enabled or not self.is_cacheable_query(query):
            return None

        try:
            q_vec = await self.embedder.embed_query(query)
        except Exception as exc:
            logger.warning("Semantic cache embed_query failed, bypassing cache: %r", exc)
            return None

        # 1) 优先查 pgvector
        if await self._ensure_schema():
            try:
                vec = Vector(q_vec)
                async with self._connect() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            """
                            SELECT id, query_text, answer_text, citations,
                                   1.0 - (query_embedding <=> %s) AS similarity
                            FROM semantic_cache
                            WHERE kb_version = %s AND expires_at > NOW()
                            ORDER BY query_embedding <=> %s ASC
                            LIMIT 3
                            """,
                            (vec, self._kb_version, vec),
                        )
                        rows = await cur.fetchall()
                        for row in rows:
                            if float(row["similarity"]) < self.threshold:
                                break
                            if not is_semantically_equivalent_candidate(query, row["query_text"]):
                                continue
                            await cur.execute(
                                "UPDATE semantic_cache SET hit_count = hit_count + 1 WHERE id = %s",
                                (row["id"],),
                            )
                            await conn.commit()
                            return {
                                "answer": row["answer_text"],
                                "citations": row["citations"] or [],
                                "similarity": round(float(row["similarity"]), 4),
                                "matched_query": row["query_text"],
                            }
                        return None
            except Exception as exc:
                logger.warning("Semantic cache PG lookup failed, fallback to memory: %r", exc)

        # 2) 进程内向量兜底检索
        now = time.monotonic()
        best: tuple[float, dict[str, Any]] | None = None
        alive: list[dict[str, Any]] = []
        for entry in self._mem_entries:
            if entry["expires_at"] <= now:
                continue
            alive.append(entry)
            if entry["kb_version"] != self._kb_version:
                continue
            sim = _cosine_similarity(q_vec, entry["embedding"])
            if (
                sim >= self.threshold
                and is_semantically_equivalent_candidate(query, entry["query"])
                and (best is None or sim > best[0])
            ):
                best = (sim, entry)
        self._mem_entries = alive
        if best is None:
            return None
        sim, entry = best
        return {
            "answer": entry["answer"],
            "citations": list(entry["citations"]),
            "similarity": round(sim, 4),
            "matched_query": entry["query"],
        }

    async def store(self, query: str, answer: str, citations: list[dict[str, Any]]) -> None:
        if not self.enabled or not self.is_cacheable_query(query):
            return
        if not answer or not answer.strip() or not citations:
            return

        try:
            q_vec = await self.embedder.embed_query(query)
        except Exception as exc:
            logger.warning("Semantic cache store embed failed: %r", exc)
            return

        if await self._ensure_schema():
            try:
                vec = Vector(q_vec)
                async with self._connect() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            """
                            INSERT INTO semantic_cache (
                                kb_version, query_text, query_embedding,
                                answer_text, citations, expires_at
                            )
                            VALUES (%s, %s, %s, %s, %s::jsonb, NOW() + (%s * INTERVAL '1 second'))
                            """,
                            (
                                self._kb_version,
                                query.strip(),
                                vec,
                                answer,
                                json.dumps(citations, ensure_ascii=False),
                                int(self.ttl_seconds),
                            ),
                        )
                    await conn.commit()
                return
            except Exception as exc:
                logger.warning("Semantic cache PG store failed, fallback to memory: %r", exc)

        self._mem_entries.append({
            "expires_at": time.monotonic() + self.ttl_seconds,
            "kb_version": self._kb_version,
            "query": query.strip(),
            "embedding": q_vec,
            "answer": answer,
            "citations": list(citations),
        })

    async def invalidate(self) -> None:
        """知识库更新时清空语义缓存，防止返回过期规则。"""
        self._mem_entries.clear()
        if await self._ensure_schema():
            try:
                async with self._connect() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("DELETE FROM semantic_cache")
                    await conn.commit()
            except Exception as exc:
                logger.warning("Semantic cache PG invalidate failed: %r", exc)

    def clear_memory(self) -> None:
        self._mem_entries.clear()


semantic_cache = SemanticCache()
