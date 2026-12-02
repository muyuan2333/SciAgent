"""事件总线：v1 冻结的 9 种事件 + v1.1 新增 6 种。

生产路径：Redis Stream（XADD/XREAD，MAXLEN 裁剪 + TTL 保留窗口）。
本地/CI：SQLite `run_events` 表，联合主键 (run_id,event_id) 保证严格单调且不重复。
两种后端都遵循「至少一次投递 + 消费端按 (run_id,event_id) 去重」，且**逐条 flush，禁止聚合后再发**。
"""
from __future__ import annotations

import json
import threading
import uuid
from typing import Any, Iterator

from .config import settings
from .db import SqliteDatabase, now_iso

# ---- 冻结基线 v1（一字不改，CI 会校验） ----
V1_EVENT_TYPES: tuple[str, ...] = (
    "run.started", "node.started", "node.finished", "llm.delta", "tool.call",
    "tool.result", "hitl.request", "run.finished", "run.error",
)

# ---- v1.1 仅追加 ----
V11_EVENT_TYPES: tuple[str, ...] = (
    "stage.changed", "job.progress", "citation.resolved", "format.issue",
    "task.state", "audit.recorded",
)

ALL_EVENT_TYPES: tuple[str, ...] = V1_EVENT_TYPES + V11_EVENT_TYPES

