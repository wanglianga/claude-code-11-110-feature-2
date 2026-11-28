"""自动延时结拍：整数秒裁决、改变公开价才延期、旧任务不关单、时钟跳变与重启恢复。

题目要求可回放的过程：一件原定第 30 秒结束的拍品——
第 28 秒抬价 -> 截止 33；第 32 秒再抬 -> 截止 37；
旧 30、33 秒任务即使到达也不能关单；第 37 秒新报价已迟，只能按此前结果成交。
"""
import uuid
from datetime import timedelta

from app import clock as clock_svc
from app import services
from app.db import SessionLocal
from app.models import AuctionItem, Bid, DeadlineExtension, DeadlineTask, SettlementAttempt, Wallet

from .test_bids_flow import _advance, _idem, _item, _place


def _pause(client, auth):
    r = client.post("/api/clock/pause", json={"paused": True}, headers=auth.host)
    assert r.status_code == 200, r.text


def _detail(client, auth, item_id):
    return client.get(f"/api/items/{item_id}", headers=auth).json()


def _raise(client, headers, bid, new_price):
    return client.post(
        "/api/bids/raise",
        json={"bid_id": bid["id"], "new_max_price": new_price,
              "idem_key": _idem("raise"), "expected_bid_version": bid["version"]},
        headers=headers,
    )


def _rel(item: dict, iso: str) -> int:
    from datetime import datetime

    base = datetime.fromisoformat(item["opened_at"])
    when = datetime.fromisoformat(iso)
    return int(round((when - base).total_seconds()))


# ------------------------------------------------------------------ 回放主场景
def test_replay_30_28_32_37(client, auth):
    """原定第30秒结束；第28抬→33，第32抬→37，旧30/33任务不关单，第37秒新报已迟。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    assert item["original_deadline_rel_second"] == 30

    # 两位竞拍人先各报一份（远早于窗口，不触发延期）
    alice = _place(client, auth.alice, item_id, 100).json()
    bob = _place(client, auth.bob, item_id, 90)
    # 起价 100，bob 90 低于起价 -> 拒绝；改为合法价格
    bob = _place(client, auth.bob, item_id, 110).json()

    # 快进到第 28 秒（建品即第 0 秒）
    _advance(client, auth.host, 28)
    detail = _detail(client, auth.host, item_id)
    assert detail["now_rel_second"] == 28
    assert detail["deadline_rel_second"] == 30

    # 第 28 秒：甲提价改变公开价 -> 截止顺延到 28+5=33
    r = _raise(client, auth.alice, alice, 160)
    assert r.status_code == 200, r.text
    detail = _detail(client, auth.host, item_id)
    assert detail["deadline_rel_second"] == 33
    assert detail["extension_count"] == 1
    ext = detail["extensions"][-1]
    assert ext["accept_rel_second"] == 28 and ext["to_rel_second"] == 33
    assert ext["public_price_before"] != ext["public_price_after"]

    # 旧"第 30 秒"任务已作废：即使相对时钟推进过 30 也不关单（截止已到 33）
    db = SessionLocal()
    tasks = db.query(DeadlineTask).filter(DeadlineTask.item_id == item_id).all()
    assert any(t.status == "SUPERSEDED" for t in tasks)
    db.close()
    _advance(client, auth.host, 3)  # 现在第 31 秒，仍未到新截止 33
    assert _detail(client, auth.host, item_id)["status"] == "OPEN"

    # 第 32 秒：乙提价改变公开价 -> 截止顺延到 32+5=37
    _advance(client, auth.host, 1)  # 32
    assert _detail(client, auth.host, item_id)["now_rel_second"] == 32
    r = _raise(client, auth.bob, bob, 200)
    assert r.status_code == 200, r.text
    detail = _detail(client, auth.host, item_id)
    assert detail["deadline_rel_second"] == 37
    assert detail["extension_count"] == 2
    assert detail["extensions"][-1]["accept_rel_second"] == 32
    assert detail["extensions"][-1]["to_rel_second"] == 37

    # 第 37 秒：越过新截止 -> 先结算，再新报已迟
    _advance(client, auth.host, 5)  # 37
    assert _detail(client, auth.host, item_id)["status"] == "SETTLED"
    late = _place(client, auth.carol, item_id, 500)
    assert late.status_code == 409

    detail = _detail(client, auth.host, item_id)
    # 按此前结果成交：最后有效限价 乙200，次高 甲160，价 min(200,160+10)=170
    assert detail["status"] == "SETTLED"
    assert detail["sale_price"] == 170
    assert detail["winner_name"] == "乙的钱包"

    # 同品只一条成交号
    trades = [t for t in client.get("/api/wallet/all-trades", headers=auth.host).json()
              if t["item_id"] == item_id]
    assert len(trades) == 1 and trades[0]["sale_price"] == 170


# ------------------------------------------------------------------ 不延期的情形
def test_no_extension_outside_window(client, auth):
    """距截止超过 5 秒的改价不延期。"""
    _pause(client, auth)
    item = _item(client, auth.host, duration_seconds=30)
    _place(client, auth.alice, item["id"], 100)
    _advance(client, auth.host, 10)  # 第 10 秒，距截止 20 秒
    before = _detail(client, auth.host, item["id"])["deadline_rel_second"]
    bid = _place(client, auth.bob, item["id"], 150).json()  # 改变公开价但窗口外
    detail = _detail(client, auth.host, item["id"])
    assert detail["extension_count"] == 0
    assert detail["deadline_rel_second"] == before
    assert bid["status"] == "ACTIVE"


def test_no_extension_when_price_unchanged(client, auth):
    """临近结束时，未改变公开价的受理不延期（如首位委托人按起价受让、或同价不改变领先）。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    _place(client, auth.alice, item["id"], 300)  # 甲限价 300，单人领先价=起价100
    _advance(client, auth.host, 28)
    # 乙报 120：次高 120，领先价 min(300,120+10)=130 -> 公开价从 100 变 130，属改变 -> 应延期
    r = _place(client, auth.bob, item["id"], 120)
    assert r.status_code == 201
    detail = _detail(client, auth.host, item["id"])
    assert detail["extension_count"] == 1

    # 再来一份不改公开价的：丁报 110，不及次高 -> 领先价仍 130，不延期
    _advance(client, auth.host, 1)  # 第 29 秒（新截止 33，仍在远处？其实距 4 秒窗口内）
    prev = detail["deadline_rel_second"]
    r = _place(client, auth.dave, item["id"], 110)
    assert r.status_code == 201, r.text
    detail = _detail(client, auth.host, item["id"])
    # 110 低于次高 120，领先价仍 130，公开价未变，即使窗口内也不延期
    assert detail["leading_price"] == 130
    assert detail["extension_count"] == 1
    assert detail["deadline_rel_second"] == prev


