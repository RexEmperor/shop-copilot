"""MySQL 持久层:chat_* 与 eval_* 表的 ORM 模型(唯一事实来源)"""
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app import config

engine = create_async_engine(config.DATABASE_URL, pool_pre_ping=True, pool_size=5)
async_session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class ChatSession(Base):
    __tablename__ = "chat_session"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)   # 即 session_id
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ChatMessage(Base):
    __tablename__ = "chat_message"
    __table_args__ = (
        Index("idx_session", "session_id", "id"),   # 复合索引:WHERE session_id + ORDER BY id 一次搞定
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), ForeignKey("chat_session.id"))
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(64))          # assistant 消息记录用的模型
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class EvalDatasetCase(Base):
    """版本化金标评测集用例表（支持内置导入与线上 Badcase 转正）。"""

    __tablename__ = "eval_dataset_case"
    __table_args__ = (
        UniqueConstraint("dataset_version", "case_id", name="uq_eval_dataset_case"),
        Index("idx_eval_case_ver_cat", "dataset_version", "category"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dataset_version: Mapped[str] = mapped_column(String(16), default="v2")
    case_id: Mapped[str] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(255), default="")
    query: Mapped[str] = mapped_column(Text)
    contract_json: Mapped[str] = mapped_column(Text)  # JSON: 期望路由/工具组/关键词/护栏/确认/缓存等
    source: Mapped[str] = mapped_column(String(32), default="builtin")  # builtin | badcase_promoted
    source_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class EvalRun(Base):
    """评测运行批次元数据与门禁结论表。"""

    __tablename__ = "eval_run"
    __table_args__ = (Index("idx_eval_run_created", "created_at"),)

    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    dataset_version: Mapped[str] = mapped_column(String(16), default="v2")
    git_commit: Mapped[str] = mapped_column(String(32), default="")
    mode: Mapped[str] = mapped_column(String(32), default="full")  # full | subset | retry_failed | imported
    status: Mapped[str] = mapped_column(String(16), default="COMPLETED")  # RUNNING | COMPLETED | FAILED
    config_snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    passed_cases: Mapped[int] = mapped_column(Integer, default=0)
    pass_rate: Mapped[float] = mapped_column(Float, default=0.0)
    route_acc: Mapped[float] = mapped_column(Float, default=0.0)
    tool_acc: Mapped[float] = mapped_column(Float, default=0.0)
    fact_acc: Mapped[float] = mapped_column(Float, default=0.0)
    citation_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    faithfulness_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    hallucination_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_elapsed_s: Mapped[float] = mapped_column(Float, default=0.0)
    p95_elapsed_s: Mapped[float] = mapped_column(Float, default=0.0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    by_category_json: Mapped[str] = mapped_column(Text, default="{}")
    ablation_json: Mapped[str] = mapped_column(Text, default="{}")
    failure_taxonomy_json: Mapped[str] = mapped_column(Text, default="{}")
    gate_status: Mapped[str] = mapped_column(String(16), default="PASSED")  # PASSED | BLOCKED
    gate_reasons_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class EvalCaseResult(Base):
    """单题评测明细与根因归因表。"""

    __tablename__ = "eval_case_result"
    __table_args__ = (
        UniqueConstraint("run_id", "case_id", name="uq_eval_run_case"),
        Index("idx_eval_result_run_tag", "run_id", "failure_tag"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(32), ForeignKey("eval_run.run_id"))
    case_id: Mapped[str] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(255), default="")
    query: Mapped[str] = mapped_column(Text)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    failure_tag: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reasons_json: Mapped[str] = mapped_column(Text, default="[]")
    elapsed_s: Mapped[float] = mapped_column(Float, default=0.0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    score_json: Mapped[str] = mapped_column(Text, default="{}")
    actual_json: Mapped[str] = mapped_column(Text, default="{}")
    judge_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class EvalBadcaseQueue(Base):
    """线上异常/降级/慢响应自动捕获的 Badcase 候选池。"""

    __tablename__ = "eval_badcase_queue"
    __table_args__ = (Index("idx_badcase_status_created", "status", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64))
    user_query: Mapped[str] = mapped_column(Text)
    assistant_reply: Mapped[str] = mapped_column(Text, default="")
    actual_route: Mapped[str] = mapped_column(String(32), default="")
    tools_called_json: Mapped[str] = mapped_column(Text, default="[]")
    capture_reason: Mapped[str] = mapped_column(String(32))  # degraded | tool_failed | slow_response | manual_flag
    hit_count: Mapped[int] = mapped_column(Integer, default=1)
    query_embedding_json: Mapped[str] = mapped_column(Text, default="")
    ai_draft_json: Mapped[str] = mapped_column(Text, default="")
    elapsed_s: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING | PROMOTED | IGNORED
    promoted_case_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SessionMemorySummary(Base):
    """会话短期滚动摘要表（按消息条数游标 summarized_count 增量压缩，兼容 Redis List 缓存）。"""

    __tablename__ = "session_memory_summary"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    summary_text: Mapped[str] = mapped_column(Text, default="")
    summarized_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class UserLongTermMemory(Base):
    """跨会话长期用户偏好画像表（同 user_id + memory_key 冲突覆盖更新）。"""

    __tablename__ = "user_long_term_memory"
    __table_args__ = (
        UniqueConstraint("user_id", "memory_key", name="uk_user_memory_key"),
        Index("idx_user_memory_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64))
    memory_key: Mapped[str] = mapped_column(String(64))
    memory_value: Mapped[str] = mapped_column(String(512))
    confidence: Mapped[float] = mapped_column(Float, default=0.8)
    source_session_id: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )