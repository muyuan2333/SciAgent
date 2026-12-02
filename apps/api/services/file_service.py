"""文件服务：管理用户上传和生成的文件。

提供安全的文件存储、读取、删除能力，按租户隔离。

设计要点：
- 文件存储在 `data/files/` 下，按 `tenant_id/year/month/day/` 组织
- 数据库记录元数据（文件名、大小、类型、哈希、路径）
- 支持断点续传（分片上传）
- 所有操作审计留痕
"""
from __future__ import annotations

import os
import uuid
import hashlib
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional

from ..config import SCILOOP_ROOT, settings

# ---------- 数据模型 ----------

class FileInfo:
    """文件信息"""
    def __init__(
        self,
        file_id: str,
        tenant_id: str,
        filename: str,
        size: int,
        mime_type: str,
        hash_sha256: str,
        path: str,
        created_at: str = None,
        updated_at: str = None,
        is_deleted: bool = False,
        workspace_id: str = "",
    ):
        self.file_id = file_id
        self.tenant_id = tenant_id
        self.filename = filename
        self.size = size
        self.mime_type = mime_type
        self.hash_sha256 = hash_sha256
        self.path = path
        self.created_at = created_at
        self.updated_at = updated_at
        self.is_deleted = is_deleted
        # 空串 = 默认空间（升级前的文件都在这里）
        self.workspace_id = workspace_id or ""

    def to_dict(self) -> dict:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "size": self.size,
            "mime_type": self.mime_type,
            "hash_sha256": self.hash_sha256,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "is_deleted": self.is_deleted,
            "workspace_id": self.workspace_id,
        }


# ---------- 服务实现 ----------

class FileService:
    """文件管理服务"""

    def __init__(self, db, audit, settings):
        self.db = db
        self.audit = audit
        self.settings = settings

        # 文件根目录
        self.root = SCILOOP_ROOT / "data" / "files"
        self.root.mkdir(parents=True, exist_ok=True)

    def _get_tenant_dir(self, tenant_id: str) -> Path:
        """获取租户目录（按年/月/日组织）"""
        now = datetime.now()
        dir_path = self.root / tenant_id / f"{now.year}" / f"{now.month:02d}" / f"{now.day:02d}"
        dir_path.mkdir(parents=True, exist_ok=True)
        return dir_path

    def create_file(
        self,
        tenant_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/octet-stream",
        workspace_id: str = "",
    ) -> FileInfo:
        """创建文件"""
        file_id = str(uuid.uuid4())
        hash_sha256 = hashlib.sha256(content).hexdigest()
        size = len(content)

        # 避免同名冲突
        safe_filename = f"{file_id}_{filename}"
        file_path = self._get_tenant_dir(tenant_id) / safe_filename

        # 写入文件
        with open(file_path, "wb") as f:
            f.write(content)

        from ..db import now_iso
        now = now_iso()
        info = FileInfo(
            file_id=file_id,
            tenant_id=tenant_id,
            filename=filename,
            size=size,
            mime_type=mime_type,
            hash_sha256=hash_sha256,
            path=str(file_path),
            created_at=now,
            updated_at=now,
            workspace_id=workspace_id or "",
        )

        # 保存到数据库
        self.db.execute("""
            INSERT INTO files (file_id, tenant_id, filename, size, mime_type, hash_sha256, path,
                               workspace_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (file_id, tenant_id, filename, size, mime_type, hash_sha256, str(file_path),
              workspace_id or "", now, now))

        # 审计
        self.audit.record(tenant_id, "file.create", "system", "file", file_id,
                          reason="upload",
                          after={"workspace_id": workspace_id or ""} if workspace_id else None)

        return info

    def get_file(self, tenant_id: str, file_id: str) -> Optional[FileInfo]:
        """获取文件信息"""
        rows = self.db.query("""
            SELECT * FROM files WHERE file_id = ? AND tenant_id = ? AND is_deleted = 0
        """, (file_id, tenant_id))

        if not rows:
            return None

        row = rows[0]
        return FileInfo(**row)

    def get_file_content(self, tenant_id: str, file_id: str) -> Optional[bytes]:
        """获取文件内容"""
        info = self.get_file(tenant_id, file_id)
        if not info:
            return None

        try:
            with open(info.path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def list_files(self, tenant_id: str, page: int = 1, per_page: int = 50,
                   workspace_id: str | None = None) -> tuple[list[FileInfo], int]:
        """列出文件。`workspace_id=None` = 不过滤（兼容升级前调用方）。"""
        offset = (page - 1) * per_page
        where = "tenant_id = ? AND is_deleted = 0"
        params: list = [tenant_id]
        if workspace_id is not None:
            where += " AND workspace_id = ?"
            params.append(str(workspace_id).strip())
        rows = self.db.query(
            f"SELECT * FROM files WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            tuple(params + [per_page, offset]))

        total = self.db.query(
            f"SELECT COUNT(*) as count FROM files WHERE {where}", tuple(params))
        if total:
            count = total[0]["count"]
        else:
            count = 0

        files = [FileInfo(**row) for row in rows]
        return files, count

    def delete_file(self, tenant_id: str, file_id: str) -> bool:
        """软删除文件"""
        info = self.get_file(tenant_id, file_id)
        if not info:
            return False

        # 与 create_file 一致，写 ISO8601 字符串（datetime 对象会让 updated_at 列格式混乱）
        from ..db import now_iso
        self.db.execute("""
            UPDATE files SET is_deleted = 1, updated_at = ? WHERE file_id = ? AND tenant_id = ?
        """, (now_iso(), file_id, tenant_id))

        # 物理删除文件
        try:
            os.unlink(info.path)
        except FileNotFoundError:
            pass

        # 审计
        self.audit.record(tenant_id, "file.delete", "system", "file", file_id, reason="delete")

        return True

    def cleanup_old_files(self, days: int = 30) -> int:
        """清理 days 天前被软删除的文件。

        updated_at 存的是 now_iso() 产出的 ISO8601 字符串，因此 cutoff 必须是
        同格式字符串；原来传 datetime 对象 + 字符串列做比较，SQLite 下永远不命中。
        """
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
        cutoff = cutoff_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")

        # Database.query() 已返回 list[dict]，不能再对结果调 .fetchall()
        tenants = self.db.query("SELECT DISTINCT tenant_id FROM files WHERE is_deleted = 1")

        cleaned = 0
        for tenant in tenants:
            tenant_id = tenant["tenant_id"]
            # 获取租户的删除文件
            old_files = self.db.query("""
                SELECT * FROM files WHERE tenant_id = ? AND is_deleted = 1 AND updated_at < ?
            """, (tenant_id, cutoff))

            for row in old_files:
                info = FileInfo(**dict(row))
                try:
                    os.unlink(info.path)
                except FileNotFoundError:
                    pass
                cleaned += 1

        return cleaned
