"""请求/响应协议。行情投影刻意不含他人限价字段。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


# ---------------- 认证 ----------------
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    wallet_id: int
    name: str
    is_host: bool


# ---------------- 时钟 ----------------
class ClockOut(BaseModel):
    now_virtual: datetime
    paused: bool
    rate: float


class ClockAdvanceIn(BaseModel):
    seconds: int = Field(gt=0, le=60 * 60 * 24)


class ClockPauseIn(BaseModel):
    paused: bool


# ---------------- 拍品（主持台） ----------------
class ItemCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)
    start_price: int = Field(gt=0)
    increment: int = Field(gt=0)
    # 相对当前虚拟时间的秒数
    duration_seconds: int = Field(gt=0, le=60 * 60 * 24 * 7)
    idem_key: str = Field(min_length=8, max_length=64)


class ItemUpdateIn(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    start_price: int | None = Field(default=None, gt=0)
    increment: int | None = Field(default=None, gt=0)
    deadline: datetime | None = None
    version: int  # 乐观锁：旧页提交会被拒绝


class BidView(BaseModel):
    """行情中的委托视图：绝不携带 max_price（本人除外，见 service 投影）。"""

    bid_id: int
    wallet_id: int
    wallet_name: str
    accept_seq: int
    accept_second: datetime | None = None
    status: str
    is_mine: bool
    max_price: int | None = None  # 仅本人可见


class DeadlineExtensionView(BaseModel):
    """可回放的延期台账：第几秒、因何、把截止从何时顺延到何时。"""

    id: int
    bid_id: int
    trigger: str
    accept_second: datetime
    accept_rel_second: int
    from_deadline: datetime
    to_deadline: datetime
    from_rel_second: int
    to_rel_second: int
    public_price_before: int | None = None
    public_price_after: int | None = None
    old_generation: int
    new_generation: int
    reason: str


class ItemOut(BaseModel):
    id: int
    title: str
    description: str
    start_price: int
    increment: int
    deadline: datetime
    original_deadline: datetime
    opened_at: datetime
    original_deadline_rel_second: int
    deadline_rel_second: int
    now_virtual: datetime
    now_rel_second: int
    seconds_to_deadline: int
    extension_count: int
    schedule_generation: int
    status: str
    version: int
    leading_price: int | None
    leader_wallet_id: int | None
    leader_name: str | None
    active_bid_count: int
    winner_wallet_id: int | None = None
    winner_name: str | None = None
    sale_price: int | None = None
    settled_at: datetime | None = None
    bids: list[BidView] = Field(default_factory=list)
    extensions: list[DeadlineExtensionView] = Field(default_factory=list)


# ---------------- 委托 ----------------
class BidPlaceIn(BaseModel):
    item_id: int
    max_price: int = Field(gt=0)
    idem_key: str = Field(min_length=8, max_length=64)
    # 旧页防护：提交时携带的拍品版本，过期则拒绝（None 表示不校验）
    expected_item_version: int | None = None


class BidRaiseIn(BaseModel):
    bid_id: int
    new_max_price: int = Field(gt=0)
    idem_key: str = Field(min_length=8, max_length=64)
    expected_bid_version: int  # 旧页防护


class BidWithdrawIn(BaseModel):
    bid_id: int
    idem_key: str = Field(min_length=8, max_length=64)
    expected_bid_version: int


class BidOut(BaseModel):
    id: int
    item_id: int
    wallet_id: int
    max_price: int
    accept_seq: int
    accept_second: datetime | None = None
    status: str
    frozen_amount: int
    version: int
    filled_price: int | None = None
    filled_at: datetime | None = None


# ---------------- 钱包 ----------------
class WalletOut(BaseModel):
    id: int
    name: str
    balance: int
    frozen_total: int
    available: int
    is_host: bool


class FrozenRow(BaseModel):
    item_id: int
    item_title: str
    bid_id: int
    frozen_amount: int
    accept_seq: int
    status: str


# ---------------- 成交单 ----------------
class TradeOut(BaseModel):
    item_id: int
    item_title: str
    bid_id: int
    wallet_id: int
    wallet_name: str
    sale_price: int
    filled_at: datetime
    settlement_attempt_id: int
