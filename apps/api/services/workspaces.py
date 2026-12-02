"""工作空间：把 run / 文件 / 记忆按研究课题切开。

为什么「默认空间」是虚拟的（`workspace_id=''`，不落表）：
1. 升级前所有数据都在「租户全局」这一层，空串让它**天然归位**，不需要数据迁移；
2. 记忆的 ns_id 对默认空间沿用 `tenant_id`，既有写入的 key 与既有测试语义完全不变；
3. 少一张表的默认行，就少一处「权限/删除/改名」的特殊分支。

自建空间才落 `workspaces` 表，删除时把数据迁回默认空间——不静默丢数据。
"""
from __future__ import annotations

import secrets
from typing import Any

from ..errors import err

#: 默认空间的哨兵值。任何地方拿到它都表示「不隔离，走租户全局」。
DEFAULT_WORKSPACE = ""
MAX_NAME = 60
MAX_DESCRIPTION = 500
MAX_ROOT_DIR = 400


def workspace_ns_id(tenant_id: str, workspace_id: str) -> str:
    """记忆命名空间 id（`namespace='project'` 时的 ns_id）。

    默认空间沿用 `tenant_id`：升级前的记忆、既有调用方、既有测试全部不受影响。
    自建空间才加后缀，顺带避免与租户 id 撞号。
    """
    ws = (workspace_id or "").strip()
    return tenant_id if not ws else f"{tenant_id}:{ws}"


def normalize_name(name: str) -> str:
    return " ".join(str(name or "").split())


