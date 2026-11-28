"""服务端模拟时钟（整数秒裁决）。

- 单例行存于 clock_state；虚拟时间 = now_virtual(基准) + (真实时间 - anchor_real) * rate，
  暂停期间不推进。
- **裁决口径为整数秒**：对外 `now()` 一律向下取整到整秒，受理秒、截止比较、自动延期
  都基于同一个整秒刻度，避免亚秒抖动让「第 28 秒/第 30 秒」难以复核。
- 主持人可快进（advance），越过截止的拍品由截止任务队列补结，之后委托接口拒新报。
- 时钟只进不退，任何写操作都在事务内对该行 SELECT ... FOR UPDATE。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .models import ClockState

EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def floor_second(value: datetime) -> datetime:
    """向下取整到整秒（统一的裁决刻度）。"""
    return _aware(value).replace(microsecond=0)


def _row(db: Session, for_update: bool = False) -> ClockState:
    q = db.query(ClockState)
    if for_update:
        q = q.with_for_update()
    row = q.filter(ClockState.id == 1).one_or_none()
    if row is None:
        row = ClockState(
            id=1,
            now_virtual=EPOCH,
            paused=False,
            rate=1.0,
            anchor_real=datetime.now(timezone.utc),
        )
        db.add(row)
        db.flush()
    return row


def init_clock(db: Session) -> ClockState:
    return _row(db, for_update=True)


def _raw_now(db: Session, for_update: bool = False) -> datetime:
    row = _row(db, for_update)
    if row.paused:
        return _aware(row.now_virtual)
    real_now = datetime.now(timezone.utc)
    elapsed = (_aware(real_now) - _aware(row.anchor_real)).total_seconds() * row.rate
    return _aware(row.now_virtual) + timedelta(seconds=elapsed)


def now(db: Session, for_update: bool = False) -> datetime:
    """当前虚拟时间，向下取整到整秒（服务端裁决口径）。"""
    return floor_second(_raw_now(db, for_update))


def advance(db: Session, seconds: int) -> datetime:
    """主持人快进虚拟时钟（只进不退，按整秒推进）。"""
    row = _row(db, for_update=True)
    current = now(db)  # 先按现有参数算出当前虚拟时刻（整秒）
    row.now_virtual = current + timedelta(seconds=seconds)
    row.anchor_real = datetime.now(timezone.utc)
    db.flush()
    return _aware(row.now_virtual)


def set_paused(db: Session, paused: bool) -> datetime:
    row = _row(db, for_update=True)
    if row.paused == paused:
        return now(db)
    if paused:
        # 暂停：固化当前虚拟时刻（整秒）
        row.now_virtual = now(db)
        row.paused = True
        row.anchor_real = datetime.now(timezone.utc)
    else:
        # 恢复：从固化时刻继续
        row.paused = False
        row.anchor_real = datetime.now(timezone.utc)
    db.flush()
    return now(db)


def snapshot(db: Session) -> tuple[datetime, bool, float]:
    row = _row(db)
    return now(db), row.paused, row.rate
