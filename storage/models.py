from __future__ import annotations
from datetime import datetime, timezone
from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    """Versioned settings: every change is a new row; highest version is current."""
    __tablename__ = "settings"
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    values: Mapped[dict] = mapped_column(JSON)
    changed_keys: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(200), default="defaults")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    tier: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(30), default="feed")
    url: Mapped[str] = mapped_column(Text, default="")
    trust: Mapped[float] = mapped_column(Float, default=0.3)
    start_trust: Mapped[float] = mapped_column(Float, default=0.3)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)
    trades: Mapped[int] = mapped_column(Integer, default=0)
    wins: Mapped[int] = mapped_column(Integer, default=0)
    auto_added: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    last_status: Mapped[str] = mapped_column(String(20), default="new")
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_items: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class NewsItem(Base):
    __tablename__ = "news_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    url: Mapped[str] = mapped_column(String(1000), unique=True)
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, default="")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ticker: Mapped[str | None] = mapped_column(String(12), nullable=True)
    company: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(30), default="NEW")  # NEW, DUPLICATE, NO_TICKER, FILTERED_OUT, SHORTLISTED, SCORED
    duplicate_of: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source = relationship("Source")


class Candidate(Base):
    __tablename__ = "candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    news_item_id: Mapped[int] = mapped_column(ForeignKey("news_items.id"))
    ticker: Mapped[str] = mapped_column(String(12))
    run_date: Mapped[str] = mapped_column(String(10))
    form: Mapped[dict] = mapped_column(JSON, default=dict)
    trust: Mapped[float] = mapped_column(Float, default=0)
    freshness: Mapped[float] = mapped_column(Float, default=0)
    score: Mapped[float] = mapped_column(Float, default=0)
    decision: Mapped[str] = mapped_column(String(40), default="PENDING")
    detail: Mapped[str] = mapped_column(Text, default="")
    op_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    news = relationship("NewsItem")


class Trade(Base):
    __tablename__ = "trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    op_id: Mapped[str] = mapped_column(String(64), unique=True)
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id"), nullable=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), nullable=True)
    ticker: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(20), default="QUEUED")  # QUEUED SUBMITTED OPEN CLOSING CLOSED CANCELLED FAILED
    shares: Mapped[int] = mapped_column(Integer, default=0)
    plan_price: Mapped[float] = mapped_column(Float, default=0)
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop: Mapped[float] = mapped_column(Float, default=0)
    target: Mapped[float] = mapped_column(Float, default=0)
    atr: Mapped[float | None] = mapped_column(Float, nullable=True)
    buy_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    queued_date: Mapped[str] = mapped_column(String(10), default="")
    buy_order_id: Mapped[str] = mapped_column(String(64), default="")
    stop_order_id: Mapped[str] = mapped_column(String(64), default="")
    target_order_id: Mapped[str] = mapped_column(String(64), default="")
    sell_order_id: Mapped[str] = mapped_column(String(64), default="")
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[str] = mapped_column(String(30), default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    spy_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    spy_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    news_url: Mapped[str] = mapped_column(String(1000), default="")
    score: Mapped[float] = mapped_column(Float, default=0)
    breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    exit_note: Mapped[str] = mapped_column(Text, default="")
    exits_replaced: Mapped[str] = mapped_column(Text, default="")  # note if stop/target re-placed
    reported: Mapped[bool] = mapped_column(Boolean, default=False)
    reported_close: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    candidate = relationship("Candidate")
    source = relationship("Source")


class TrustChange(Base):
    __tablename__ = "trust_changes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"), nullable=True)
    old: Mapped[float] = mapped_column(Float)
    new: Mapped[float] = mapped_column(Float)
    excess_pct: Mapped[float] = mapped_column(Float, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    reported: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    source = relationship("Source")


class EmailMsg(Base):
    __tablename__ = "emails"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500), unique=True)
    sender: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(30), default="NEW")  # APPLIED PARTIAL REJECTED IGNORED_UNTRUSTED NOT_A_RULE_CHANGE
    handling: Mapped[str] = mapped_column(Text, default="")
    settings_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reported: Mapped[bool] = mapped_column(Boolean, default=False)
    auth_result: Mapped[str] = mapped_column(Text, default="")


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    for_date: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    to: Mapped[str] = mapped_column(String(300))
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LLMCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    model: Mapped[str] = mapped_column(String(100))
    purpose: Mapped[str] = mapped_column(String(100))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0)
    day: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LLMFailure(Base):
    """Every failed model call / unusable answer, with the raw error or response, so gaps are never silent."""
    __tablename__ = "llm_failures"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    purpose: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text, default="")
    raw: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    recovered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RunLog(Base):
    __tablename__ = "run_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job: Mapped[str] = mapped_column(String(20))
    slot: Mapped[str] = mapped_column(String(40), default="")
    run_date: Mapped[str] = mapped_column(String(10), default="")
    status: Mapped[str] = mapped_column(String(20), default="RUNNING")  # RUNNING OK SKIPPED ERROR PARTIAL
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (UniqueConstraint("job", "slot", name="uq_job_slot"),)


class Snapshot(Base):
    __tablename__ = "snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    day: Mapped[str] = mapped_column(String(10), default="")
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    spy: Mapped[float | None] = mapped_column(Float, nullable=True)


class KV(Base):
    __tablename__ = "kv"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Feedback(Base):
    """Manager feedback: an override of a skipped item to BUY, or a complaint that a bought stock should not have been bought."""
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))            # OVERRIDE_BUY | SHOULD_NOT_BUY
    status: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING BOUGHT QUEUED DECLINED BLOCKED RECORDED SOLD
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id"), nullable=True)
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"), nullable=True)
    news_item_id: Mapped[int | None] = mapped_column(ForeignKey("news_items.id"), nullable=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), nullable=True)
    ticker: Mapped[str] = mapped_column(String(12), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    original_decision: Mapped[str] = mapped_column(String(40), default="")
    original_detail: Mapped[str] = mapped_column(Text, default="")
    plan: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[str] = mapped_column(Text, default="")
    outcome_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    candidate = relationship("Candidate")
    trade = relationship("Trade")
    source = relationship("Source")
