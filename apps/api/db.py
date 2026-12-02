"""存储层：SQLite（本地/CI，WAL + BEGIN IMMEDIATE）与 Postgres（生产）双后端。

契约 §7：生产 checkpoint 落 Postgres，禁止内存/本地文件作为生产路径。
SQLite 后端仅用于 dev/CI，config.validate() 会在 prod + sqlite 时 fail-fast。

给其他模块（kb/、plugins/）的鸭子类型接口：
    db.query(sql, params=()) -> list[dict]
    db.execute(sql, params=()) -> int
    db.scalar(sql, params=()) -> Any
    db.transaction() -> contextmanager  (BEGIN IMMEDIATE)
    db.now() -> str  (ISO8601 UTC 毫秒)
"""
from __future__ import annotations

import contextvars
import os
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import settings


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class SqliteDatabase:
    """线程安全 SQLite；写操作用 BEGIN IMMEDIATE 串行化，保证 claim 原子性。"""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        conn = self._conn()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _rows(self, cur: sqlite3.Cursor) -> list[dict]:
        return [dict(r) for r in cur.fetchall()]

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        cur = self._conn().execute(sql, tuple(params))
        return self._rows(cur)

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        cur = self._conn().execute(sql, tuple(params))
        row = cur.fetchone()
        return None if row is None else row[0]

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._write_lock:
            cur = self._conn().execute(sql, tuple(params))
            if cur.lastrowid and cur.rowcount and cur.lastrowid > 0 and sql.lstrip().upper().startswith("INSERT"):
                return int(cur.lastrowid)
            return int(cur.rowcount or 0)

    @contextmanager
    def transaction(self, lock_key: str | None = None) -> Iterator["SqliteDatabase"]:
        """BEGIN IMMEDIATE：同一时刻只有一个写事务，实现乐观锁与租约互斥。

        lock_key 供 PG 后端做 advisory lock；SQLite 靠全局写锁已等价，忽略即可。
        **可重入**：服务层在事务内调用会再开事务的辅助方法（如 claim → _emit_state → bus.append）
        时，只有最外层真正 BEGIN/COMMIT，内层直接复用，避免 "cannot start a transaction
        within a transaction"。
        """
        depth = getattr(self._local, "tx_depth", 0)
        with self._write_lock:
            conn = self._conn()
            if depth == 0:
                conn.execute("BEGIN IMMEDIATE")
            self._local.tx_depth = depth + 1
            try:
                yield self
            except BaseException:
                if depth == 0:
                    conn.execute("ROLLBACK")
                raise
            else:
                if depth == 0:
                    conn.execute("COMMIT")
            finally:
                self._local.tx_depth = depth

    def now(self) -> str:
        return now_iso()

    def exec_script(self, sql: str) -> None:
        with self._write_lock:
            self._conn().executescript(sql)

    def initialize(self, ddl_statements: list[str]) -> None:
        with self._write_lock:
            conn = self._conn()
            for stmt in ddl_statements:
                conn.execute(stmt)

    def close(self) -> None:
        """关闭本线程连接（Windows 下释放 sqlite 文件句柄，便于测试清理）。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


class PostgresDatabase:
    """生产后端。psycopg3 为可选依赖；prod 环境缺失时直接 fail-fast。

    采用 ConnectionPool 提升并发性能，并使用 FOR UPDATE SKIP LOCKED 在 claim 时跳过锁定。
    """

    def __init__(self, dsn: str, pool_max: int = 60):
        try:
            import psycopg  # type: ignore
            from psycopg.rows import dict_row  # type: ignore
            import psycopg_pool  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Postgres backend requires psycopg[binary]; install before prod deploy") from exc
        self._psycopg = psycopg
        self._connect_kwargs = {"dsn": dsn, "autocommit": True, "row_factory": dict_row}
        self.pool_max = pool_max
        self._write_lock = threading.RLock()
        self._pool = psycopg_pool.ConnectionPool(
            **self._connect_kwargs,
            min_size=1,
            max_size=pool_max,
            open=True
        )
        # 事务期间保存「当前连接」：psycopg_pool 的 connection() 返回的是上下文
        # 管理器，且若不显式复用，服务层在事务里调用 query/execute 会从池中再取
        # 一个连接，导致事务与 advisory lock 完全失效。
        self._tx_conn: contextvars.ContextVar[Any] = contextvars.ContextVar(
            "sciagent_pg_tx_conn", default=None)

    @staticmethod
    def _ph(sql: str) -> str:
        return sql.replace("?", "%s")

    def _connection(self):
        """事务内复用同一连接；事务外向池借一个连接（用 with 归还）。"""
        in_tx = self._tx_conn.get()
        if in_tx is not None:
            return nullcontext(in_tx)
        return self._pool.connection()

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self._connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(self._ph(sql), tuple(params))
                return [dict(r) for r in cur.fetchall()]
            finally:
                cur.close()

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        with self._connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(self._ph(sql), tuple(params))
                row = cur.fetchone()
                return None if row is None else list(row.values())[0]
            finally:
                cur.close()

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._write_lock:
            with self._connection() as conn:
                cur = conn.cursor()
                try:
                    cur.execute(self._ph(sql), tuple(params))
                    return int(cur.rowcount or 0)
                finally:
                    cur.close()

    @contextmanager
    def transaction(self, lock_key: str | None = None) -> Iterator["PostgresDatabase"]:
        """PG：事务内 advisory lock 保证 event_seq 分配与 claim 的互斥（A1 前置条件 2）。

        hashtext 把 lock_key 映射到 64 位锁空间；同一 run 的事件分配被串行化，
        避免 READ COMMITTED 下两个事务同时 MAX+1 撞主键。

        connection() 必须作为上下文管理器使用；事务期间把连接放进 ContextVar，
        让 query/scalar/execute 复用它，而不是从池里另取一个连接。
        """
        # 可重入：服务层在事务内再开事务时只增加深度，不新开连接
        if self._tx_conn.get() is not None:
            yield self
            return

        with self._pool.connection() as conn:
            with conn.transaction():
                if lock_key:
                    cur = conn.cursor()
                    try:
                        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
                    finally:
                        cur.close()
                token = self._tx_conn.set(conn)
                try:
                    yield self
                finally:
                    self._tx_conn.reset(token)

    def now(self) -> str:
        return now_iso()

    def get_current_connection_count(self) -> int:
        """获取当前池中的连接数量（用于监控）。"""
        return self._pool.num_connections()

    def get_idle_connection_count(self) -> int:
        """获取空闲连接数量。"""
        return self._pool.num_idle_connections()

    def initialize(self, ddl_statements: list[str]) -> None:
        with self._pool.connection() as conn:
            cur = conn.cursor()
            try:
                for stmt in ddl_statements:
                    cur.execute(self._ph(stmt))
            finally:
                cur.close()

    def close(self) -> None:
        self._pool.close()



def build_database() -> SqliteDatabase | PostgresDatabase:
    settings.validate()
    if settings.backend == "postgres":
        return PostgresDatabase(settings.db_dsn, settings.pg_pool_max)
    return SqliteDatabase(settings.sqlite_path())
