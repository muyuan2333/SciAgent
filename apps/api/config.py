"""SciLoop A3 平台后端配置（修订 r1 · A1 会签前置条件 4：fail-closed）。

生产路径强制 Postgres 16 + Redis 7；只有显式声明 SCILOOP_ENV ∈ {dev,test,ci} 才允许
SQLite 本地等价实现。**env 缺失 / 拼错 / staging / preprod 一律按生产处理并拒绝启动**，
杜绝「不配置就跑 = dev + 本地文件」的 fail-open。

契约 §7 / CR-A3-002；A1 会签意见 2026-11-06 00:14。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 仓库根：.../sciagent/apps/api/config.py -> parents[2] = sciagent
SCILOOP_ROOT = Path(os.getenv("SCILOOP_ROOT", Path(__file__).resolve().parents[2])).resolve()

DEV_ENVS = frozenset({"dev", "test", "ci"})


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env() -> str:
    """未显式声明时返回 '__unset__'（按生产处理，启动即拒），不做 dev 兜底。"""
    raw = os.getenv("SCILOOP_ENV")
    return "__unset__" if raw is None else raw.strip().lower()


@dataclass(frozen=True)
class Settings:
    env: str = field(default_factory=_env)
    # 不在配置里内置 sqlite DSN：dev/test/ci 由调用方显式给出；prod 必须 PG
    db_dsn: str = field(default_factory=lambda: os.getenv("SCILOOP_DB_DSN", ""))
    redis_url: str = field(default_factory=lambda: os.getenv("SCILOOP_REDIS_URL", ""))
    token_secret: str = field(default_factory=lambda: os.getenv("SCILOOP_TOKEN_SECRET", "dev-only-not-a-real-secret"))
    cors_origins: tuple[str, ...] = field(default_factory=lambda: tuple(
        x.strip() for x in os.getenv("SCILOOP_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")
        if x.strip()))
    # ---- A4 第三轮 `SCILOOP_*` 部署配置对齐表（逐条承接，不再 dead config）----
    stream_maxlen: int = field(default_factory=lambda: _int("SCILOOP_STREAM_MAXLEN", 20_000))  # 2×P50(16K)
    stream_ttl_seconds: int = field(default_factory=lambda: _int("SCILOOP_STREAM_TTL", 86_400))  # 24h，_publish 里真调 EXPIRE
    pg_pool_max: int = field(default_factory=lambda: _int("SCILOOP_PG_POOL_MAX", 120))  # app 120 / PG max_connections=150
    lease_ms: int = field(default_factory=lambda: _int("SCILOOP_LEASE_MS", 30_000))
    long_job_lease_ms: int = field(default_factory=lambda: _int("SCILOOP_LONG_JOB_LEASE_MS", 300_000))
    # A4 B2：心跳必须拆两档，单值 60s > 30s 短租约会把短任务全部误杀
    short_heartbeat_ms: int = field(default_factory=lambda: _int("SCILOOP_SHORT_HEARTBEAT_MS", 10_000))
    long_heartbeat_ms: int = field(default_factory=lambda: _int("SCILOOP_LONG_HEARTBEAT_MS", 60_000))
    heartbeat_interval_ms: int = field(default_factory=lambda: _int("SCILOOP_HEARTBEAT_MS", 60_000))  # 兼容别名=长档
    reap_interval_seconds: float = field(default_factory=lambda: float(os.getenv("SCILOOP_REAP_INTERVAL", "30.0")))
    reap_batch_limit: int = field(default_factory=lambda: _int("SCILOOP_REAP_LIMIT", 200))
    cancel_grace_seconds: float = field(default_factory=lambda: float(os.getenv("SCILOOP_CANCEL_GRACE", "30.0")))
    cancel_join_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("SCILOOP_JOIN_TIMEOUT", "45.0")))
    cancel_poll_seconds: float = field(default_factory=lambda: float(os.getenv("SCILOOP_CANCEL_POLL", "5.0")))
    max_concurrent_runs: int = field(default_factory=lambda: _int("SCILOOP_MAX_CONCURRENT_RUNS", 50))
    # A4 B3：200/h × 16k 事件 × 168h = 269GB，按 run_events 容量反推先压到 20
    max_runs_per_hour: int = field(default_factory=lambda: _int("SCILOOP_MAX_RUNS_PER_HOUR", 20))
    idempotency_ttl_seconds: int = field(default_factory=lambda: 24 * 3600)
    event_retention_days: int = field(default_factory=lambda: _int("SCILOOP_EVENT_RETENTION_DAYS", 7))
    # A1 建议取 min(事件窗口, checkpoint 窗口)：7d，且 checkpoint 保留上限 13 个/run
    checkpoint_retention_days: int = field(default_factory=lambda: _int("SCILOOP_CHECKPOINT_RETENTION_DAYS", 7))
    checkpoint_keep_recent: int = field(default_factory=lambda: _int("SCILOOP_CHECKPOINT_KEEP_RECENT", 13))
    # r3 批压缩：连续 llm.delta 帧数达到该值即落批行（16..32），压缩比 = 该值。
    llm_delta_batch_size: int = field(
        default_factory=lambda: _int("SCILOOP_LLM_DELTA_BATCH_SIZE", 32))
    # 磁盘护栏（A4 第一份 + 第三份 B3）
    event_max_bytes: int = field(default_factory=lambda: _int("SCILOOP_EVENT_MAX_BYTES", 128 * 1024 * 1024))
    min_free_gb: float = field(default_factory=lambda: float(os.getenv("SCILOOP_MIN_FREE_GB", "8.0")))
    log_max_bytes: int = field(default_factory=lambda: 8 * 1024 * 1024)   # 8MiB 滚动
    log_backup_count: int = field(default_factory=lambda: _int("SCILOOP_LOG_BACKUPS", 8))
    disk_pause_free_gb: float = field(default_factory=lambda: float(os.getenv("SCILOOP_DISK_PAUSE_GB", "5.0")))
    disk_kill_free_gb: float = field(default_factory=lambda: float(os.getenv("SCILOOP_DISK_KILL_GB", "2.0")))
    # 8h+ 常驻长任务
    longrun_hours: float = field(default_factory=lambda: float(os.getenv("SCILOOP_LONGRUN_HOURS", "8.5")))
    longrun_checkpoint_every: int = field(default_factory=lambda: _int("SCILOOP_LONGRUN_CHECKPOINT_EVERY", 300))
    # A1 副作用幂等：外部调用键
    step_idem_prefix: str = "step"

    def lease_for(self, kind: str) -> int:
        """A4 B2：长任务 300s，短任务 30s。"""
        from .services.jobs import LONG_JOB_KINDS
        return self.long_job_lease_ms if kind in LONG_JOB_KINDS else self.lease_ms

    def heartbeat_for(self, kind: str) -> int:
        """A4 B2：短 10s / 长 60s，恒 ≤ lease/3。"""
        from .services.jobs import LONG_JOB_KINDS
        return self.long_heartbeat_ms if kind in LONG_JOB_KINDS else self.short_heartbeat_ms

    @property
    def env_normalized(self) -> str:
        return self.env.strip().lower()

    @property
    def is_dev_or_ci(self) -> bool:
        return self.env_normalized in DEV_ENVS

    @property
    def is_prod(self) -> bool:
        """非白名单环境值（含缺失、staging、preprod、带空格）一律按生产处理。"""
        return not self.is_dev_or_ci

    @property
    def backend(self) -> str:
        d = self.db_dsn.lower()
        if d.startswith("postgres://") or d.startswith("postgresql://"):
            return "postgres"
        if d.startswith("sqlite:///"):
            return "sqlite"
        return "unknown"

    def sqlite_path(self) -> str:
        if not self.db_dsn:
            return str(SCILOOP_ROOT / ".scratch" / "a3" / "sciloop.db")
        return self.db_dsn[len("sqlite:///"):] if self.db_dsn.startswith("sqlite:///") else self.db_dsn[10:]

    def validate(self) -> None:
        """fail-closed：生产禁止把 checkpoint 存内存/本地文件，且不允许自动降级。"""
        if self.env == "__unset__":
            raise RuntimeError(
                "SCILOOP_ENV is not set. Declare one of dev|test|ci explicitly; "
                "unset is treated as production and refuses to start (fail-closed)")
        if self.env_normalized not in DEV_ENVS and self.env_normalized not in ("prod", "production"):
            raise RuntimeError(
                f"unknown SCILOOP_ENV={self.env!r}; only dev|test|ci|prod|production are accepted")
        if self.is_prod:
            if self.backend != "postgres":
                raise RuntimeError(
                    "production requires Postgres DSN; sqlite is a dev/CI-only backend "
                    "(checkpoint must not live in a local file in production)")
            if not self.redis_url:
                raise RuntimeError("production requires SCILOOP_REDIS_URL (Redis 7 event stream)")
            if self.token_secret.startswith("dev-only"):
                raise RuntimeError("production requires a real SCILOOP_TOKEN_SECRET")
        else:
            if self.backend == "postgres" and not self.db_dsn:
                raise RuntimeError("empty DSN")
        if "*" in self.cors_origins:
            raise RuntimeError("wildcard CORS origin is forbidden")
        if not (16 <= self.llm_delta_batch_size <= 32):
            raise RuntimeError(
                f"SCILOOP_LLM_DELTA_BATCH_SIZE must be 16..32, got {self.llm_delta_batch_size}")
        if self.db_dsn and self.backend == "unknown":
            raise RuntimeError(f"unsupported SCILOOP_DB_DSN: {self.db_dsn!r}")

    def describe(self) -> dict:
        return {"env": self.env_normalized, "backend": self.backend,
                "checkpointer": "PostgresSaver" if self.backend == "postgres" else "SqliteSaver(dev-only)",
                "event_authority": "run_events(PG)" if self.backend == "postgres" else "run_events(sqlite/dev)",
                "redis_stream": bool(self.redis_url)}


settings = Settings()