EVENT_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS run_events (
        run_id      TEXT NOT NULL,
        event_id    INTEGER NOT NULL,
        event_id_end INTEGER,          -- r3 批压缩末帧 id；NULL 表示未压缩（一帧一行）
        type        TEXT NOT NULL,
        node        TEXT,
        ts          TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        trace_id    TEXT,
        PRIMARY KEY (run_id, event_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_events_run_ts ON run_events(run_id, event_id)",
    """CREATE TABLE IF NOT EXISTS event_cursors (
        tenant_id TEXT NOT NULL, consumer TEXT NOT NULL, run_id TEXT NOT NULL,
        last_event_id INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, consumer, run_id)
    )""",
    """CREATE TABLE IF NOT EXISTS event_keys (
        run_id TEXT NOT NULL, event_key TEXT NOT NULL, event_id INTEGER NOT NULL,
        PRIMARY KEY (run_id, event_key)
    )""",
]


class EventValidationError(ValueError):
    pass


def validate_event(event_type: str, payload: Any) -> None:
    if event_type not in ALL_EVENT_TYPES:
        raise EventValidationError(f"unknown event type: {event_type}")
    if not isinstance(payload, dict):
        raise EventValidationError("payload must be an object")


class EventBus:
    """SQLite 权威日志 + 可选 Redis Stream 生产投递。

    r3 变更：`llm.delta` 帧按 (run_id, node) 攒批写入同一行（`event_id_end` 标记末帧），
    其余事件仍一帧一行。**event_id 的分配粒度不变——仍是逐帧、连续、单调**，因此
    `Last-Event-ID` 续推、去重键 `(run_id,event_id)`、SSE 逐帧 flush 三个 v1 不变量
    一个都没动；变的只是「几帧共用一行」的持久化密度。
    """

    def __init__(self, db: SqliteDatabase, redis_client: Any = None,
                 on_publish_error: Any = None):
        self.db = db
        self.redis = redis_client
        self._lock = threading.RLock()
        self.publish_failures = 0
        self.on_publish_error = on_publish_error
        # run_id -> {node, frames, first_id, last_id, first_ts, first_trace}
        self._batches: dict[str, dict] = {}
        db.initialize(EVENT_DDL)

    @property
    def _batch_size(self) -> int:
        """r3 批大小，16..32（由 config validate() 兜底）。"""
        try:
            return max(16, min(32, int(settings.llm_delta_batch_size)))
        except (TypeError, ValueError, AttributeError):
            return 32

    # ---------- 生产 ----------
    def _buffer_frame(self, run_id: str, node: str, event_id: int, ts: str,
                      payload: dict, trace_id: str) -> None:
        """把一帧塞进 (run_id, node) 的待写批；满批 / 换 node 时自动落盘。"""
        batch_size = self._batch_size
        b = self._batches.get(run_id)
        if b is not None and (b["node"] != node or len(b["frames"]) >= batch_size):
            self._flush_batch(run_id)
            b = None
        if b is None:
            b = {"run_id": run_id, "node": node, "frames": [],
                 "first_id": event_id, "last_id": event_id,
                 "first_ts": ts, "first_trace": trace_id}
            self._batches[run_id] = b
        b["frames"].append({"event_id": event_id, "ts": ts, "delta": payload})
        b["last_id"] = event_id
        if len(b["frames"]) >= batch_size:
            self._flush_batch(run_id)

    def _flush_batch(self, run_id: str) -> None:
        """把待写批落成一行 `run_events`；批行可被后续追加帧原地覆盖（ON CONFLICT）。

        r3：如果批次里只有一个 frame，按单行写（event_id_end=NULL）；
        如果多个 frame，才按批行写（event_id_end=last_id）。
        """
        b = self._batches.pop(run_id, None)
        if b is None or not b["frames"]:
            return
        if len(b["frames"]) == 1:
            # 单帧，按单行写
            f = b["frames"][0]
            self.db.execute(
                "INSERT INTO run_events(run_id,event_id,event_id_end,type,node,ts,payload_json,trace_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (run_id, f["event_id"], None, "llm.delta", b["node"], b["first_ts"],
                 json.dumps({"delta": f.get("delta", {})}, ensure_ascii=False), b["first_trace"]))
        else:
            # 多帧，按批行写
            self.db.execute(
                "INSERT INTO run_events(run_id,event_id,event_id_end,type,node,ts,payload_json,trace_id) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(run_id,event_id) DO UPDATE SET "
                "event_id_end=EXCLUDED.event_id_end, payload_json=EXCLUDED.payload_json",
                (run_id, b["first_id"], b["last_id"], "llm.delta", b["node"], b["first_ts"],
                 json.dumps({"deltas": b["frames"]}, ensure_ascii=False), b["first_trace"]))

    def _insert_single(self, run_id: str, event_type: str, node: str, event_id: int,
                       ts: str, payload: dict, trace_id: str) -> None:
        self.db.execute(
            "INSERT INTO run_events(run_id,event_id,event_id_end,type,node,ts,payload_json,trace_id) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (run_id, event_id, None, event_type, node, ts,
             json.dumps(payload, ensure_ascii=False), trace_id))

    def _ensure_flushed(self, run_id: str) -> None:
        """读路径的「落盘栅栏」：内存里的帧对权威日志不可见，先刷下去。"""
        if self._batches.get(run_id) is not None:
            self._flush_batch(run_id)

    def flush(self, run_id: str | None = None) -> None:
        """显式刷掉待写批（run_id 省略则刷全部）。外部可用在 run 终态 / 断连前兜底。"""
        with self._lock:
            keys = [run_id] if run_id is not None else list(self._batches)
        for k in keys:
            self._flush_batch(k)

    def _replay_event(self, run_id: str, event_id: int) -> dict:
        """幂等生产：按 (run_id, event_id) 重放已落盘的某一帧（批行需展开）。"""
        rows = self.db.query(
            "SELECT * FROM run_events WHERE run_id=? AND event_id <= ? "
            "  AND (event_id_end IS NULL OR event_id_end >= ?) ORDER BY event_id DESC LIMIT 1",
            (run_id, event_id, event_id))
        if not rows:
            return {}
        for ev in self._expand(rows[0], event_id - 1):
            if ev["event_id"] == event_id:
                return ev
        return {}

    def append(self, run_id: str, event_type: str, node: str, payload: dict,
               trace_id: str | None = None, tenant_id: str = "", event_key: str | None = None) -> dict:
        """分配单调 event_id（逐帧，由 event_seq 原子 +N），写权威日志，再逐帧投递到 Redis Stream。

        r3：`llm.delta` 先进内存批，攒够 `llm_delta_batch_size` 帧（或遇到非 llm.delta 事件、
        显式 flush）才落 `run_events` 一行；其余事件仍一帧一行、`event_id_end = NULL`。
        返回的 event dict 与 Redis 投递仍**逐帧**进行，event_id 是帧自己的 id。

        event_key 用于幂等生产：同一 (run_id,event_key) 只写一次（契约 §2.2）。
        """
        validate_event(event_type, payload)
        key = event_key or uuid.uuid4().hex
        tid = trace_id or uuid.uuid4().hex[:16]
        ts = now_iso()
        with self.db.transaction(lock_key=f"events:{run_id}"):
            if key:
                existing = self.db.query(
                    "SELECT event_id FROM event_keys WHERE run_id=? AND event_key=?", (run_id, key))
                if existing:
                    return self._replay_event(run_id, existing[0]["event_id"])
            # 原子序列：UPSERT ... RETURNING，PG 下也不存在 MAX+1 的并发撞键（A1 前置条件 2）
            rows = self.db.query(
                "INSERT INTO event_seq(run_id,last_event_id) VALUES(?,1) "
                "ON CONFLICT(run_id) DO UPDATE SET last_event_id=last_event_id+1 "
                "RETURNING last_event_id", (run_id,))
            next_id = int(rows[0]["last_event_id"]) if rows else int(self.db.scalar(
                "SELECT last_event_id FROM event_seq WHERE run_id=?", (run_id,)) or 1)
            if event_type == "llm.delta":
                self._buffer_frame(run_id, node, next_id, ts, payload, tid)
            else:
                # 低频事件到来：先落盘该 run 攒着的 llm.delta 批，再自己单独一行
                self._flush_batch(run_id)
                self._insert_single(run_id, event_type, node, next_id, ts, payload, tid)
            if key:
                self.db.execute("INSERT OR IGNORE INTO event_keys(run_id,event_key,event_id) VALUES(?,?,?)",
                                (run_id, key, next_id))
        event = {"event_id": next_id, "run_id": run_id, "ts": ts, "node": node,
                 "type": event_type, "payload": payload, "trace_id": tid}
        self._publish(run_id, event)
        return event

    def _publish(self, run_id: str, event: dict) -> None:
        """生产路径：Redis Stream XADD + MAXLEN 裁剪 + TTL 过期。逐帧投递，不做任何聚合。

        A1 增量同步缺陷修复：异常不再静默吞掉 —— 记失败计数并回调告警，
        /healthz 与 /metrics 暴露 sse_publish_failures（A10 要求）。

        A4 B3 补齐：`stream_ttl_seconds` 之前只声明未使用，这里真调 EXPIRE。由于
        XADD 不自动过期整个 stream，每次投递都刷新 TTL（幂等，重设无害）。
        """
        if self.redis is None:
            return
        key = self.stream_key(run_id)
        try:
            self.redis.xadd(
                key,
                {"data": json.dumps(event, ensure_ascii=False)},
                maxlen=settings.stream_maxlen, approximate=True,
            )
            # 每次投递都刷新 TTL（幂等），避免 stream 因无 TTL 无限增长
            self.redis.expire(key, settings.stream_ttl_seconds)
        except Exception as exc:
            with self._lock:
                self.publish_failures += 1
            if self.on_publish_error is not None:
                try:
                    self.on_publish_error(run_id, event["event_id"], type(exc).__name__)
                except Exception:
                    pass
            # 权威日志已在 DB，SSE 兜底回放仍不丢；但故障必须可见

    @staticmethod
    def stream_key(run_id: str) -> str:
        return f"sciloop:events:{run_id}"

    # ---------- 消费 ----------
    @staticmethod
    def _expand(row: dict, after_event_id: int = 0) -> list[dict]:
        """把批行展开成逐帧 dict；`after_event_id` 之前的帧直接丢弃（续推/分页用）。"""
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        deltas = payload.get("deltas") if isinstance(payload, dict) else None
        if not deltas:
            # 未压缩的一帧一行，原样返回
            return [EventBus._decode(row)] if int(row["event_id"]) > after_event_id else []
        out: list[dict] = []
        base = EventBus._decode(row)
        for d in deltas:
            if not isinstance(d, dict):
                continue
            eid = int(d.get("event_id", 0))
            if eid <= after_event_id:
                continue
            ev = dict(base)
            ev["event_id"] = eid
            ev["ts"] = d.get("ts", base["ts"])
            ev["payload"] = {"delta": d.get("delta")}
            out.append(ev)
        return out

    def read_after(self, run_id: str, after_event_id: int = 0, limit: int = 200) -> list[dict]:
        """r3：按 `event_id_end > n OR (event_id > n AND event_id_end IS NULL)` 定位行，
        展开后只下发 `event_id > n` 的帧；断线时 `Last-Event-ID` 落在批中间也能精确补齐。"""
        self._ensure_flushed(run_id)
        after = int(after_event_id)
        rows = self.db.query(
            "SELECT * FROM run_events WHERE run_id=? "
            "  AND (event_id > ? AND event_id_end IS NULL OR event_id_end > ?) "
            "ORDER BY event_id ASC LIMIT ?",
            (run_id, after, after, int(limit)))
        out: list[dict] = []
        for r in rows:
            out.extend(self._expand(r, after))
            if len(out) >= limit:
                break
        return out[:limit]

    def latest_id(self, run_id: str) -> int:
        self._ensure_flushed(run_id)
        # 批行以末帧收尾，取 max(event_id_end, event_id) 才是真正落地的最大 event_id
        return int(self.db.scalar(
            "SELECT COALESCE(MAX(COALESCE(event_id_end, event_id)),0) FROM run_events WHERE run_id=?",
            (run_id,)) or 0)

    def is_cursor_alive(self, run_id: str, cursor: int) -> bool:
        """r3：游标活当且仅当它落在某行的跨度内（event_id <= cursor <= event_id_end），
        而不再是「精确等于某个 event_id」——落在批行中间的游标同样是合法的。

        另外必须挡住「未来游标」：cursor 超过日志头（head）说明客户端水位来自别的
        run 或已被重建，此时若仍判活，会返回一条永不结束的 SSE 流把请求挂死。
        """
        self._ensure_flushed(run_id)
        if cursor <= 0:
            return True
        head_row = self.db.query(
            "SELECT MAX(COALESCE(event_id_end, event_id)) AS head FROM run_events WHERE run_id=?",
            (run_id,))
        head = head_row[0]["head"] if head_row else None
        if head is None or int(cursor) > int(head):
            return False
        count = self.db.scalar(
            "SELECT COUNT(*) FROM run_events WHERE run_id=? "
            "  AND event_id <= ? AND (event_id_end IS NULL OR event_id_end >= ?)",
            (run_id, cursor, cursor))
        return int(count or 0) > 0

    def iter_since(self, run_id: str, after_event_id: int, stop: threading.Event,
                   poll_seconds: float = 0.2, batch: int = 100) -> Iterator[dict]:
        """SSE 生成器（A1 增量同步缺陷修复）。

        r3：回放阶段由 `read_after` 负责展开批行，因此断线时 `Last-Event-ID` 落在批中间
        也能精确补齐剩余帧（不再丢整批）。Redis 主通道仍逐帧、不聚合。
        """
        self._ensure_flushed(run_id)
        cursor = int(after_event_id)
        last_stream_id = "0-0"
        # 先回放断点后的历史（断线 30s 期间产生的事件全量补发）
        while not stop.is_set():
            events = self.read_after(run_id, cursor, batch)
            if not events:
                break
            for ev in events:
                cursor = ev["event_id"]
                yield ev
            if len(events) < batch:
                break

        while not stop.is_set():
            delivered = False
            # 1) 主通道：Redis Stream 逐帧读取
            if self.redis is not None:
                try:
                    replies = self.redis.xread({self.stream_key(run_id): last_stream_id},
                                               count=batch, block=200)
                    for _stream, messages in (replies or []):
                        for msg_id, fields in messages:
                            last_stream_id = msg_id
                            raw = fields.get("data") if isinstance(fields, dict) else None
                            if not raw:
                                continue
                            try:
                                ev = json.loads(raw)
                            except (TypeError, json.JSONDecodeError):
                                continue
                            eid = int(ev.get("event_id", 0))
                            if eid > cursor and ev.get("run_id") == run_id:
                                cursor = eid
                                delivered = True
                                yield ev
                except Exception as exc:
                    with self._lock:
                        self.publish_failures += 1
                    if self.on_publish_error is not None:
                        try:
                            self.on_publish_error(run_id, cursor, f"xread:{type(exc).__name__}")
                        except Exception:
                            pass
            # 2) 权威兜底：DB 补查（Redis 裁剪/故障/乱序时不丢不重）
            tail = self.read_after(run_id, cursor, batch)
            for ev in tail:
                cursor = ev["event_id"]
                delivered = True
                yield ev
            if not delivered:
                stop.wait(poll_seconds if self.redis is None else 0.05)

    def read_history(self, run_id: str, after_event_id: int = 0, limit: int = 500,
                     types: list[str] | None = None, collapse_llm_delta: bool = False) -> dict:
        """§2.7 历史回放：权威日志分页，支持 types 过滤与仅回放通道的聚合视图。"""
        self._ensure_flushed(run_id)
        limit = max(1, min(1000, int(limit)))
        after = int(after_event_id)
        sql = ("SELECT * FROM run_events WHERE run_id=? "
               "  AND (event_id > ? AND event_id_end IS NULL OR event_id_end > ?) "
               "ORDER BY event_id ASC LIMIT ?")
        rows = self.db.query(sql, (run_id, after, after, limit + 1))
        items: list[dict] = []
        truncated = False
        for r in rows:
            items.extend(self._expand(r, after))
            if len(items) > limit:
                truncated = True
                break
        items = items[:limit]
        if types:
            wanted = set(types)
            items = [e for e in items if e["type"] in wanted]
        if collapse_llm_delta:
            items = self._collapse(items)
        return {"items": items,
                "next_cursor": items[-1]["event_id"] if items and truncated else None,
                "truncated": truncated}

    @staticmethod
    def _delta_text(value: Any) -> str:
        """从 llm.delta 帧的 payload 里展平出纯文本正文。

        生产者 payload 是 {"text": chunk, ...}；经 _buffer_frame / _expand 后帧的
        payload 变成 {"delta": <原始 payload>}。历史/测试数据还可能是
        {"delta": "文本"}、{"text": "文本"}、{"delta": {"delta": "文本"}} 或纯字符串。
        统一取 text，避免把 dict 的 repr 当正文（旧 _collapse 的 str(delta_val)
        会输出 "{'text': ...}" 这样的 Python 字典字符串）。
        """
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            if "text" in value:
                return EventBus._delta_text(value["text"])
            if "delta" in value:
                return EventBus._delta_text(value["delta"])
            return ""
        return str(value)

    @staticmethod
    def _collapse(items: list[dict]) -> list[dict]:
        """将连续的 llm.delta 帧聚合成一个事件，文本用 payload["text"] 累计。"""
        out: list[dict] = []
        for ev in items:
            if ev["type"] == "llm.delta" and out and out[-1]["type"] == "llm.delta" \
                    and out[-1].get("_collapsible"):
                prev = out[-1]
                prev["payload"]["text"] += EventBus._delta_text(ev.get("payload"))
                prev["payload"]["frame_count"] += 1
                continue
            if ev["type"] == "llm.delta":
                merged = dict(ev)
                merged["payload"] = {"text": EventBus._delta_text(ev.get("payload")),
                                     "frame_count": 1, "collapsed": True}
                merged["_collapsible"] = True
                out.append(merged)
            else:
                out.append(ev)
        for e in out:
            e.pop("_collapsible", None)
        return out

    def estimated_bytes(self) -> int:
        return int(self.db.scalar(
            "SELECT COALESCE(SUM(LENGTH(payload_json)+LENGTH(COALESCE(trace_id,''))+96),0) "
            "FROM run_events") or 0)

    def apply_retention(self, high_freq_hours: int = 24, default_days: int = 7) -> dict:
        """§2.2 分档保留：llm.delta 批行 24h，其余事件 7d。"""
        from datetime import datetime, timedelta, timezone
        hf = (datetime.now(timezone.utc) - timedelta(hours=high_freq_hours)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        std = (datetime.now(timezone.utc) - timedelta(days=default_days)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        n1 = self.db.execute("DELETE FROM run_events WHERE type='llm.delta' AND ts < ?", (hf,))
        n2 = self.db.execute("DELETE FROM run_events WHERE type<>'llm.delta' AND ts < ? "
                             "AND type NOT IN ('run.finished','run.error','audit.recorded')", (std,))
        return {"llm_delta_deleted": n1, "standard_deleted": n2}

    def enforce_quota(self, max_bytes: int, min_free_gb: float = 8.0) -> dict:
        """§2.2 磁盘护栏：先分档保留清理，再按「最老高频 → 最老非终态」顺序回收。"""
        import shutil
        used = self.estimated_bytes()
        try:
            free_gb = shutil.disk_usage(str(getattr(self.db, "path", "."))).free / (1024 ** 3)
        except OSError:
            free_gb = 999.0
        evicted = 0
        if used > max_bytes or free_gb < min_free_gb:
            r = self.apply_retention()
            evicted += r["llm_delta_deleted"] + r["standard_deleted"]
            # 仍超限：按 event_id 升序淘汰最老的高频事件（保留终态与审计）
            if self.estimated_bytes() > max_bytes:
                evicted += self.db.execute(
                    "DELETE FROM run_events WHERE event_id IN (SELECT event_id FROM run_events "
                    "WHERE type='llm.delta' ORDER BY event_id ASC LIMIT 5000)")
        return {"estimated_bytes": self.estimated_bytes(), "free_gb": round(free_gb, 2),
                "max_bytes": max_bytes, "evicted": evicted,
                "over_quota": self.estimated_bytes() > max_bytes}

    @staticmethod
    def _decode(row: dict) -> dict:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        return {
            "event_id": int(row["event_id"]), "run_id": row["run_id"], "ts": row["ts"],
            "node": row.get("node") or "", "type": row["type"], "payload": payload,
            "trace_id": row.get("trace_id") or "",
        }

    def sse_line(self, event: dict) -> str:
        """单条事件独立 flush，禁止聚合。"""
        data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        return f"id: {event['event_id']}\nevent: {event['type']}\ndata: {data}\n\n"

    def initialize_extra(self) -> None:
        self.db.initialize([
            """CREATE TABLE IF NOT EXISTS event_keys (
                run_id TEXT NOT NULL, event_key TEXT NOT NULL, event_id INTEGER NOT NULL,
                PRIMARY KEY (run_id, event_key)
            )""",
        ])


def build_redis() -> Any:
    """生产：Redis 7 Stream。本地/CI 无 redis 依赖时返回 None（走 DB 权威日志）。"""
    if not settings.redis_url:
        return None
    try:
        import redis  # type: ignore
        return redis.Redis.from_url(settings.redis_url, decode_responses=True)
    except ImportError:
        if settings.is_prod:
            raise RuntimeError("prod requires redis-py for Redis Stream")
        return None
