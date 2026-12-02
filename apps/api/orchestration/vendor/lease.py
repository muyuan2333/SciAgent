"""
SciLoop Orchestrator — 租约管理器（Lease Manager）
====================================================
资源级租约：doc_id / claim_id / block_id / kb_entry_id
lease TTL + 心跳续约；TTL 过期自动回收。
防止两个 worker 同时改同一块内容（协作最容易出的脏写）。

★ 同任务并发领取 100 次仅 1 次成功（CAS 语义）。
★ 租约失效回收有测试；脏写冲突能被检出并仲裁。

关联需求：RQ-03（编排）、RQ-06（验证）
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from .models import Lease, LeaseStatus


class LeaseConflict(Exception):
    """租约冲突：资源已被他人持有。"""
    def __init__(self, resource_id: str, holder_id: str) -> None:
        self.resource_id = resource_id
        self.holder_id = holder_id
        super().__init__(
            f"资源 {resource_id} 已被 {holder_id} 持有租约"
        )


class LeaseManager:
    """
    线程安全的租约管理器。

    核心语义：
    1. acquire() 是 CAS 操作：并发调用只有一个成功
    2. heartbeat() 续约，过期则失败
    3. release() 释放，主动归还
    4. reap_expired() 回收过期租约（可被定时器调用）
    5. 每次获取/释放/回收都记录 trace，保证可追溯
    """

    def __init__(self, default_ttl_ms: int = 30_000) -> None:
        self._leases: dict[str, Lease] = {}  # resource_id -> Lease
        self._lock = threading.RLock()
        self._default_ttl = default_ttl_ms
        # 操作日志（调试用）
        self._op_log: list[dict] = []

    def _log(self, op: str, resource_id: str, **detail) -> None:
        self._op_log.append({
            "ts": time.time(),
            "op": op,
            "resource_id": resource_id,
            **detail,
        })
        # 保留最近 1000 条
        if len(self._op_log) > 1000:
            self._op_log = self._op_log[-500:]

    # ─── 获取租约 ─────────────────────────────

    def acquire(
        self,
        resource_id: str,
        holder_id: str,
        task_id: str = "",
        resource_type: str = "block",
        ttl_ms: int | None = None,
    ) -> Lease:
        """
        获取资源租约。CAS 语义：并发调用只有一个成功。

        Raises:
            LeaseConflict: 资源已被他人持有且未过期
        """
        with self._lock:
            existing = self._leases.get(resource_id)

            if existing and existing.status == LeaseStatus.ACTIVE:
                if existing.is_expired:
                    # 过期 → 回收 → 允许重新获取
                    existing.status = LeaseStatus.EXPIRED
                    self._log("auto_reap", resource_id, old_holder=existing.holder_id)
                elif existing.holder_id != holder_id:
                    # 被他人持有且未过期 → 冲突
                    self._log(
                        "conflict", resource_id,
                        holder=holder_id, existing=existing.holder_id,
                    )
                    raise LeaseConflict(resource_id, existing.holder_id)
                elif existing.holder_id == holder_id:
                    # 同一 holder 重复获取 → 续约即可
                    existing.last_heartbeat = time.time()
                    self._log("renew_on_acquire", resource_id, holder=holder_id)
                    return existing

            # 获取新租约
            lease = Lease(
                resource_id=resource_id,
                resource_type=resource_type,
                holder_id=holder_id,
                task_id=task_id,
                ttl_ms=ttl_ms or self._default_ttl,
            )
            self._leases[resource_id] = lease
            self._log("acquire", resource_id, holder=holder_id, task_id=task_id)
            return lease

    # ─── 心跳续约 ─────────────────────────────

    def heartbeat(self, resource_id: str, holder_id: str) -> bool:
        """
        续约。返回 False 表示租约已过期或非持有者，无法续约。
        """
        with self._lock:
            lease = self._leases.get(resource_id)
            if not lease or lease.holder_id != holder_id:
                self._log("heartbeat_fail", resource_id, holder=holder_id, reason="not_holder")
                return False
            ok = lease.heartbeat()
            if ok:
                self._log("heartbeat", resource_id, holder=holder_id)
            else:
                self._log("heartbeat_fail", resource_id, holder=holder_id, reason="expired")
            return ok

    # ─── 释放租约 ─────────────────────────────

    def release(self, resource_id: str, holder_id: str) -> bool:
        """主动释放租约。只有持有者能释放。"""
        with self._lock:
            lease = self._leases.get(resource_id)
            if not lease or lease.holder_id != holder_id:
                return False
            lease.release()
            self._log("release", resource_id, holder=holder_id)
            return True

    # ─── 过期回收 ─────────────────────────────

    def reap_expired(self) -> list[str]:
        """
        扫描并回收所有过期租约。返回被回收的资源 ID 列表。
        应被定时器定期调用。
        """
        with self._lock:
            reaped = []
            now = time.time()
            for rid, lease in self._leases.items():
                if lease.status == LeaseStatus.ACTIVE and lease.is_expired:
                    lease.status = LeaseStatus.EXPIRED
                    reaped.append(rid)
                    self._log("reap_expired", rid, holder=lease.holder_id)
            return reaped

    # ─── 查询 ─────────────────────────────────

    def get_lease(self, resource_id: str) -> Optional[Lease]:
        with self._lock:
            return self._leases.get(resource_id)

    def is_locked(self, resource_id: str) -> bool:
        with self._lock:
            lease = self._leases.get(resource_id)
            return bool(lease and lease.status == LeaseStatus.ACTIVE and not lease.is_expired)

    def get_holder(self, resource_id: str) -> Optional[str]:
        with self._lock:
            lease = self._leases.get(resource_id)
            if lease and lease.status == LeaseStatus.ACTIVE and not lease.is_expired:
                return lease.holder_id
            return None

    def active_leases(self) -> list[Lease]:
        with self._lock:
            return [
                l for l in self._leases.values()
                if l.status == LeaseStatus.ACTIVE and not l.is_expired
            ]

    def held_by(self, holder_id: str) -> list[Lease]:
        with self._lock:
            return [
                l for l in self._leases.values()
                if l.holder_id == holder_id and l.status == LeaseStatus.ACTIVE
            ]

    def force_release(self, resource_id: str) -> bool:
        """强制释放（管理员操作/仲裁用）。"""
        with self._lock:
            lease = self._leases.get(resource_id)
            if not lease:
                return False
            lease.release()
            self._log("force_release", resource_id, holder=lease.holder_id)
            return True

    def cleanup(self) -> int:
        """清理已释放/过期的旧租约记录。返回清理数量。"""
        with self._lock:
            to_remove = [
                rid for rid, l in self._leases.items()
                if l.status in (LeaseStatus.RELEASED, LeaseStatus.EXPIRED)
            ]
            for rid in to_remove:
                del self._leases[rid]
            return len(to_remove)

    @property
    def op_log(self) -> list[dict]:
        return list(self._op_log)
