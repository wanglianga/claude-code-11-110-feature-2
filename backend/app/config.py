"""应用配置（全部为本地虚构环境，不含任何真实支付/拍卖配置）。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUCTION_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg2://ccdev:ccdev@127.0.0.1:5432/auction_dev"
    jwt_secret: str = "dev-only-insecure-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 12

    # 行锁等待上限（毫秒），超时后友好失败，由调用方决定是否重试
    lock_timeout_ms: int = 30_000
    # 截止任务队列的轮询间隔（真实毫秒）；只做「查队首」，不逐品扫描
    sweep_interval_ms: int = 250
    # 临近结束自动延期：距截止不超过该秒数、且改变公开价的有效委托才延期到接受秒+该秒数
    extension_enabled: bool = True
    extension_window_seconds: int = 5
    # 打开调试钩子（测试环境开启：崩溃注入、提交前停滞）
    debug: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
