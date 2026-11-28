"""FastAPI 入口：建表、模拟时钟初始化、后台结算扫描与异常统一处理。"""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from . import clock as clock_svc
from . import services
from .config import get_settings
from .db import SessionLocal, engine
from .errors import DomainError
from .models import Base
from .routers import auth, bids, clock, debug, items, wallet
from .seed import seed_all

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("auction")

settings = get_settings()


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    _apply_migrations()
    # 接受序号全局序列
    with engine.begin() as conn:
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS accept_seq_seq START 1"))
    db = SessionLocal()
    try:
        clock_svc.init_clock(db)
        db.commit()
        seed_all(db)
        # 重启后对齐持久记录：补建截止任务、续做中断结算
        services.reconcile_deadlines(db)
    finally:
        db.close()


def _apply_migrations() -> None:
    """增量列迁移：兼容既有库（create_all 不会给旧表补列）。"""
    stmts = [
        "ALTER TABLE auction_items ADD COLUMN IF NOT EXISTS opened_at TIMESTAMPTZ",
        "ALTER TABLE auction_items ADD COLUMN IF NOT EXISTS original_deadline TIMESTAMPTZ",
        "ALTER TABLE auction_items ADD COLUMN IF NOT EXISTS schedule_gen INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE auction_items ADD COLUMN IF NOT EXISTS extension_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE bids ADD COLUMN IF NOT EXISTS accept_second TIMESTAMPTZ",
        # 老数据回填：把现有截止视为原定截止、上拍时刻取建品时刻
        "UPDATE auction_items SET original_deadline = deadline WHERE original_deadline IS NULL",
        "UPDATE auction_items SET opened_at = date_trunc('second', created_at) WHERE opened_at IS NULL",
        "UPDATE bids SET accept_second = date_trunc('second', created_at) WHERE accept_second IS NULL",
    ]
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))


_stop_sweep = threading.Event()


def _sweep_loop() -> None:
    """截止任务队列处理器：只查队首到期任务，到点补结；不逐品扫描未结拍品。"""
    while not _stop_sweep.wait(settings.sweep_interval_ms / 1000):
        db = SessionLocal()
        try:
            services.process_due_tasks(db)
        except Exception:  # noqa: BLE001 — 队列线程不能因单次异常退出
            db.rollback()
            logger.exception("截止任务处理异常，将在下轮重试")
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    thread = threading.Thread(target=_sweep_loop, name="settle-sweep", daemon=True)
    thread.start()
    yield
    _stop_sweep.set()


app = FastAPI(
    title="社团积分模拟竞拍平台",
    description="本地虚构资料、积分无现金价值；限价仅委托人本人可见，主持人不可偷看。",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(DomainError)
async def domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "auction-sim"}


app.include_router(auth.router)
app.include_router(clock.router)
app.include_router(items.router)
app.include_router(bids.router)
app.include_router(wallet.router)
if settings.debug:
    app.include_router(debug.router)
