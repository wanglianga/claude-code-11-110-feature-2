"""跨页一致性与末秒并发：刷新行情/详情/钱包/成交单得到同一结论。

模拟「刷新各页仍同一结论」：结算后从多个读接口取同一拍品的截止、成交价、
唯一成交号与钱包扣款，逐项核对一致；并验证末秒并发改价仍只成交一次。
"""
import threading
import uuid

from app.db import SessionLocal
from app.models import Bid, SettlementAttempt, Wallet

from .test_bids_flow import _advance, _idem, _item, _place


def _pause(client, auth):
    r = client.post("/api/clock/pause", json={"paused": True}, headers=auth.host)
    assert r.status_code == 200, r.text


def _raise(client, headers, bid, new_price):
    return client.post(
        "/api/bids/raise",
        json={"bid_id": bid["id"], "new_max_price": new_price,
              "idem_key": _idem("raise"), "expected_bid_version": bid["version"]},
        headers=headers,
    )


def test_refresh_all_pages_same_conclusion(client, auth):
    """延期+成交后，行情、详情、主持台、成交单、钱包五处读到的结论一致。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    alice = _place(client, auth.alice, item_id, 120).json()
    _place(client, auth.bob, item_id, 150)
    _advance(client, auth.host, 28)
    assert _raise(client, auth.alice, alice, 200).status_code == 200  # 公开价 130->160，截止 33
    _advance(client, auth.host, 5)  # 结算

    # 详情（多人视角）
    detail_alice = client.get(f"/api/items/{item_id}", headers=auth.alice).json()
    detail_host = client.get(f"/api/items/{item_id}", headers=auth.host).json()
    # 行情列表
    market = [i for i in client.get("/api/items", headers=auth.bob).json() if i["id"] == item_id][0]
    # 成交单
    trades = [t for t in client.get("/api/wallet/all-trades", headers=auth.host).json()
              if t["item_id"] == item_id]
    mine = [t for t in client.get("/api/wallet/trades", headers=auth.alice).json()
            if t["item_id"] == item_id]
    # 钱包
    wa = client.get("/api/wallet", headers=auth.alice).json()

    for view in (detail_alice, detail_host, market):
        assert view["status"] == "SETTLED"
        assert view["sale_price"] == 160
        assert view["winner_name"] == "甲的钱包"
        assert view["deadline_rel_second"] == 33
        assert view["original_deadline_rel_second"] == 30
        assert view["extension_count"] == 1
    assert len(trades) == 1 and trades[0]["sale_price"] == 160
    assert len(mine) == 1 and mine[0]["sale_price"] == 160
    # 甲按成交价 160 扣款，未用冻结退回；乙全额释放
    assert wa["balance"] == 1000 - 160 and wa["frozen_total"] == 0 and wa["available"] == 840
    wb = client.get("/api/wallet", headers=auth.bob).json()
    assert wb["balance"] == 1000 and wb["available"] == 1000

    db = SessionLocal()
    assert db.query(SettlementAttempt).filter(
        SettlementAttempt.item_id == item_id,
        SettlementAttempt.phase == "COMMITTED").count() == 1
    db.close()


def test_concurrent_last_second_reprice_single_settlement(client, auth):
    """末秒并发：两笔提价同秒争报，各自幂等且最终只成交一次。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    a = _place(client, auth.alice, item_id, 120).json()
    b = _place(client, auth.bob, item_id, 140).json()
    _advance(client, auth.host, 28)

    barrier = threading.Barrier(2)
    codes: list[int] = []
    lock = threading.Lock()

    def worker(headers, bid, price):
        barrier.wait()
        r = _raise(client, headers, bid, price)
        with lock:
            codes.append(r.status_code)

    t1 = threading.Thread(target=worker, args=(auth.alice, a, 200))
    t2 = threading.Thread(target=worker, args=(auth.bob, b, 260))
    t1.start(); t2.start(); t1.join(30); t2.join(30)

    # 两笔都是有效改价（各自能成功；即便其中一个因余额/版本问题被拒也不影响唯一成交）
    assert set(codes) <= {200, 409}
    assert 200 in codes

    _advance(client, auth.host, 6)  # 越过 33
    detail = client.get(f"/api/items/{item_id}", headers=auth.host).json()
    assert detail["status"] == "SETTLED"
    trades = [t for t in client.get("/api/wallet/all-trades", headers=auth.host).json()
              if t["item_id"] == item_id]
    assert len(trades) == 1

    db = SessionLocal()
    committed = db.query(SettlementAttempt).filter(
        SettlementAttempt.item_id == item_id,
        SettlementAttempt.phase == "COMMITTED").count()
    filled = db.query(Bid).filter(Bid.item_id == item_id, Bid.status == "FILLED").count()
    db.close()
    assert committed == 1
    assert filled == 1  # 唯一成交


def test_failed_retry_after_rejection_does_not_extend(client, auth):
    """失败后重试：先被拒（越窗/余额）不改变截止；重试成功且改价才延期。"""
    _pause(client, auth)
    item = _item(client, auth.host, start_price=100, increment=10, duration_seconds=30)
    item_id = item["id"]
    _place(client, auth.alice, item_id, 180)
    _advance(client, auth.host, 28)
    # 丁余额 500，报 600 被拒 -> 不延期
    assert _place(client, auth.dave, item_id, 600).status_code == 409
    assert client.get(f"/api/items/{item_id}", headers=auth.host).json()["extension_count"] == 0
    # 重试合法价 200：丁成最高，次高 180 -> 公开价 min(200,180+10)=190，从 100 变 190
    r = _place(client, auth.dave, item_id, 200)
    assert r.status_code == 201, r.text
    detail = client.get(f"/api/items/{item_id}", headers=auth.host).json()
    assert detail["leading_price"] == 190
    assert detail["extension_count"] == 1
