"""领域服务：委托受理、资金冻结、定价投影、截止结算与崩溃恢复。

并发策略（题目允许的第二种）：对拍品与钱包按统一锁序在同事务内提交——
固定加锁顺序为「拍品行 → 该品委托行 → 钱包行（按 id 升序）」，
钱包永远是最后获取的锁，因此不会形成等待环；拿锁冲突时重试并配合幂等键去重。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import clock as clock_svc
from . import debug_hooks
from .config import get_settings
from .errors import DomainError
from .models import (
    AuctionItem,
    Bid,
    CrashPoint,
    DeadlineExtension,
    DeadlineTask,
    IdempotencyRecord,
    SettlementAttempt,
    Wallet,
    utcnow,
)
from .pricing import RankedBid, leading_price, rank_bids

logger = logging.getLogger("auction")

# 事务可重试的 PostgreSQL 状态码
RETRYABLE_SQLSTATES = {"55P03", "40001", "40P01"}  # lock_timeout / serialization / deadlock

# 截止队列运行指标（供 README 成本核对与 /api/debug 观察；不是业务状态）
_METRICS = {
    "ticks": 0,             # 调度器轮询次数（每轮一次「查队首」）
    "head_checks": 0,       # 查队首次数，与 ticks 同步
    "task_inserts": 0,      # 建队/延期插入任务次数
    "task_superseded": 0,   # 因延期被替换的旧任务数
    "tasks_processed": 0,   # 真正取出并裁决的到期任务数
    "stale_skipped": 0,     # 到达但代次过期而未关单的旧任务数
    "extensions": 0,        # 自动延期发生次数
    "reconcile_created": 0,  # 启动恢复补建的任务数
}


def reset_metrics() -> None:
    for key in _METRICS:
        _METRICS[key] = 0


def get_metrics() -> dict:
    return dict(_METRICS)


# ---------------------------------------------------------------- 基础工具
def _set_local_lock_timeout(db: Session) -> None:
    ms = int(get_settings().lock_timeout_ms)
    db.execute(text(f"SET LOCAL lock_timeout = '{ms}ms'"))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _hash_payload(scope: str, payload: dict) -> str:
    raw = scope + "|" + json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _next_accept_seq(db: Session) -> int:
    return int(db.execute(text("SELECT nextval('accept_seq_seq')")).scalar_one())


def _frozen_total(db: Session, wallet_id: int) -> int:
    return int(
        db.execute(
            text(
                "SELECT COALESCE(SUM(frozen_amount),0) FROM bids "
                "WHERE wallet_id = :w AND status = 'ACTIVE'"
            ),
            {"w": wallet_id},
        ).scalar_one()
    )


def _lock_item(db: Session, item_id: int) -> AuctionItem:
    item = (
        db.query(AuctionItem)
        .filter(AuctionItem.id == item_id)
        .with_for_update()
        .one_or_none()
    )
    if item is None:
        raise DomainError(404, "拍品不存在")
    return item


def _lock_wallet(db: Session, wallet_id: int) -> Wallet:
    wallet = (
        db.query(Wallet).filter(Wallet.id == wallet_id).with_for_update().one_or_none()
    )
    if wallet is None:
        raise DomainError(404, "钱包不存在")
    return wallet


def _assert_open_and_in_time(db: Session, item: AuctionItem) -> datetime:
    now_v = clock_svc.now(db)
    if item.status != "OPEN":
        raise DomainError(409, f"拍品已结束（{item.status}），不再接受委托")
    if now_v >= item.deadline:
        raise DomainError(409, "已过截止时间，委托被拒绝（系统先行结算）")
    return now_v


# ---------------------------------------------------------------- 截止任务队列
def _enqueue_deadline(db: Session, item: AuctionItem) -> DeadlineTask:
    """为拍品当前截止插入一条新代次任务；同代次幂等。"""
    task = (
        db.query(DeadlineTask)
        .filter(
            DeadlineTask.item_id == item.id,
            DeadlineTask.generation == item.schedule_gen,
        )
        .one_or_none()
    )
    if task is None:
        task = DeadlineTask(
            item_id=item.id,
            generation=item.schedule_gen,
            due_at=item.deadline,
            status="PENDING",
        )
        db.add(task)
        db.flush()
        _METRICS["task_inserts"] += 1
    return task


def _supersede_pending_tasks(db: Session, item_id: int) -> int:
    """把该拍品所有未处理的旧代次任务置 SUPERSEDED（延期时替换旧任务）。"""
    count = (
        db.query(DeadlineTask)
        .filter(DeadlineTask.item_id == item_id, DeadlineTask.status == "PENDING")
        .update({DeadlineTask.status: "SUPERSEDED", DeadlineTask.processed_at: utcnow()})
    )
    _METRICS["task_superseded"] += int(count or 0)
    return int(count or 0)


def _reschedule_item_deadline(db: Session, item: AuctionItem) -> DeadlineTask:
    """截止变化：作废旧任务、代次 +1、插入新任务。"""
    _supersede_pending_tasks(db, item.id)
    item.schedule_gen += 1
    db.flush()
    return _enqueue_deadline(db, item)


def _public_price(db: Session, item: AuctionItem) -> int | None:
    """当前公开领先价（含刚 flush 的最新 ACTIVE 委托）。"""
    bids = (
        db.query(Bid)
        .filter(Bid.item_id == item.id, Bid.status == "ACTIVE")
        .all()
    )
    ranked = [RankedBid(b.id, b.wallet_id, b.max_price, b.accept_seq) for b in bids]
    return leading_price(item.start_price, item.increment, ranked)


def _maybe_extend(db: Session, item: AuctionItem, *, bid: Bid, trigger: str,
                  price_before: int | None, accept_second: datetime) -> bool:
    """临近结束、改变公开价的有效受理 -> 延期到 accept_second+窗口。

    必须在拍品行锁内调用；只记录延期台账并移动截止，不结算。
    """
    settings = get_settings()
    if not settings.extension_enabled:
        return False
    window = int(settings.extension_window_seconds)
    if accept_second >= item.deadline:
        return False  # 服务端裁决：已过截止，不延期（由调用方已拒绝）
    if (item.deadline - accept_second).total_seconds() > window:
        return False  # 距截止超过窗口，不延期
    price_after = _public_price(db, item)
    if price_after is None or price_after == price_before:
        return False  # 未改变公开价，不延期

    from_deadline = item.deadline
    to_deadline = accept_second + timedelta(seconds=window)
    if to_deadline <= from_deadline:
        return False
    old_gen = item.schedule_gen
    ext = DeadlineExtension(
        item_id=item.id,
        bid_id=bid.id,
        trigger=trigger,
        accept_second=accept_second,
        from_deadline=from_deadline,
        to_deadline=to_deadline,
        public_price_before=price_before,
        public_price_after=price_after,
        old_generation=old_gen,
        new_generation=old_gen + 1,
        reason=(
            f"第{_rel_second(item, accept_second)}秒有效{ '提价' if trigger == 'RAISE' else '受理'} "
            f"改变公开价 {price_before}→{price_after}，距截止≤{window}秒，顺延至{_rel_second(item, to_deadline)}秒"
        ),
    )
    db.add(ext)
    item.deadline = to_deadline
    item.extension_count += 1
    item.version += 1
    db.flush()
    _reschedule_item_deadline(db, item)
    _METRICS["extensions"] += 1
    return True


def _rel_second(item: AuctionItem, when: datetime) -> int:
    base = item.opened_at or item.original_deadline or item.deadline
    return int(round((when - base).total_seconds()))


# ---------------------------------------------------------------- 幂等运行器
def replay_idempotent(db: Session, idem_key: str) -> IdempotencyRecord | None:
    return (
        db.query(IdempotencyRecord)
        .filter(IdempotencyRecord.idem_key == idem_key)
        .one_or_none()
    )


def run_transaction(db: Session, work, *, retries: int = 6, sleep_s: float = 0.02):
    """统一事务入口：提交、冲突重试。work 内禁止自行 commit。"""
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            _set_local_lock_timeout(db)
            result = work(db)
            db.commit()
            return result
        except DomainError:
            db.rollback()
            raise
        except OperationalError as exc:
            db.rollback()
            sqlstate = getattr(exc.orig, "sqlstate", None)
            last_error = exc
            if sqlstate in RETRYABLE_SQLSTATES and attempt < retries - 1:
                logger.warning("事务冲突(sqlstate=%s)，第 %d 次重试", sqlstate, attempt + 1)
                import time

                time.sleep(sleep_s * (attempt + 1))
                continue
            raise DomainError(409, "系统繁忙请重试（锁冲突超时）") from exc
        except IntegrityError as exc:
            db.rollback()
            last_error = exc
            if attempt < retries - 1:
                import time

                time.sleep(sleep_s * (attempt + 1))
                continue
            raise
        except Exception:
            db.rollback()
            raise
    raise last_error  # type: ignore[misc]


def run_idempotent(db: Session, scope: str, idem_key: str, payload: dict, work):
    """重复请求返回首次结果；同键不同载荷判冲突。

    work(db) 返回 (status_code, response_dict)。
    """
    request_hash = _hash_payload(scope, payload)
    existing = replay_idempotent(db, idem_key)
    if existing is not None:
        if existing.request_hash != request_hash:
            raise DomainError(409, "幂等键已用于不同请求")
        return existing.status_code, json.loads(existing.response_json), True

    def _txn(session: Session):
        # 并发同键：唯一约束兜底，触发重试后走回放分支
        record = replay_idempotent(session, idem_key)
        if record is not None:
            if record.request_hash != request_hash:
                raise DomainError(409, "幂等键已用于不同请求")
            return record.status_code, json.loads(record.response_json), True
        status_code, response = work(session)
        session.add(
            IdempotencyRecord(
                idem_key=idem_key,
                scope=scope,
                request_hash=request_hash,
                status_code=status_code,
                response_json=json.dumps(response, ensure_ascii=False, default=str),
            )
        )
        return status_code, response, False

    try:
        return run_transaction(db, _txn)
    except DomainError:
        # 并发同键：后到事务可能在幂等登记前先撞业务冲突（如唯一有效委托），
        # 此时首个事务大概率已提交，回查并回放其结果，保证重复请求得到同一应答。
        db.rollback()
        record = replay_idempotent(db, idem_key)
        if record is not None and record.request_hash == request_hash:
            return record.status_code, json.loads(record.response_json), True
        raise


# ---------------------------------------------------------------- 崩溃注入
def crash_hook(db: Session, name: str) -> None:
    settings = get_settings()
    if not settings.debug:
        return
    point = db.query(CrashPoint).filter(CrashPoint.name == name).one_or_none()
    if point is not None and point.enabled and debug_hooks.fire_once(name):
        raise RuntimeError(f"注入崩溃点: {name}")


def pause_hook(name: str) -> None:
    """提交前停滞点（不持锁语义由调用点保证：仍在事务内、行锁已持有）。"""
    if get_settings().debug:
        debug_hooks.wait_if_paused(name)


# ---------------------------------------------------------------- 委托受理
def place_bid(db: Session, wallet_id: int, item_id: int, max_price: int,
              expected_item_version: int | None, idem_key: str) -> dict:
    item = _lock_item(db, item_id)  # 锁序 1：拍品
    now_v = _assert_open_and_in_time(db, item)
    if expected_item_version is not None and expected_item_version != item.version:
        raise DomainError(409, "拍品资料已更新，请刷新页面后再提交（旧页提交被拒）")
    if max_price < item.start_price:
        raise DomainError(422, f"限价低于起价 {item.start_price}，已拒绝")

    duplicate = (
        db.query(Bid)
        .filter(Bid.item_id == item_id, Bid.wallet_id == wallet_id, Bid.status == "ACTIVE")
        .one_or_none()
    )
    if duplicate is not None:
        raise DomainError(409, "已有一份有效委托，请提价或先撤回")

    wallet = _lock_wallet(db, wallet_id)  # 锁序 2：钱包（永远最后加锁）
    frozen = _frozen_total(db, wallet_id)
    available = wallet.balance - frozen
    if max_price > available:
        raise DomainError(
            409,
            f"可用积分不足：需要冻结 {max_price}，当前可用 {available}（跨品总冻结不得超过钱包）",
        )

    price_before = _public_price(db, item)
    seq = _next_accept_seq(db)
    bid = Bid(
        item_id=item_id,
        wallet_id=wallet_id,
        max_price=max_price,
        accept_seq=seq,
        accept_second=now_v,
        status="ACTIVE",
        frozen_amount=max_price,
        idem_key=idem_key,
    )
    db.add(bid)
    db.flush()
    # 临近截止且改变公开价 -> 自动延期（同事务内移动截止并替换旧任务）
    _maybe_extend(db, item, bid=bid, trigger="PLACE",
                  price_before=price_before, accept_second=now_v)
    pause_hook("bid_before_commit")
    crash_hook(db, "bid_before_commit")
    return _bid_dict(bid)


def _lock_bid_in_item_order(db: Session, bid_id: int,
                            wallet_id: int) -> tuple[AuctionItem, Bid]:
    """统一锁序：先拍品，再该品委托行；并在此处做身份复核。"""
    peek = db.get(Bid, bid_id)
    if peek is None:
        raise DomainError(404, "委托不存在")
    if peek.wallet_id != wallet_id:
        raise DomainError(403, "只能操作本人委托")
    item = _lock_item(db, peek.item_id)  # 锁序 1：拍品
    bid = db.query(Bid).filter(Bid.id == bid_id).with_for_update().one()  # 锁序 2：委托行
    return item, bid


def raise_bid(db: Session, wallet_id: int, bid_id: int, new_max_price: int,
              expected_bid_version: int) -> dict:
    item, old = _lock_bid_in_item_order(db, bid_id, wallet_id)
    # 锁内复核版本，杜绝并发提价互相覆盖与旧页提交
    if expected_bid_version != old.version:
        raise DomainError(409, "委托已变更，请刷新页面后再提交（旧页提交被拒）")
    if old.status != "ACTIVE":
        raise DomainError(409, f"委托当前状态 {old.status}，不可提价")
    now_v = _assert_open_and_in_time(db, item)
    if new_max_price <= old.max_price:
        raise DomainError(422, f"提价必须高于原限价 {old.max_price}")

    wallet = _lock_wallet(db, wallet_id)  # 锁序 3：钱包
    frozen = _frozen_total(db, wallet_id)  # 含本原委托的旧冻结
    available = wallet.balance - frozen
    delta = new_max_price - old.max_price
    if delta > available:
        raise DomainError(
            409,
            f"可用积分不足：追加冻结需 {delta}，当前可用 {available}",
        )

    price_before = _public_price(db, item)
    old.max_price = new_max_price
    old.frozen_amount = new_max_price
    old.version += 1
    # 接受序号保持不变（提价保留接受序号）；accept_second 也保留最初受理秒
    db.flush()
    _maybe_extend(db, item, bid=old, trigger="RAISE",
                  price_before=price_before, accept_second=now_v)
    return _bid_dict(old)


def withdraw_bid(db: Session, wallet_id: int, bid_id: int,
                 expected_bid_version: int) -> dict:
    item, old = _lock_bid_in_item_order(db, bid_id, wallet_id)
    if expected_bid_version != old.version:
        raise DomainError(409, "委托已变更，请刷新页面后再提交（旧页提交被拒）")
    if old.status != "ACTIVE":
        raise DomainError(409, f"委托当前状态 {old.status}，无需撤回")
    _assert_open_and_in_time(db, item)  # 撤回撞截止 -> 拒绝并交由结算
    old.status = "WITHDRAWN"
    old.version += 1
    db.flush()
    # 释放即时生效：可用积分只统计 ACTIVE 冻结
    return _bid_dict(old)


# ---------------------------------------------------------------- 拍品
def create_item(db: Session, payload: dict) -> dict:
    now_v = clock_svc.now(db)
    deadline = now_v + timedelta(seconds=payload["duration_seconds"])
    item = AuctionItem(
        title=payload["title"],
        description=payload.get("description", ""),
        start_price=payload["start_price"],
        increment=payload["increment"],
        deadline=deadline,
        opened_at=now_v,
        original_deadline=deadline,
        schedule_gen=1,
        extension_count=0,
        status="OPEN",
        version=1,
    )
    db.add(item)
    db.flush()
    _enqueue_deadline(db, item)
    return item_dict(db, item, viewer_wallet_id=None)


def update_item(db: Session, item_id: int, payload: dict) -> dict:
    item = _lock_item(db, item_id)
    if item.status != "OPEN":
        raise DomainError(409, "拍品已结束，不可修改")
    if payload.get("version") != item.version:
        raise DomainError(409, "拍品资料已更新，请刷新主持台（旧页提交被拒）")
    price_fields = {"start_price", "increment", "deadline"}
    changing_price = any(payload.get(k) is not None for k in price_fields)
    if changing_price:
        active_count = (
            db.query(Bid)
            .filter(Bid.item_id == item_id, Bid.status == "ACTIVE")
            .count()
        )
        if active_count > 0:
            raise DomainError(409, "已有有效委托时不可调整起价/增幅/截止")
    deadline_changed = False
    for field in ("title", "description", "start_price", "increment", "deadline"):
        value = payload.get(field)
        if value is not None:
            if field == "deadline" and value != item.deadline:
                item.original_deadline = value
                deadline_changed = True
            setattr(item, field, value)
    item.version += 1
    db.flush()
    # 主持台改了截止：替换旧任务（新代次），保证旧到点任务不会误关单
    if deadline_changed:
        _reschedule_item_deadline(db, item)
    return item_dict(db, item, viewer_wallet_id=None)


# ---------------------------------------------------------------- 结算（可恢复两阶段）
def _finish_task(db: Session, task_id: int, status: str) -> None:
    def _work(session: Session):
        task = (
            session.query(DeadlineTask)
            .filter(DeadlineTask.id == task_id)
            .with_for_update()
            .one_or_none()
        )
        if task is not None and task.status == "PENDING":
            task.status = status
            task.processed_at = utcnow()
        return None

    run_transaction(db, _work)


def ensure_item_settled_if_due(db: Session, item_id: int) -> None:
    """同秒裁决：已到期先结算，再让调用方拒新报。

    路由在受理/撤回前调用；结算走两阶段台账，天然幂等，重复调用无副作用。
    """
    item = db.get(AuctionItem, item_id)
    if item is None or item.status in ("SETTLED", "UNSOLD"):
        return
    now_v = clock_svc.now(db)
    if item.status == "SETTLING" or (item.status == "OPEN" and now_v >= item.deadline):
        settle_item(db, item_id)


def process_due_tasks(db: Session, limit: int = 500) -> list[dict]:
    """截止任务队列处理器：每轮只「查队首」，取出到期任务逐个裁决。

    - 代次过期（延期/改截止后旧任务到达）-> 置 SUPERSEDED，绝不关单；
    - 代次匹配且确实到期 -> 调两阶段结算，完成后置 DONE；
    - 已结算/已流拍 -> 置 DONE（幂等）。
    每轮开销是一次「查队首」；延期另计一次作废 + 一次插入（见 README 成本核对）。
    """
    now_v = clock_svc.now(db)
    _METRICS["ticks"] += 1
    _METRICS["head_checks"] += 1
    due = (
        db.query(DeadlineTask)
        .filter(DeadlineTask.status == "PENDING", DeadlineTask.due_at <= now_v)
        .order_by(DeadlineTask.due_at, DeadlineTask.id)
        .limit(limit)
        .all()
    )
    pending = [(t.id, t.item_id, t.generation) for t in due]
    db.commit()  # 结束只读快照，后续结算各自独立事务

    results: list[dict] = []
    for task_id, item_id, gen in pending:
        item = db.get(AuctionItem, item_id)
        if item is None:
            _finish_task(db, task_id, "SUPERSEDED")
            continue
        if item.status in ("SETTLED", "UNSOLD"):
            _finish_task(db, task_id, "DONE")
            continue
        # 旧代次任务：延期或改截止后到达，只作废，不关单
        if item.schedule_gen != gen or item.deadline > clock_svc.now(db):
            _finish_task(db, task_id, "SUPERSEDED")
            _METRICS["stale_skipped"] += 1
            continue
        view = settle_item(db, item_id)
        _finish_task(db, task_id, "DONE")
        _METRICS["tasks_processed"] += 1
        if view is not None:
            results.append(view)
    return results


def settle_due_items(db: Session) -> list[dict]:
    """兼容入口：处理所有到期的截止任务（重试队列 + 结论）。"""
    return process_due_tasks(db)


def reconcile_deadlines(db: Session) -> dict:
    """启动/恢复时对齐持久记录：补建缺失任务、作废旧代次、续做中断结算。"""
    created = 0
    now_v = clock_svc.now(db)

    def _work(session: Session):
        nonlocal created
        items = session.query(AuctionItem).with_for_update().all()
        for item in items:
            if item.status not in ("OPEN", "SETTLING"):
                continue
            dirty = False
            if item.opened_at is None:
                item.opened_at = clock_svc.floor_second(item.created_at)
                dirty = True
            if item.original_deadline is None:
                item.original_deadline = item.deadline
                dirty = True
            if dirty:
                session.flush()
            # 作废非当前代次的待处理任务
            session.query(DeadlineTask).filter(
                DeadlineTask.item_id == item.id,
                DeadlineTask.status == "PENDING",
                DeadlineTask.generation != item.schedule_gen,
            ).update(
                {DeadlineTask.status: "SUPERSEDED", DeadlineTask.processed_at: utcnow()},
                synchronize_session=False,
            )
            # 当前代次若无待处理任务则补建（崩溃/迁移后自愈）
            exists = (
                session.query(DeadlineTask.id)
                .filter(
                    DeadlineTask.item_id == item.id,
                    DeadlineTask.generation == item.schedule_gen,
                    DeadlineTask.status == "PENDING",
                )
                .first()
            )
            if exists is None:
                session.add(
                    DeadlineTask(
                        item_id=item.id,
                        generation=item.schedule_gen,
                        due_at=item.deadline,
                        status="PENDING",
                    )
                )
                created += 1
        return None

    run_transaction(db, _work)
    _METRICS["reconcile_created"] += created
    # 续做中断的结算（SETTLING 台账重入）
    settling = (
        db.query(AuctionItem)
        .filter(AuctionItem.status == "SETTLING")
        .all()
    )
    for item in settling:
        settle_item(db, item.id)
    return {"reconcile_created": created, "now": now_v.isoformat()}


def settle_item(db: Session, item_id: int) -> dict | None:
    """结算入口，自动区分「准备」与「中断恢复」。

    阶段一（独立事务 PREPARED）：锁拍品 → 定价 → 标记输赢 → 赢家扣款一次。
    阶段二（独立事务 COMMITTED）：拍品置终态、回写成交信息。
    任一点崩溃都可重入：PREPARED 已持久化则只做阶段二，绝不重复扣款。
    """
    # 阶段二：恢复或正常收尾
    finishing = _try_finalize(db, item_id)
    if finishing is not None:
        return finishing

    # 阶段一：准备
    prepared = _prepare(db, item_id)
    if prepared is None:
        return None  # 未到期

    # 阶段一提交后立刻做阶段二（同一请求内）；若进程在此刻崩溃，
    # 下次 sweep/请求凭 PREPARED 台账走 _try_finalize 恢复。
    return _try_finalize(db, item_id)


def _prepare(db: Session, item_id: int) -> SettlementAttempt | None:
    def _work(session: Session):
        item = (
            session.query(AuctionItem)
            .filter(AuctionItem.id == item_id)
            .with_for_update()
            .one_or_none()
        )
        if item is None:
            raise DomainError(404, "拍品不存在")
        now_v = clock_svc.now(session)
        if item.status == "SETTLING":
            return None  # 另一会话已完成 PREPARED，交给 finalize
        if item.status != "OPEN":
            return None
        if now_v < item.deadline:
            return None  # 未到期

        active_bids = (
            session.query(Bid)
            .filter(Bid.item_id == item_id, Bid.status == "ACTIVE")
            .with_for_update()
            .order_by(Bid.id)
            .all()
        )

        winner_bid_id: int | None = None
        sale_price: int | None = None
        if active_bids:
            ranked = rank_bids(
                [RankedBid(b.id, b.wallet_id, b.max_price, b.accept_seq) for b in active_bids]
            )
            winner_bid = next(b for b in active_bids if b.id == ranked[0].bid_id)
            sale_price = leading_price(
                item.start_price,
                item.increment,
                [RankedBid(b.id, b.wallet_id, b.max_price, b.accept_seq) for b in active_bids],
            )
            winner_bid_id = winner_bid.id

            # 钱包按 id 升序逐个加锁（统一锁序），冻结释放与扣款同事务
            wallet_ids = sorted({b.wallet_id for b in active_bids})
            wallets = {wid: _lock_wallet(session, wid) for wid in wallet_ids}
            for bid in active_bids:
                if bid.id == winner_bid_id:
                    bid.status = "FILLED"
                    bid.filled_price = sale_price
                    bid.filled_at = now_v
                    winner_wallet = wallets[bid.wallet_id]
                    # 只扣成交价；其限价冻结因状态离开 ACTIVE 自动释放未用部分
                    winner_wallet.balance -= sale_price
                else:
                    bid.status = "LOST"  # 落选即释放冻结
                bid.version += 1

        attempt = SettlementAttempt(
            item_id=item_id,
            phase="PREPARED",
            winner_bid_id=winner_bid_id,
            sale_price=sale_price,
            note="prepared" if active_bids else "no active bid -> unsold",
        )
        session.add(attempt)
        session.flush()
        item.status = "SETTLING"
        item.version += 1
        crash_hook(session, "settle_after_prepare")  # 崩溃：本事务回滚，整体可重做
        return attempt

    return run_transaction(db, _work)


def _try_finalize(db: Session, item_id: int) -> dict | None:
    def _work(session: Session):
        item = (
            session.query(AuctionItem)
            .filter(AuctionItem.id == item_id)
            .with_for_update()
            .one_or_none()
        )
        if item is None or item.status != "SETTLING":
            return None
        attempt = (
            session.query(SettlementAttempt)
            .filter(
                SettlementAttempt.item_id == item_id,
                SettlementAttempt.phase == "PREPARED",
            )
            .order_by(SettlementAttempt.id.desc())
            .with_for_update()
            .first()
        )
        if attempt is None:
            return None
        now_v = clock_svc.now(session)
        if attempt.winner_bid_id is None:
            item.status = "UNSOLD"
            item.winner_bid_id = None
            item.sale_price = None
        else:
            winner_bid = session.get(Bid, attempt.winner_bid_id)
            item.status = "SETTLED"
            item.winner_bid_id = winner_bid.id
            item.sale_price = attempt.sale_price
            # 成交单时间戳以阶段一为准，此处只补拍品收口
            winner_bid.filled_at = winner_bid.filled_at or now_v
        item.settled_at = now_v
        item.version += 1
        attempt.phase = "COMMITTED"
        attempt.finished_at = now_v
        crash_hook(session, "settle_after_finalize")
        session.flush()
        return _settlement_view(session, item, attempt)

    return run_transaction(db, _work)


def _settlement_view(db: Session, item: AuctionItem, attempt: SettlementAttempt) -> dict:
    exts = (
        db.query(DeadlineExtension)
        .filter(DeadlineExtension.item_id == item.id)
        .order_by(DeadlineExtension.id)
        .all()
    )
    view = {
        "item_id": item.id,
        "item_title": item.title,
        "status": item.status,
        "settlement_attempt_id": attempt.id,
        "sale_price": item.sale_price,
        "winner_bid_id": item.winner_bid_id,
        "winner_wallet_id": None,
        "wallet_name": None,
        "filled_at": item.settled_at.isoformat() if item.settled_at else None,
        "original_deadline": (
            item.original_deadline.isoformat() if item.original_deadline else None
        ),
        "final_deadline": item.deadline.isoformat(),
        "extension_count": item.extension_count,
        "extensions": [_extension_dict(e, item) for e in exts],
    }
    if item.winner_bid_id is not None:
        winner = db.get(Bid, item.winner_bid_id)
        wallet = db.get(Wallet, winner.wallet_id)
        view["winner_wallet_id"] = wallet.id
        view["wallet_name"] = wallet.name
    return view


# ---------------------------------------------------------------- 投影
def _bid_dict(bid: Bid) -> dict:
    return {
        "id": bid.id,
        "item_id": bid.item_id,
        "wallet_id": bid.wallet_id,
        "max_price": bid.max_price,
        "accept_seq": bid.accept_seq,
        "accept_second": bid.accept_second.isoformat() if bid.accept_second else None,
        "status": bid.status,
        "frozen_amount": bid.frozen_amount,
        "version": bid.version,
        "filled_price": bid.filled_price,
        "filled_at": bid.filled_at.isoformat() if bid.filled_at else None,
    }


def _extension_dict(ext: DeadlineExtension, item: AuctionItem) -> dict:
    return {
        "id": ext.id,
        "bid_id": ext.bid_id,
        "trigger": ext.trigger,
        "accept_second": ext.accept_second.isoformat(),
        "accept_rel_second": _rel_second(item, ext.accept_second),
        "from_deadline": ext.from_deadline.isoformat(),
        "to_deadline": ext.to_deadline.isoformat(),
        "from_rel_second": _rel_second(item, ext.from_deadline),
        "to_rel_second": _rel_second(item, ext.to_deadline),
        "public_price_before": ext.public_price_before,
        "public_price_after": ext.public_price_after,
        "old_generation": ext.old_generation,
        "new_generation": ext.new_generation,
        "reason": ext.reason,
    }


def item_dict(db: Session, item: AuctionItem, viewer_wallet_id: int | None) -> dict:
    bids = (
        db.query(Bid)
        .filter(Bid.item_id == item.id)
        .order_by(Bid.accept_seq)
        .all()
    )
    active = [b for b in bids if b.status == "ACTIVE"]
    ranked_input = [RankedBid(b.id, b.wallet_id, b.max_price, b.accept_seq) for b in active]
    lead_price = leading_price(item.start_price, item.increment, ranked_input)
    ordered = rank_bids(ranked_input)
    leader_id = ordered[0].bid_id if ordered else None

    bid_views = []
    for b in bids:
        is_mine = viewer_wallet_id is not None and b.wallet_id == viewer_wallet_id
        bid_views.append(
            {
                "bid_id": b.id,
                "wallet_id": b.wallet_id,
                "wallet_name": db.get(Wallet, b.wallet_id).name,
                "accept_seq": b.accept_seq,
                "accept_second": b.accept_second.isoformat() if b.accept_second else None,
                "status": b.status,
                "is_mine": is_mine,
                # 隐藏限价：只有委托人本人能看到自己的限价；主持人也看不到他人限价
                "max_price": b.max_price if is_mine else None,
            }
        )

    winner_name = None
    winner_wallet_id = None
    if item.winner_bid_id is not None:
        winner = db.get(Bid, item.winner_bid_id)
        winner_wallet_id = winner.wallet_id
        winner_name = db.get(Wallet, winner.wallet_id).name

    extensions = (
        db.query(DeadlineExtension)
        .filter(DeadlineExtension.item_id == item.id)
        .order_by(DeadlineExtension.id)
        .all()
    )
    now_v = clock_svc.now(db)
    base = item.opened_at or item.original_deadline or item.deadline
    original_deadline = item.original_deadline or item.deadline

    return {
        "id": item.id,
        "title": item.title,
        "description": item.description,
        "start_price": item.start_price,
        "increment": item.increment,
        "deadline": item.deadline.isoformat() if item.deadline else None,
        "original_deadline": original_deadline.isoformat(),
        "opened_at": base.isoformat(),
        "original_deadline_rel_second": _rel_second(item, original_deadline),
        "deadline_rel_second": _rel_second(item, item.deadline),
        "now_virtual": now_v.isoformat(),
        "now_rel_second": _rel_second(item, now_v),
        "seconds_to_deadline": max(0, int((item.deadline - now_v).total_seconds())),
        "extension_count": item.extension_count,
        "schedule_generation": item.schedule_gen,
        "status": item.status,
        "version": item.version,
        "leading_price": lead_price,
        "leader_wallet_id": db.get(Bid, leader_id).wallet_id if leader_id else None,
        "leader_name": (
            db.get(Wallet, db.get(Bid, leader_id).wallet_id).name if leader_id else None
        ),
        "active_bid_count": len(active),
        "winner_wallet_id": winner_wallet_id,
        "winner_name": winner_name,
        "sale_price": item.sale_price,
        "settled_at": item.settled_at.isoformat() if item.settled_at else None,
        "bids": bid_views,
        "extensions": [_extension_dict(ext, item) for ext in extensions],
    }


def list_items(db: Session, viewer_wallet_id: int | None) -> list[dict]:
    items = db.query(AuctionItem).order_by(AuctionItem.id).all()
    return [item_dict(db, it, viewer_wallet_id) for it in items]


def wallet_view(db: Session, wallet_id: int) -> dict:
    wallet = db.get(Wallet, wallet_id)
    if wallet is None:
        raise DomainError(404, "钱包不存在")
    frozen = _frozen_total(db, wallet_id)
    return {
        "id": wallet.id,
        "name": wallet.name,
        "balance": wallet.balance,
        "frozen_total": frozen,
        "available": wallet.balance - frozen,
        "is_host": wallet.is_host,
    }


def frozen_rows(db: Session, wallet_id: int) -> list[dict]:
    rows = db.execute(
        text(
            """
            SELECT b.id AS bid_id, b.item_id, i.title AS item_title,
                   b.frozen_amount, b.accept_seq, b.status
            FROM bids b JOIN auction_items i ON i.id = b.item_id
            WHERE b.wallet_id = :w AND b.status = 'ACTIVE'
            ORDER BY b.accept_seq
            """
        ),
        {"w": wallet_id},
    ).mappings().all()
    return [dict(r) for r in rows]


def trade_rows(db: Session, wallet_id: int | None = None) -> list[dict]:
    q = text(
        """
        SELECT i.id AS item_id, i.title AS item_title, b.id AS bid_id,
               b.wallet_id, w.name AS wallet_name, b.filled_price AS sale_price,
               b.filled_at, sa.id AS settlement_attempt_id
        FROM auction_items i
        JOIN bids b ON b.id = i.winner_bid_id
        JOIN wallets w ON w.id = b.wallet_id
        JOIN settlement_attempts sa
          ON sa.item_id = i.id AND sa.phase = 'COMMITTED'
        WHERE i.status = 'SETTLED'
        """
        + (" AND b.wallet_id = :w " if wallet_id is not None else "")
        + " ORDER BY i.id"
    )
    params = {"w": wallet_id} if wallet_id is not None else {}
    rows = db.execute(q, params).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        d["filled_at"] = d["filled_at"].isoformat() if d["filled_at"] else None
        out.append(d)
    return out


def list_trades_all(db: Session) -> list[dict]:
    return trade_rows(db, None)