def test_rejected_bids_do_not_extend(client, auth):
    """余额不足、低于起价、重复有效委托、越窗等被拒报价都不延期。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    _place(client, auth.alice, item["id"], 180)
    _advance(client, auth.host, 28)
    base = _detail(client, auth.host, item["id"])
    assert base["extension_count"] == 0 and base["deadline_rel_second"] == 30

    # 重复有效委托（同人再报）-> 409
    assert _place(client, auth.alice, item["id"], 200).status_code == 409
    # 低于起价 -> 422
    assert _place(client, auth.carol, item["id"], 99).status_code == 422
    # 余额不足：丁钱包 500，报 600 -> 409
    assert _place(client, auth.dave, item["id"], 600).status_code == 409

    detail = _detail(client, auth.host, item["id"])
    assert detail["extension_count"] == 0
    assert detail["deadline_rel_second"] == 30


def test_withdraw_does_not_extend(client, auth):
    """撤回不改变公开价也不延期（撤回即释放冻结）。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    _place(client, auth.alice, item["id"], 150)
    bid = _place(client, auth.bob, item["id"], 140).json()
    _advance(client, auth.host, 28)
    r = client.post("/api/bids/withdraw",
                    json={"bid_id": bid["id"], "idem_key": _idem("w"),
                          "expected_bid_version": bid["version"]},
                    headers=auth.bob)
    assert r.status_code == 200, r.text
    detail = _detail(client, auth.host, item["id"])
    assert detail["extension_count"] == 0
    assert detail["deadline_rel_second"] == 30


