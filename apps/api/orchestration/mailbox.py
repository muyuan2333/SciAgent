"""Agent 间消息：角色之间**真的能互相发消息**，不是只在事件里写一句「已协商」。

之前的多智能体只有「上级安排」：Dispatcher 按 `assignee` 派任务，跨 Agent 并行是
同时问好几个 —— 但没有「A 问 B、B 回答、A 再回应」这条链。这里补上这条链。

存储
----
`agent_messages(run_id, tenant_id, seq, from_role, to_role, kind, content, reply_to, created_at)`

- `seq` 是**每个 run 内**自增的序号，用来排序与做 `reply_to` 引用；
- 读写都带 `tenant_id`，跨租户读不到别人的会话；
- 只追加，不改历史（协商过程要能完整回放）。

用法
----
```python
mb = AgentMailbox(ctx.db)
seq = mb.send(run_id, tenant_id, "author", "reviewer", "这条结论我有不同意见…")["seq"]
mb.reply(run_id, tenant_id, "reviewer", "author", "请给出原文引文", reply_to=seq)
thread = mb.thread(run_id, tenant_id)
```

**不生成内容**：这个模块只管存取。回复由调用方（编排节点或路由）用模型生成；
没有模型时调用方必须如实返回「未生成」——不能在这里编一句「同意」冒充对方答复。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

KINDS = ("question", "reply", "position", "note")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AgentMailbox:
    """DB 支撑的信箱；`db` 是鸭子类型（query/execute/scalar）。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    def _next_seq(self, run_id: str) -> int:
        try:
            n = self.db.scalar(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM agent_messages WHERE run_id=?",
                (run_id,))
        except Exception:
            n = None
        if isinstance(n, int) and n > 0:
            return n
        try:
            return int(n or 1)
        except (TypeError, ValueError):
            return 1

    def send(self, run_id: str, tenant_id: str, from_role: str, to_role: str,
             content: str, kind: str = "question",
             reply_to: int | None = None) -> dict[str, Any]:
        """追加一条消息，返回它的元信息（含 seq）。"""
        if not str(run_id or "").strip():
            raise ValueError("run_id 不能为空")
        if not str(from_role or "").strip() or not str(to_role or "").strip():
            raise ValueError("from_role / to_role 不能为空")
        text = str(content or "").strip()
        if not text:
            raise ValueError("content 不能为空")
        k = kind if kind in KINDS else "note"
        seq = self._next_seq(run_id)
        self.db.execute(
            "INSERT INTO agent_messages "
            "(run_id, tenant_id, seq, from_role, to_role, kind, content, reply_to, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, tenant_id, seq, str(from_role)[:64], str(to_role)[:64],
             k, text[:8000], reply_to, _now()))
        return {"seq": seq, "from_role": from_role, "to_role": to_role,
                "kind": k, "reply_to": reply_to, "message_id": uuid.uuid4().hex[:12]}

    def reply(self, run_id: str, tenant_id: str, from_role: str, to_role: str,
              content: str, reply_to: int) -> dict[str, Any]:
        return self.send(run_id, tenant_id, from_role, to_role, content,
                         kind="reply", reply_to=reply_to)

    def thread(self, run_id: str, tenant_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """按时序返回会话。**带 tenant_id 过滤**，读不到别租户的消息。"""
        try:
            rows = self.db.query(
                "SELECT seq, from_role, to_role, kind, content, reply_to, created_at "
                "FROM agent_messages WHERE run_id=? AND tenant_id=? "
                "ORDER BY seq LIMIT ?",
                (run_id, tenant_id, max(1, min(1000, int(limit)))))
        except Exception:
            return []
        return [dict(r) for r in rows or []]

    def count(self, run_id: str, tenant_id: str) -> int:
        try:
            n = self.db.scalar(
                "SELECT COUNT(*) FROM agent_messages WHERE run_id=? AND tenant_id=?",
                (run_id, tenant_id))
            return int(n or 0)
        except Exception:
            return 0


__all__ = ["AgentMailbox", "KINDS"]
