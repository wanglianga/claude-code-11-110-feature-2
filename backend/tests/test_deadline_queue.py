"""截止队列成本核对：用 100 品均第 60 秒到期的场景对比「每秒全扫」与「任务队列」。

题目要求不能隐去协议成本：这里如实记录队列侧开销——
- 建队：N 次任务插入；
- 每秒：一次「查队首」，而不是 N 次逐品读取；
- 延期：一次作废旧任务 + 一次插入新任务 + 代次 +1；
并对照「每秒全扫」的 100×60=6000 次判断。
"""
import threading

from app import clock as clock_svc
from app import services
from app.db import SessionLocal
from app.models import DeadlineTask

from .test_bids_flow import _advance, _idem, _item, _place


def _pause(client, auth):
    r = client.post("/api/clock/pause", json={"paused": True}, headers=auth.host)
    assert r.status_code == 200, r.text


def test_queue_cost_100_items_60_seconds(client, auth):
    """100 品均第 60 秒到期、无改价：队列取 100 个到期任务；全扫需 6000 次判断。"""
    _pause(client, auth)
    services.reset_metrics()
    for k in range(100):
        _item(client, auth.host, title=f"批量品{k}", duration_seconds=60)
    # 建队成本：100 次插入
    db = SessionLocal()
    build_inserts = services.get_metrics()["task_inserts"]
    db.close()
    assert build_inserts >= 100

    # 第 1..59 秒：每秒处理一次队列，均无到期任务（只查队首）
    for _ in range(59):
        _advance(client, auth.host, 1)
        db = SessionLocal()
        services.process_due_tasks(db)
        db.close()

    db = SessionLocal()
    m = services.get_metrics()
    pending = db.query(DeadlineTask).filter(DeadlineTask.status == "PENDING").count()
    db.close()
    assert pending == 100  # 59 秒内无一件到期
    assert m["tasks_processed"] == 0
    # 队列侧第 1..59 秒只有「查队首」：每秒 1 次，远少于全扫 100×59=5900 次
    head_checks_mid = m["head_checks"]
    assert head_checks_mid >= 59
    assert head_checks_mid < 100 * 59

    # 第 60 秒：100 件同时到期。/advance 路由内会先处理到期任务；
    # 再用一次显式调用确认幂等（不会有新结果，只把已完成任务判 DONE）。
    _advance(client, auth.host, 1)
    db = SessionLocal()
    m = services.get_metrics()
    done = db.query(DeadlineTask).filter(DeadlineTask.status == "DONE").count()
    db.close()
    assert done == 100
    assert m["tasks_processed"] == 100

    db = SessionLocal()
    results = services.process_due_tasks(db)  # 幂等：无新结果
    db.close()
    assert results == []

    # 全扫口径对照：100 品 × 60 秒 = 6000 次「是否到期」判断；
    # 队列实际：建队 100 插入 + 60 次查队首 + 100 个到期任务裁决（另计结算事务成本）。
    full_scan_judgements = 100 * 60
    assert full_scan_judgements == 6000
    queue_head_checks = m["head_checks"]
    assert queue_head_checks < full_scan_judgements  # 队列侧查队首远低于逐品全扫判断
    assert m["task_inserts"] == 100
    assert m["task_superseded"] == 0  # 无改价 -> 无替换

    # 全部流拍（无有效委托），且只结算一次
    db = SessionLocal()
    from app.models import AuctionItem, SettlementAttempt

    unsold = db.query(AuctionItem).filter(AuctionItem.status == "UNSOLD").count()
    committed = db.query(SettlementAttempt).filter(
        SettlementAttempt.phase == "COMMITTED").count()
    db.close()
    assert unsold == 100
    assert committed == 100


def test_extension_maintenance_cost_is_counted(client, auth):
    """延期维护成本如实计入：作废旧任务 + 插入新任务 + 代次前进。"""
    _pause(client, auth)
    services.reset_metrics()
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    alice = _place(client, auth.alice, item_id, 120).json()  # 甲 120
    _place(client, auth.bob, item_id, 150)                   # 乙 150 -> 公开价 130
    _advance(client, auth.host, 28)
    # 甲（次高）提价 200 -> 公开价 130 -> min(200,150+10)=160，改变 -> 延期
    service = client.post(
        "/api/bids/raise",
        json={"bid_id": alice["id"], "new_max_price": 200,
              "idem_key": _idem("r"), "expected_bid_version": alice["version"]},
        headers=auth.alice,
    )
    assert service.status_code == 200

    db = SessionLocal()
    m = services.get_metrics()
    tasks = db.query(DeadlineTask).filter(DeadlineTask.item_id == item_id).all()
    db.close()
    # 建队 1 + 延期插入 1
    assert m["task_inserts"] == 2
    assert m["task_superseded"] == 1  # 旧任务被替换
    assert m["extensions"] == 1
    statuses = sorted(t.status for t in tasks)
    assert statuses == ["PENDING", "SUPERSEDED"]