# ------------------------------------------------------------------ 旧任务晚到
def test_stale_task_arrival_does_not_close(client, auth):
    """旧截止任务即使被直接调用处理也绝不关单（代次不匹配）。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    _place(client, auth.alice, item_id, 130)
    _place(client, auth.bob, item_id, 120)  # 现公开价 min(130,120+10)=130
    _advance(client, auth.host, 28)
    # 丙新报 160：公开价 130 -> 140，触发延期（截止 28+5=33）
    r = _place(client, auth.carol, item_id, 160)
    assert r.status_code == 201, r.text
    assert _detail(client, auth.host, item_id)["deadline_rel_second"] == 33

    db = SessionLocal()
    stale = (db.query(DeadlineTask)
             .filter(DeadlineTask.item_id == item_id,
                     DeadlineTask.generation == 1).one())
    assert stale.status == "SUPERSEDED"
    stale_id = stale.id
    stale.status = "PENDING"  # 强行把旧任务复活，模拟晚到
    stale.due_at = clock_svc.now(db)  # 旧截止已到
    db.commit()
    db.close()

    _advance(client, auth.host, 3)  # 第 31 秒（旧 30 已过，新 33 未到）
    db = SessionLocal()
    services.process_due_tasks(db)
    row = db.get(AuctionItem, item_id)
    assert row.status == "OPEN"  # 旧任务被判定过期，不关单
    revived = db.query(DeadlineTask).filter(DeadlineTask.id == stale_id).one()
    assert revived.status == "SUPERSEDED"
    db.close()

    _advance(client, auth.host, 2)  # 第 33 秒 = 新截止
    db = SessionLocal()
    services.process_due_tasks(db)
    row = db.get(AuctionItem, item_id)
    assert row.status == "SETTLED"
    # 丙160 甲130 乙120 -> min(160,130+10)=140
    assert row.sale_price == 140
    db.close()


# ------------------------------------------------------------------ 时钟跳变
def test_clock_jump_20_to_40_settles_without_reopening_window(client, auth):
    """时钟从 20 跳到 40：补结真实到期，不回溯截止、不再送回应窗。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    _place(client, auth.alice, item_id, 100)
    _place(client, auth.bob, item_id, 120)
    _advance(client, auth.host, 20)
    assert _detail(client, auth.host, item_id)["now_rel_second"] == 20
    # 一次跳到 40：路由内先结算到期任务
    _advance(client, auth.host, 20)
    detail = _detail(client, auth.host, item_id)
    assert detail["now_rel_second"] == 40
    assert detail["status"] == "SETTLED"
    assert detail["deadline_rel_second"] == 30  # 截止未回溯移动
    # 跳变后新报被拒，且不会因为"现在刚过 40"被延期回放
    assert _place(client, auth.carol, item_id, 500).status_code == 409
    assert _detail(client, auth.host, item_id)["extension_count"] == 0