class WorkspaceService:
    def __init__(self, db: Any, audit: Any = None) -> None:
        self.db = db
        self.audit = audit

    # ------------------------------------------------------------------ 内部
    def _audit(self, tenant_id: str, action: str, actor: str, ws_id: str,
               reason: str = "", before: Any = None, after: Any = None) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(tenant_id, action, actor, "workspace", ws_id,
                              before=before, after=after, reason=reason)
        except Exception:
            pass

    def _counts(self, tenant_id: str, ws_id: str) -> dict[str, int]:
        runs = int(self.db.scalar(
            "SELECT COUNT(*) FROM runs WHERE tenant_id=? AND workspace_id=?",
            (tenant_id, ws_id)) or 0)
        files = int(self.db.scalar(
            "SELECT COUNT(*) FROM files WHERE tenant_id=? AND workspace_id=? "
            "AND is_deleted=0", (tenant_id, ws_id)) or 0)
        return {"runs": runs, "files": files}

    def _public(self, row: dict, tenant_id: str) -> dict:
        ws_id = str(row.get("workspace_id") or "")
        counts = self._counts(tenant_id, ws_id)
        return {
            "workspace_id": ws_id,
            "name": str(row.get("name") or ""),
            "description": str(row.get("description") or ""),
            "created_by": str(row.get("created_by") or ""),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
            "archived": bool(row.get("archived") or 0),
            "root_dir": str(row.get("root_dir") or ""),
            **counts,
        }

    def _row(self, tenant_id: str, ws_id: str) -> dict | None:
        rows = self.db.query(
            "SELECT * FROM workspaces WHERE tenant_id=? AND workspace_id=?",
            (tenant_id, ws_id))
        return rows[0] if rows else None

    # ------------------------------------------------------------------ 根目录
    def _check_root_dir(self, root_dir: str | None) -> str:
        """校验并归一化绑定的根目录；空串表示不限制。

        建空间时就要求目录**真实存在且是目录**：等 agent 跑起来才报错太晚，
        而且用户很难把「路径越界」和「目录写错了」区分开。
        只校验存在性，不校验可写性——只读挂载的目录也允许当根目录。
        """
        import os as _os

        raw = str(root_dir or "").strip()
        if not raw:
            return ""
        if len(raw) > MAX_ROOT_DIR:
            raise err("BAD_REQUEST", f"目录路径过长（上限 {MAX_ROOT_DIR} 字符）")
        path = _os.path.realpath(_os.path.expanduser(raw))
        if not _os.path.isabs(path):
            raise err("BAD_REQUEST", "根目录必须是绝对路径")
        if not _os.path.isdir(path):
            raise err("BAD_REQUEST", f"根目录不存在或不是目录：{path}")
        return path

    def root_of(self, tenant_id: str, workspace_id: str | None) -> str:
        """某个空间绑定的根目录；默认空间或未绑定返回空串（不限制）。"""
        ws_id = (workspace_id or "").strip()
        if not ws_id:
            return ""
        row = self._row(tenant_id, ws_id)
        if row is None:
            return ""
        return str(row.get("root_dir") or "")

    # ------------------------------------------------------------------ 校验
    def ensure(self, tenant_id: str, workspace_id: str | None) -> str:
        """把外部传入的 workspace_id 归一化并校验归属。

        返回空串表示默认空间。跨租户 id 一律按「不存在」处理，不回显他人空间。
        """
        ws_id = (workspace_id or "").strip()
        if not ws_id:
            return DEFAULT_WORKSPACE
        row = self._row(tenant_id, ws_id)
        if row is None:
            raise err("BAD_REQUEST", "工作空间不存在或不属于当前租户")
        if int(row.get("archived") or 0):
            raise err("BAD_REQUEST", "工作空间已归档，请先恢复再使用")
        return ws_id

    # ------------------------------------------------------------------ 写
    def create(self, principal: Any, name: str, description: str = "",
               root_dir: str = "") -> dict:
        clean = normalize_name(name)
        if not clean:
            raise err("BAD_REQUEST", "工作空间名称不能为空")
        if len(clean) > MAX_NAME:
            raise err("BAD_REQUEST", f"工作空间名称过长（上限 {MAX_NAME} 字）")
        if len(description or "") > MAX_DESCRIPTION:
            raise err("BAD_REQUEST", f"描述过长（上限 {MAX_DESCRIPTION} 字）")

        dup = self.db.query(
            "SELECT workspace_id FROM workspaces WHERE tenant_id=? AND name=?",
            (principal.tenant_id, clean))
        if dup:
            raise err("CONFLICT", f"已存在同名工作空间：{clean}")

        clean_root = self._check_root_dir(root_dir)
        ws_id = "ws_" + secrets.token_hex(8)
        ts = self.db.now()
        self.db.execute(
            "INSERT INTO workspaces (workspace_id, tenant_id, name, description, "
            "created_by, created_at, updated_at, archived, root_dir) "
            "VALUES (?,?,?,?,?,?,?,0,?)",
            (ws_id, principal.tenant_id, clean, description or "",
             principal.user_id, ts, ts, clean_root))
        row = self._row(principal.tenant_id, ws_id) or {}
        out = self._public(row, principal.tenant_id)
        self._audit(principal.tenant_id, "workspace.create", principal.user_id,
                    ws_id, after={"name": clean, "root_dir": clean_root})
        return out

    def update(self, principal: Any, ws_id: str, *,
               name: str | None = None, description: str | None = None,
               archived: bool | None = None,
               root_dir: str | None = None) -> dict:
        ws_id = self.ensure(principal.tenant_id, ws_id)
        if ws_id == DEFAULT_WORKSPACE:
            raise err("BAD_REQUEST", "默认空间不可修改")
        patch: list[str] = []
        params: list[Any] = []
        if name is not None:
            clean = normalize_name(name)
            if not clean:
                raise err("BAD_REQUEST", "工作空间名称不能为空")
            if len(clean) > MAX_NAME:
                raise err("BAD_REQUEST", f"工作空间名称过长（上限 {MAX_NAME} 字）")
            dup = [r for r in self.db.query(
                "SELECT workspace_id FROM workspaces WHERE tenant_id=? AND name=?",
                (principal.tenant_id, clean))
                if str(r.get("workspace_id")) != ws_id]
            if dup:
                raise err("CONFLICT", f"已存在同名工作空间：{clean}")
            patch.append("name=?")
            params.append(clean)
        if description is not None:
            if len(description) > MAX_DESCRIPTION:
                raise err("BAD_REQUEST", f"描述过长（上限 {MAX_DESCRIPTION} 字）")
            patch.append("description=?")
            params.append(description)
        if archived is not None:
            patch.append("archived=?")
            params.append(1 if archived else 0)
        if root_dir is not None:
            patch.append("root_dir=?")
            params.append(self._check_root_dir(root_dir))
        if not patch:
            return self._public(self._row(principal.tenant_id, ws_id) or {},
                                principal.tenant_id)

        patch.append("updated_at=?")
        params.append(self.db.now())
        params.extend([principal.tenant_id, ws_id])
        self.db.execute(
            f"UPDATE workspaces SET {', '.join(patch)} WHERE tenant_id=? AND workspace_id=?",
            tuple(params))
        out = self._public(self._row(principal.tenant_id, ws_id) or {},
                           principal.tenant_id)
        self._audit(principal.tenant_id, "workspace.update", principal.user_id,
                    ws_id, after={k: v for k, v in out.items()
                                  if k in ("name", "description", "archived",
                                           "root_dir")})
        return out

    def delete(self, principal: Any, ws_id: str, *, force: bool = False) -> dict:
        """删除工作空间。

        有数据时默认拒绝（409 + 计数），必须显式 force。force 的语义是
        **迁回默认空间**而不是级联删除：用户的文献和运行记录不该因为删空间就没了。
        """
        ws_id = self.ensure(principal.tenant_id, ws_id)
        if ws_id == DEFAULT_WORKSPACE:
            raise err("BAD_REQUEST", "默认空间不可删除")
        counts = self._counts(principal.tenant_id, ws_id)
        occupied = counts["runs"] + counts["files"]
        if occupied and not force:
            raise err(
                "CONFLICT",
                f"该空间还有 {counts['runs']} 个运行、{counts['files']} 个文件；"
                "确认要删除请带 force=true，数据会迁回默认空间",
                detail=counts)
        if occupied:
            self.db.execute(
                "UPDATE runs SET workspace_id='', updated_at=? "
                "WHERE tenant_id=? AND workspace_id=?",
                (self.db.now(), principal.tenant_id, ws_id))
            self.db.execute(
                "UPDATE files SET workspace_id='', updated_at=? "
                "WHERE tenant_id=? AND workspace_id=?",
                (self.db.now(), principal.tenant_id, ws_id))
            # 记忆跟着迁，否则删完空间那批记忆再也读不到（既不丢也不串味）
            try:
                self.db.execute(
                    "UPDATE memory_items SET ns_id=? WHERE tenant_id=? "
                    "AND namespace='project' AND ns_id=?",
                    (principal.tenant_id, principal.tenant_id,
                     workspace_ns_id(principal.tenant_id, ws_id)))
            except Exception:
                pass
        self.db.execute(
            "DELETE FROM workspaces WHERE tenant_id=? AND workspace_id=?",
            (principal.tenant_id, ws_id))
        self._audit(principal.tenant_id, "workspace.delete", principal.user_id,
                    ws_id, before=counts, reason="force=true" if force else "")
        return {"workspace_id": ws_id, "deleted": True,
                "migrated": counts if occupied else {"runs": 0, "files": 0}}

    # ------------------------------------------------------------------ 读
    def list(self, principal: Any, include_archived: bool = False) -> dict:
        """默认空间 + 自建空间。默认空间永远排第一，且计数是「空 workspace_id」的那批。"""
        default_row = {
            "workspace_id": DEFAULT_WORKSPACE,
            "name": "默认空间",
            "description": "升级前的全部数据都在这里",
            "created_at": "",
            "updated_at": "",
            "archived": 0,
        }
        items = [self._public(default_row, principal.tenant_id)]

        sql = ("SELECT * FROM workspaces WHERE tenant_id=?"
               + ("" if include_archived else " AND archived=0")
               + " ORDER BY created_at ASC, workspace_id ASC")
        for row in self.db.query(sql, (principal.tenant_id,)):
            items.append(self._public(row, principal.tenant_id))
        return {"items": items, "total": len(items)}

    def get(self, principal: Any, ws_id: str) -> dict:
        ws_id = self.ensure(principal.tenant_id, ws_id)
        if ws_id == DEFAULT_WORKSPACE:
            return self._public({"workspace_id": DEFAULT_WORKSPACE,
                                 "name": "默认空间",
                                 "description": "升级前的全部数据都在这里"},
                                principal.tenant_id)
        return self._public(self._row(principal.tenant_id, ws_id) or {},
                            principal.tenant_id)
