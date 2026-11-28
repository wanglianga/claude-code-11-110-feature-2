"""ORM 模型。

设计要点：
- wallets.balance 为累计口径（充值只进不出），available = balance - 冻结总额；
  成交扣款直接减少 balance，配合释放冻结即可让可用积分保持一致。
- 每个 (wallet, item) 至多一份有效委托：唯一索引只覆盖 ACTIVE 行。
- 限价 max_price 属于敏感字段，行情投影层负责对非本人隐藏。
- 结算状态机以 settlement_attempts 的 phase 驱动，可在中断后安全重入。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Wallet(Base):
    __tablename__ = "wallets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    # 累计积分（虚构），成交后减少；可用 = balance - SUM(有效委托冻结)
    balance: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    is_host: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (CheckConstraint("balance >= 0", name="ck_wallet_balance_nonneg"),)


class UserAuth(Base):
    __tablename__ = "user_auth"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), unique=True)
    is_host: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuctionItem(Base):
    __tablename__ = "auction_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(String(512), default="")
    start_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    increment: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 模拟时钟截止时间（虚拟时间，整数秒）；临近结束的有效改价会把截止顺延
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 上拍时刻（虚拟整数秒），用于把「第 28/32/37 秒」这类回放叙述对齐到同一基准
    opened_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 初始截止（建品/主持台改截止时写入），用于回放「原定第 N 秒结束」
    original_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 截止任务代次：每次截止变化 +1；旧代次任务到达时据此作废
    schedule_gen: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 自动延期次数（便于行情展示与核对）
    extension_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # OPEN -> SETTLED / UNSOLD
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    # 与 bids.item_id 形成环，DDL 用 ALTER 后置建立，避免建/删表循环依赖
    winner_bid_id: Mapped[int | None] = mapped_column(
        ForeignKey("bids.id", use_alter=True, name="fk_item_winner_bid"), nullable=True
    )
    sale_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 乐观版本：主持台修改/前端旧页提交防护
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("start_price > 0", name="ck_item_start_price_pos"),
        CheckConstraint("increment > 0", name="ck_item_increment_pos"),
        CheckConstraint(
            "status IN ('OPEN','SETTLING','SETTLED','UNSOLD')", name="ck_item_status"
        ),
    )


class Bid(Base):
    __tablename__ = "bids"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("auction_items.id"), nullable=False, index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), nullable=False, index=True)
    # 限价（最高委托价），对非本人/主持人隐藏
    max_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 全局接受序号：提价保留原序号；撤后重报取新序号
    accept_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    # 原接受时刻（整数秒）：提价不变，用于重启后回放最初的受理秒
    accept_second: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # ACTIVE：有效委托（参与冻结/排序）；WITHDRAWN：截止前撤回；OUTBID 仅作历史占位
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    frozen_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    idem_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 成交后回写
    filled_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 乐观版本：提价/撤回防旧页提交
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (
        UniqueConstraint("idem_key", name="uq_bid_idem_key"),
        # 一人一品只一份有效委托：部分唯一索引，仅覆盖 ACTIVE，撤回后可重报
        Index(
            "uq_active_bid_per_wallet_item",
            "item_id",
            "wallet_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        CheckConstraint("max_price > 0", name="ck_bid_max_price_pos"),
        CheckConstraint("frozen_amount = max_price", name="ck_bid_frozen_eq_max"),
        CheckConstraint(
            "status IN ('ACTIVE','WITHDRAWN','OUTBID','FILLED','LOST')", name="ck_bid_status"
        ),
    )


class IdempotencyRecord(Base):
    """客户端请求幂等：重复请求返回首次结果，绝不重复受理/重复扣款。"""

    __tablename__ = "idempotency_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    idem_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)  # BID / WITHDRAW / ITEM
    request_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[str] = mapped_column(String(4096), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClockState(Base):
    """模拟时钟：单例行，now_virtual 只进不退。"""

    __tablename__ = "clock_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    now_virtual: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 时钟是否被暂停（暂停时 now_virtual 不随真实时间推进）
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 速率：1.0 表示虚拟时间与真实时间 1:1
    rate: Mapped[float] = mapped_column(default=1.0)
    anchor_real: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SettlementAttempt(Base):
    """结算尝试（崩溃恢复台账）：同一拍品每次尝试一行，phase 推进可重入。"""

    __tablename__ = "settlement_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("auction_items.id"), nullable=False, index=True)
    # PREPARED -> COMMITTED；PREPARED 后崩溃可凭此继续提交且只扣一次
    phase: Mapped[str] = mapped_column(String(16), nullable=False, default="PREPARED")
    winner_bid_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sale_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(String(255), default="")


class DeadlineExtension(Base):
    """延期台账：一条可回放的「因何、在第几秒、把截止从何时顺延到何时」。

    重启后凭本表恢复原接受时刻与延期原因，不依赖内存状态。
    """

    __tablename__ = "deadline_extensions"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("auction_items.id"), nullable=False, index=True
    )
    bid_id: Mapped[int] = mapped_column(ForeignKey("bids.id"), nullable=False, index=True)
    # PLACE（首次受理改变公开价）/ RAISE（提价改变公开价）
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    # 触发延期的这次受理所在整数秒
    accept_second: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    from_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    to_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    public_price_before: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    public_price_after: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    old_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    new_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DeadlineTask(Base):
    """截止任务队列（持久化）：按截止维护，旧代次任务被替换/废弃。

    队列开销需与「每秒全扫」对比：建队 N 次插入、每秒一次查队首、
    延期时一次作废旧任务 + 一次插入新任务，均如实计入 README 成本说明。
    """

    __tablename__ = "deadline_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("auction_items.id"), nullable=False, index=True
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # PENDING -> DONE / SUPERSEDED
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("item_id", "generation", name="uq_deadline_task_item_gen"),
        Index("ix_deadline_task_due", "status", "due_at"),
        CheckConstraint(
            "status IN ('PENDING','DONE','SUPERSEDED')", name="ck_deadline_task_status"
        ),
    )


class CrashPoint(Base):
    """调试用崩溃注入开关（仅 debug 模式可用）。"""

    __tablename__ = "crash_points"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    fired: Mapped[bool] = mapped_column(Boolean, default=False)
