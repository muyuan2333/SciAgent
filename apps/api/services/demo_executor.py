"""演示执行器（降级路径）——脚本化推进阶段，用于演示与回归。

**A9 编排引擎已接入**（`apps/api/orchestration/`），dev 环境默认走 A9；
本模块现在是**兜底**：当 `SCILOOP_ORCHESTRATOR=0` 或显式设了 `SCILOOP_DEMO_EXECUTOR=1`
时启用，保证没有编排层也能把「创建 run → 事件流 → HITL 裁决 → 产物」跑通。

所有事件的 node 字段统一带 `demo.` 前缀，便于与 A9 的 `a9.` 前缀区分。

开关：`SCILOOP_DEMO_EXECUTOR=1`（`SCILOOP_ENV=dev` 且 A9 未启用时默认开启）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Any

DEMO_FLAG = "SCILOOP_DEMO_EXECUTOR"
HITL_FLAG = "SCILOOP_DEMO_HITL"
TICK_FLAG = "SCILOOP_DEMO_TICK"


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def demo_enabled(env: str) -> bool:
    """显式开关优先；否则仅 dev 默认开启（ci/test/prod 默认关闭，避免污染测试）。"""
    raw = os.getenv(DEMO_FLAG)
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return env.strip().lower() == "dev"


# (阶段, 人类可读说明, 该阶段产生的 llm.delta 片段数)
_STAGES: tuple[tuple[str, str, int], ...] = (
    ("intake", "解析研究目标、约束与知识库范围", 2),
    ("plan", "生成检索式与实验/计算计划", 3),
    ("retrieve", "检索合规文献源（PubMed / arXiv / Crossref）", 3),
    ("compute", "执行统计与谱图计算", 2),
    ("write", "撰写综述草稿与引用锚点", 3),
    ("review", "自纠正：引用核对与弱证据标记", 2),
)

# 演示执行器的离线占位文案：只描述「做了什么」，不编造任何具体数字。
# 项目以「不杜撰数据」为诚实性原则，早期版本写过「命中 11 条 / 偏差 4.8%」
# 之类凭空生成的统计量，默认路径就会吐出来，与原则自相矛盾，已全部移除。
# 真实统计请走 A9 编排引擎（_summarize(ctx)），其数字来自证据池可复算。
_LLM_SNIPPETS = (
    "已完成目标拆解，形成子问题与待验证假设清单。",
    "正在检索合规文献源，并按来源逐条记录命中情况。",
    "正在核对证据的可溯源性，标注来源不完整的条目。",
    "正在汇总证据池的元数据统计，数字以证据池实际内容为准。",
    "正在复核结论与证据的对应关系，对缺少直接支持的论断下调表述强度。",
)

_HITL_STAGE = "compute"


class DemoExecutor:
    """轮询 queued 状态的 run，按脚本推进阶段并逐帧发事件。

    若配置了模型（`llm_factory()` 返回可用客户端），阶段内的 `llm.delta` 文本
    改为真实模型输出；否则回落到内置文案。HITL 闸门两种模式都在。
    """

    def __init__(self, db: Any, bus: Any, runs: Any, env: str,
                 tick_seconds: float | None = None, llm_factory: Any = None,
                 search_fn: Any = None) -> None:
        self.db = db
        self.bus = bus
        self.runs = runs
        self.env = env
        self.llm_factory = llm_factory
        self.search_fn = search_fn
        self.tick = tick_seconds if tick_seconds is not None else float(
            os.getenv(TICK_FLAG, "0.55"))
        self.hitl_enabled = _flag(HITL_FLAG, True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[str, dict] = {}
        self._lock = threading.Lock()

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="demo-executor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._adopt_new_runs()
                self._advance_runs()
            except Exception:  # 演示执行器绝不能拖垮主服务
                pass
            self._stop.wait(self.tick)

    # ---------------- 收回新 run ----------------
    def _adopt_new_runs(self) -> None:
        rows = self.db.query(
            "SELECT run_uid, tenant_id, goal FROM runs WHERE status='queued' "
            "ORDER BY created_at ASC LIMIT 20")
        with self._lock:
            for row in rows:
                rid = row["run_uid"]
                if rid in self._active:
                    continue
                self._active[rid] = {
                    "tenant_id": row["tenant_id"],
                    "goal": row["goal"],
                    "stage_idx": -1,
                    "snippet": 0,
                    "waiting_hitl": None,
                    "done": False,
                    "notes": [],
                    "llm_used": False,
                }
                self._set_status(rid, row["tenant_id"], "running", "intake")

    # ---------------- 取消（协作式，与 A9 执行器同一真相源） ----------------
    def _cancelled(self, rid: str) -> bool:
        try:
            return str(self.db.scalar("SELECT status FROM runs WHERE run_uid=?",
                                      (rid,)) or "") == "cancelled"
        except Exception:
            return False

    # ---------------- 推进 ----------------
    def _advance_runs(self) -> None:
        with self._lock:
            snapshot = list(self._active.items())

        for rid, st in snapshot:
            if st["done"]:
                continue
            # 与 A9 一致：节点（阶段）边界自查 runs.status，不强杀线程
            if self._cancelled(rid):
                st["done"] = True
                self._emit(rid, "stage.changed", "demo.cancel", {
                    "stage": "cancelled", "status": "cancelled",
                    "description": "运行已取消，后续阶段不再推进",
                }, event_key=f"demo:{rid}:cancelled")
                continue
            try:
                if st["waiting_hitl"]:
                    self._check_hitl(rid, st)
                    continue
                self._step(rid, st)
            except Exception:
                continue

        with self._lock:
            for rid in [k for k, v in self._active.items() if v["done"]]:
                self._active.pop(rid, None)

    def _step(self, rid: str, st: dict) -> None:
        tid = st["tenant_id"]
        if self._cancelled(rid):        # 阶段边界二次确认，取消后不宣告成功终态
            st["done"] = True
            return
        st["stage_idx"] += 1
        idx = st["stage_idx"]

        if idx >= len(_STAGES):
            self._emit(rid, "run.finished", "demo.review",
                       {"status": "completed", "goal": st["goal"],
                        "references": len(st.get("refs") or []),
                        "artifact": (st.get("artifact") or {}).get("name", "")})
            self._set_status(rid, tid, "completed", "done")
            st["done"] = True
            return

        stage, desc, frames = _STAGES[idx]
        self._set_status(rid, tid, "running", stage)
        self._emit(rid, "stage.changed", f"demo.{stage}",
                   {"stage": stage, "description": desc, "index": idx + 1, "total": len(_STAGES)},
                   event_key=f"demo:{rid}:stage:{stage}")

        chunks = self._stage_text(st, stage, desc, frames)
        for i, text in enumerate(chunks):
            self._emit(rid, "llm.delta", f"demo.{stage}",
                       {"text": text, "seq": i, "stage": stage},
                       event_key=f"demo:{rid}:{stage}:delta:{i}")

        if stage == "retrieve":
            self._do_retrieve(rid, st)

        if stage == "write":
            self._do_write(rid, st)

        if stage == _HITL_STAGE and self.hitl_enabled:
            request_id = f"hitl_{uuid.uuid4().hex[:10]}"
            st["waiting_hitl"] = request_id
            self._set_status(rid, tid, "waiting_hitl", stage)
            self._emit(rid, "hitl.request", "demo.hitl_gate", {
                "request_id": request_id,
                "status": "pending",
                "reason": "即将执行高成本计算（谱图拟合 + 批量统计），需人工确认参数与预算",
                "hypothesis": f"针对目标「{st['goal'][:40]}」的主效应假设可通过加权合并验证",
                "step": "compute.weighted_merge(α=0.05, bootstrap=2000)",
                "execution": json.dumps({"alpha": 0.05, "bootstrap": 2000, "unit": "eV"},
                                        ensure_ascii=False),
                "estimated_cost": 1.284,
                "stage": stage,
            }, event_key=f"demo:{rid}:hitl:{request_id}")

    # ---------------- 检索：真打外部源 ----------------
    def _client(self):
        """拿当前配置的模型客户端；没有就返回 None。"""
        if self.llm_factory is None:
            return None
        try:
            client = self.llm_factory()
        except Exception:
            return None
        return client if getattr(client, "available", False) else None

    def _search_query(self, st: dict) -> str:
        """英文目标直接用；中文目标先让模型转成英文检索式，显著提升命中率。"""
        goal = st["goal"]
        if not re.search(r"[\u4e00-\u9fff]", goal):
            return goal
        client = self._client()
        if client is None:
            return goal
        try:
            text = client.chat([
                {"role": "system",
                 "content": "把中文研究目标转成英文文献检索式。只输出关键词，用空格分隔，"
                            "不要解释、不要引号、不要布尔运算符。"},
                {"role": "user", "content": goal},
            ], max_tokens=60)
            query = (text or "").strip().strip('"').strip("'")
            if query and len(query) <= 200:
                st.setdefault("notes", []).append(f"[retrieve] 检索式：{query}")
                return query
        except Exception as exc:
            st.setdefault("notes", []).append(
                f"[retrieve] 检索式转换失败，改用原目标：{type(exc).__name__}")
        return goal

    def _do_retrieve(self, rid: str, st: dict) -> None:
        """调用学术检索；结果留在 st 里供 write 阶段生成参考文献。

        检索失败**不编造命中**：发一条 hits=0 / traceable=false 的事件说明原因。
        """
        data = None
        query = self._search_query(st)
        st["search_query"] = query
        try:
            if self.search_fn is not None:
                data = self.search_fn(query, 5)
        except Exception as exc:
            st["search_error"] = f"{type(exc).__name__}: {exc}"[:200]

        refs = (data or {}).get("results") or []
        if not refs:
            reason = st.get("search_error") or (data or {}).get("errors") or "未命中"
            self._emit(rid, "citation.resolved", "demo.retrieve", {
                "source": "—", "hits": 0, "confidence": 0.0, "traceable": False,
                "note": f"检索未返回可用结果：{reason}", "stage": "retrieve",
            }, event_key=f"demo:{rid}:citation:none")
            return

        st["refs"] = refs
        grouped: dict[str, list[dict]] = {}
        for item in refs:
            grouped.setdefault(item["source"], []).append(item)

        # 逐源发事件：0 命中也如实显示，否则用户会以为"只搜了一个源"
        for source, count in (data.get("per_source") or {}).items():
            items = grouped.get(source, [])
            if not items:
                self._emit(rid, "citation.resolved", "demo.retrieve", {
                    "source": source, "hits": 0, "confidence": 0.0, "traceable": False,
                    "note": "未命中；中文目标建议配置模型（自动转英文检索式）或改用英文关键词",
                    "stage": "retrieve",
                }, event_key=f"demo:{rid}:citation:{source}")
                continue
            top_conf = max(float(i.get("confidence") or 0) for i in items)
            traceable = any(i.get("doi") or i.get("url") for i in items)
            self._emit(rid, "citation.resolved", "demo.retrieve", {
                "source": source,
                "hits": len(items),
                "confidence": round(top_conf, 2),
                "traceable": traceable,
                "top": [
                    {"title": (i.get("title") or "")[:120], "year": i.get("year", ""),
                     "doi": i.get("doi", ""), "url": i.get("url", "")}
                    for i in items[:3]
                ],
                "stage": "retrieve",
            }, event_key=f"demo:{rid}:citation:{source}")

        for source, message in ((data or {}).get("errors") or {}).items():
            self._emit(rid, "format.issue", "demo.retrieve",
                       {"source": source, "message": str(message)[:200], "stage": "retrieve"},
                       event_key=f"demo:{rid}:citation-error:{source}")

        st.setdefault("notes", []).append(
            f"[retrieve] 命中 {len(refs)} 条，来源 {', '.join(grouped)}")

    # ---------------- 撰写：真写产物文件 ----------------
    def _do_write(self, rid: str, st: dict) -> None:
        from .llm import artifacts_dir

        refs = st.get("refs") or []
        lines = [
            f"# {st['goal']}",
            "",
            "> 由 SciAgent 生成；阶段内容来自所选模型，参考文献来自公开学术源检索。",
            "",
            "## 摘要",
            "",
            *[f"- {t}" for t in st.get("notes", [])[:6]],
            "",
            "## 参考文献",
            "",
        ]
        if refs:
            for i, item in enumerate(refs, 1):
                authors = ", ".join(item.get("authors") or []) or "佚名"
                venue = item.get("venue") or item.get("source")
                lines.append(
                    f"{i}. {authors}. {item.get('title', '')}. {venue}, {item.get('year', 'n.d.')}. "
                    f"{item.get('url') or ('https://doi.org/' + item['doi'] if item.get('doi') else '')}"
                )
        else:
            lines.append("_本次运行未检索到可引用的文献（检索源不可用或未命中）。_")

        content = "\n".join(lines) + "\n"
        try:
            target = artifacts_dir() / rid
            target.mkdir(parents=True, exist_ok=True)
            path = target / "review.md"
            path.write_text(content, encoding="utf-8")
            size = path.stat().st_size
            self.runs.register_artifact(st["tenant_id"], rid, "review.md", str(path), size)
            st["artifact"] = {"name": "review.md", "size_bytes": size,
                              "references": len(refs), "media_type": "text/markdown"}
            self._emit(rid, "node.finished", "demo.write",
                       {"artifact": st["artifact"]}, event_key=f"demo:{rid}:artifact")
        except Exception as exc:
            st["artifact_error"] = f"{type(exc).__name__}: {exc}"[:200]
            self._emit(rid, "format.issue", "demo.write",
                       {"message": f"产物写入失败：{st['artifact_error']}"},
                       event_key=f"demo:{rid}:artifact-error")

    # ---------------- 阶段文本：真实模型优先 ----------------
    _SYSTEM_PROMPT = (
        "你是科研协作平台中的专业智能体。请针对给定研究目标与当前阶段，输出简洁、"
        "可执行、基于证据的中文分析（2-4 句），不要寒暄、不要重复目标原文。"
    )

    def _stage_text(self, st: dict, stage: str, desc: str, frames: int) -> list[str]:
        """有可用模型就真跑；否则回落到内置文案。失败不阻断流程。"""
        client = self._client()

        if client is not None:
            history = "\n".join(st.get("notes", []))[-1200:]
            user = (
                f"研究目标：{st['goal']}\n"
                f"当前阶段：{stage}（{desc}）\n"
                + (f"前序结论：\n{history}\n" if history else "")
                + "请给出本阶段的要点输出。"
            )
            try:
                text = client.chat([
                    {"role": "system", "content": self._SYSTEM_PROMPT},
                    {"role": "user", "content": user},
                ], max_tokens=500)
                if text:
                    st["llm_used"] = True
                    st.setdefault("notes", []).append(f"[{stage}] {text[:300]}")
                    return self._split(text, frames)
            except Exception as exc:  # 模型故障降级，不影响 run 走完
                st.setdefault("notes", []).append(f"[{stage}] 模型调用失败：{type(exc).__name__}")
                try:
                    self.runs.audit.record(
                        st["tenant_id"], "llm.call_failed", "demo-executor",
                        "llm", stage, reason=str(exc)[:200])
                except Exception:
                    pass

        idx = max(0, st["stage_idx"])
        return [_LLM_SNIPPETS[(idx + i) % len(_LLM_SNIPPETS)] for i in range(frames)]

    @staticmethod
    def _split(text: str, frames: int) -> list[str]:
        """把整段回答切成若干片，前端按帧渲染更自然。"""
        text = text.strip()
        if frames <= 1 or len(text) <= 80:
            return [text]
        step = max(1, len(text) // frames)
        parts = [text[i:i + step] for i in range(0, len(text), step)]
        return parts or [text]

    # ---------------- HITL 裁决 ----------------
    def _check_hitl(self, rid: str, st: dict) -> None:
        request_id = st["waiting_hitl"]
        rows = self.db.query(
            "SELECT decision, reason FROM hitl_requests WHERE run_id=? AND request_id=?",
            (rid, request_id))
        if not rows:
            return
        decision = rows[0]["decision"]
        st["waiting_hitl"] = None
        self._emit(rid, "hitl.request", "demo.hitl_gate",
                   {"request_id": request_id, "status": "decided", "decision": decision,
                    "reason": rows[0]["reason"] or ""},
                   event_key=f"demo:{rid}:hitl-decided:{request_id}")
        if decision == "reject":
            self._emit(rid, "run.finished", "demo.hitl_gate",
                       {"status": "rejected", "note": "人工驳回，流程终止"})
            self._set_status(rid, st["tenant_id"], "rejected", "halted")
            st["done"] = True

    # ---------------- 工具 ----------------
    def _emit(self, rid: str, etype: str, node: str, payload: dict,
              event_key: str | None = None) -> None:
        try:
            self.bus.append(rid, etype, node, payload,
                            tenant_id=payload.get("tenant_id", ""), event_key=event_key)
            time.sleep(self.tick * 0.5)
        except Exception:
            pass

    def _set_status(self, rid: str, tenant_id: str, status: str, stage: str) -> None:
        # 取消后不能把 cancelled 改回去（双保险：内存检查 + SQL 条件）
        if status != "cancelled" and self._cancelled(rid):
            return
        try:
            self.db.execute(
                "UPDATE runs SET status=?, stage=?, updated_at=? WHERE run_uid=? "
                "AND status<>'cancelled'",
                (status, stage, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000Z", rid))
        except Exception:
            pass
