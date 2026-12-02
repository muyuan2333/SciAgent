"""导出服务：一律异步，不做任何重渲染、不阻塞。

submit 只返回 {job_id, status:"queued"}；实际渲染由作业队列完成。
submit_job(kind, params) 由外部注入：本实现以 kind="export"、
params={"format": fmt, "target": target} 调用（请注入侧按此约定对齐）。
未注入时生成 exp_ 前缀的本地 id 并写 exports 表。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Callable

from .schema import _decode

SUPPORTED_FORMATS = ("docx", "pdf", "latex", "submission_pack", "markdown")


class ExportService:
    SUPPORTED_FORMATS = SUPPORTED_FORMATS

    def __init__(
        self, db, submit_job: Callable[[str, dict], str] | None = None
    ):
        self.db = db
        self._submit_job = submit_job

    @staticmethod
    def _local_job_id(
        tenant_id: str, fmt: str, target: dict, ts: str
    ) -> str:
        raw = (
            str(tenant_id) + "|" + ts + "|" + fmt + "|" +
            json.dumps(target, sort_keys=True, ensure_ascii=False)
        ).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()[:12]
        compact = re.sub(r"[^0-9]", "", ts)
        return "exp_" + (compact[:14] or "0") + "_" + digest

    def submit(self, tenant_id: str, format: str, target: dict) -> dict:
        fmt = str(format or "").lower()
        if fmt not in SUPPORTED_FORMATS:
            raise ValueError("unsupported export format: " + str(format))
        if not isinstance(target, dict):
            raise ValueError("target must be a dict")
        ts = self.db.now()
        job_id: str | None = None
        if self._submit_job is not None:
            job_id = self._submit_job(
                "export", {"format": fmt, "target": dict(target)}
            )
        if not job_id:
            job_id = self._local_job_id(tenant_id, fmt, target, ts)
        self.db.execute(
            "INSERT INTO exports "
            "(tenant_id,job_id,format,target_json,status,result_path,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                tenant_id, str(job_id), fmt,
                json.dumps(target, ensure_ascii=False, sort_keys=True),
                "queued", None, ts,
            ),
        )
        return {"job_id": str(job_id), "status": "queued"}

    def get(self, tenant_id: str, job_id: str) -> dict | None:
        rows = self.db.query(
            "SELECT * FROM exports WHERE tenant_id=? AND job_id=? "
            "ORDER BY id DESC LIMIT 1",
            (tenant_id, job_id),
        )
        return _decode(rows[0]) if rows else None