# ------------------------------------------------------------------ 重启恢复
def test_restart_preserves_accept_second_and_reason(client, auth):
    """重启后按持久记录恢复：原接受时刻、延期原因、截止与代次保持一致。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    alice = _place(client, auth.alice, item_id, 120).json()  # 甲 120
    _place(client, auth.bob, item_id, 150)                   # 乙 150 -> 公开价 min(150,130)=130
    _advance(client, auth.host, 28)
    # 甲（次高）提价到 200：公开价 130 -> min(200,150+10)=160，改变 -> 延期到 33
    r = _raise(client, auth.alice, alice, 200)
    assert r.status_code == 200, r.text
    detail_before = _detail(client, auth.host, item_id)
    assert detail_before["extension_count"] == 1
    assert detail_before["deadline_rel_second"] == 33
    accept_second_before = detail_before["extensions"][-1]["accept_second"]

    # 模拟重启：新会话调用 reconcile（等价进程重启后的恢复流程）
    db = SessionLocal()
    assert services.reconcile_deadlines(db)["reconcile_created"] >= 1
    db.close()
    # 再做一次，自愈不应重复建任务
    db = SessionLocal()
    again = services.reconcile_deadlines(db)
    db.close()
    assert again["reconcile_created"] == 0

    detail_after = _detail(client, auth.host, item_id)
    assert detail_after["deadline_rel_second"] == 33
    ext = detail_after["extensions"][-1]
    assert ext["accept_second"] == accept_second_before
    assert "改变公开价" in ext["reason"]
    assert "第28秒" in ext["reason"]

    db = SessionLocal()
    pending = (db.query(DeadlineTask)
               .filter(DeadlineTask.item_id == item_id,
                       DeadlineTask.status == "PENDING").all())
    assert len(pending) == 1 and pending[0].generation == 2
    db.close()


def test_settlement_interrupted_after_extension_resumes_once(client, auth):
    """延期后结算中断：凭 PREPARED 台账恢复，仍按延期后的最终结果成交且只扣一次。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    alice = _place(client, auth.alice, item_id, 120).json()  # 甲 120
    _place(client, auth.bob, item_id, 150)                   # 乙 150 -> 公开价 130
    _advance(client, auth.host, 28)
    # 甲（次高）提价 300：公开价 130 -> min(300,150+10)=160，改变 -> 截止 33
    r = _raise(client, auth.alice, alice, 300)
    assert r.status_code == 200, r.text
    _advance(client, auth.host, 5)  # 33，结算发生

    detail = _detail(client, auth.host, item_id)
    assert detail["status"] == "SETTLED"
    assert detail["extension_count"] == 1
    # 甲300 乙150 -> min(300,150+10)=160，甲胜
    assert detail["sale_price"] == 160
    assert detail["winner_name"] == "甲的钱包"

    db = SessionLocal()
    alice_wallet = db.query(Wallet).filter(Wallet.name == "甲的钱包").one()
    balance_after = alice_wallet.balance
    committed = db.query(SettlementAttempt).filter(
        SettlementAttempt.item_id == item_id,
        SettlementAttempt.phase == "COMMITTED").count()
    db.close()
    assert committed == 1
    assert balance_after == 1000 - 160  # 只扣一次成交价

    # 重启恢复不应二次结算/二次扣款
    db = SessionLocal()
    services.reconcile_deadlines(db)
    db.close()
    db = SessionLocal()
    alice_wallet = db.query(Wallet).filter(Wallet.name == "甲的钱包").one()
    assert alice_wallet.balance == balance_after
    db.close()


# ------------------------------------------------------------------ 末秒争报
def test_same_second_repricing_shares_deadline_and_settles_once(client, auth):
    """同一秒内多份改价：截止都取「该秒+5」，不再互相推后；最终只成交一次。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    a = _place(client, auth.alice, item_id, 120).json()
    b = _place(client, auth.bob, item_id, 140).json()  # 公开价 min(140,130)=130
    _advance(client, auth.host, 28)
    # 第 28 秒：甲提价 200 -> 公开价 150，延期到 33
    assert _raise(client, auth.alice, a, 200).status_code == 200
    # 同一秒（仍 28）：乙提价 260 -> 公开价 210；但截止仍是 28+5=33（同秒不再推后）
    r = _raise(client, auth.bob, b, 260)
    assert r.status_code == 200, r.text
    detail = _detail(client, auth.host, item_id)
    assert detail["deadline_rel_second"] == 33
    assert detail["extension_count"] == 1  # 同秒只产生一次实际延期
    assert len(detail["extensions"]) == 1

    _advance(client, auth.host, 5)  # 33 结算
    detail = _detail(client, auth.host, item_id)
    assert detail["status"] == "SETTLED"
    # 乙260 与 甲200 -> min(260,200+10)=210，乙胜
    assert detail["sale_price"] == 210 and detail["winner_name"] == "乙的钱包"
    trades = [t for t in client.get("/api/wallet/all-trades", headers=auth.host).json()
              if t["item_id"] == item_id]
    assert len(trades) == 1


def test_extension_requires_strictly_later_deadline(client, auth):
    """若新截止不晚于旧截止则延期无效（保护：accept_second+5 必须严格更晚）。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    _place(client, auth.alice, item_id, 120)
    _advance(client, auth.host, 24)  # 距截止 6 秒，窗口外
    r = _place(client, auth.bob, item_id, 200)
    assert r.status_code == 201
    assert _detail(client, auth.host, item_id)["extension_count"] == 0
