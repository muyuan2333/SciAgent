"""A9 执行器：把 queued 的 run 真正跑起来（替代演示执行器的生产路径）。

链路：轮询 queued run → A9 Supervisor 拆解 DAG → 落库 tasks 表 →
A9 Dispatcher 逐任务派发 → TaskGraph 执行节点 → 事件流 → run 终态。

开关：
- `SCILOOP_ORCHESTRATOR=1|0`：显式开关，优先于默认值
- 默认：`SCILOOP_ENV=dev` 开，ci/test/prod 关（避免后台线程污染测试）

拆解模式：A9 的 LLM 拆解依赖书生 SDK（`intern_client`），本仓库未安装，
因此拆解固定走 A9 的**离线模板**（`default` / `literature_review` / `experiment_analysis`
按目标关键词选择）。模型能力体现在节点内部（plan/read/verify/write 都会用配置的模型）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from ..services.dispatch_adapter import from_a9
from .actions import (CATEGORY_LABELS, CATEGORY_LITERATURE, classify_category,
                      run_action)
from .tools import (ToolBroker, build_material, decide_and_run, list_directory,
                    read_local_file, split_targets)
from .context import RunContext
from .decompose import LLMSupervisor
from .graph import TaskGraph
from .refusal import (OrchestrationRefused, Refusal, check_decomposition,
                       check_goal)
from .vendor import CapabilityRegistry, Dispatcher, Supervisor, Task, TaskKind

ORCH_FLAG = "SCILOOP_ORCHESTRATOR"
TICK_FLAG = "SCILOOP_ORCH_TICK"
HITL_TIMEOUT_FLAG = "SCILOOP_HITL_TIMEOUT"

_TERMINAL = ("done", "failed", "cancelled", "blocked")

#: 节点级回边时可复用的 TaskKind：结果已留在 RunContext（evidence / citations /
#: memory），重跑只会重复打外部源或重复写库；其余推导类节点才需要重做。
#: 触发回边的是 verify 大面积驳回，而 _reset_for_replan 清掉的正是 claims /
#: verdicts / 派生产物，所以「复用检索、重做推导」是语义一致的切分。
REPLAN_REUSE_KINDS: frozenset[str] = frozenset({
    "plan", "search", "read", "extend", "memory",
})


# ---------------------------------------------------------------- 文件摄入辅助

# 视为「纯文本、可直接解码」的 MIME / 扩展名；其余尝试可选依赖解析，失败则诚实跳过
_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".log",
             ".py", ".js", ".ts", ".java", ".c", ".cpp", ".h", ".go", ".rs", ".rb",
             ".yaml", ".yml", ".toml", ".tex", ".rst", ".html", ".htm", ".xml", ".sql"}

_CHUNK_SIZE = 2500
_MAX_CHUNKS = 24


def _decode_text(raw: bytes, mime: str, filename: str) -> str | None:
    """尽力把文件字节解码成文本。

    纯文本类直接按 utf-8（失败回退 latin-1/gbk）解码；PDF/DOCX 走可选依赖，
    缺失依赖或解析失败返回 None（调用方据此诚实跳过，绝不伪造内容）。
    """
    ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "")
    if any(mime.startswith(p) for p in _TEXT_MIME_PREFIXES) or ext in _TEXT_EXT:
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return None
    if ext == "pdf":
        try:
            from pypdf import PdfReader
        except Exception:
            try:
                from PyPDF2 import PdfReader  # type: ignore
            except Exception:
                return None
        try:
            return "\n".join((p.extract_text() or "") for p in PdfReader(raw).pages)
        except Exception:
            return None
    if ext in ("docx", "doc"):
        try:
            from docx import Document  # type: ignore
        except Exception:
            return None
        try:
            return "\n".join(p.text for p in Document(raw).paragraphs)
        except Exception:
            return None
    # 其它二进制：不猜测、不伪造
    return None


def _chunk_text(text: str, size: int = _CHUNK_SIZE, max_chunks: int = _MAX_CHUNKS) -> list[str]:
    """按段落聚合成不超过 size 的片段，避免把一句话从中间切断。"""
    text = (text or "").strip()
    if not text:
        return []
    paras = [p for p in text.split("\n\n") if p.strip()]
    if not paras:
        paras = [text]
    chunks: list[str] = []
    buf = ""
    for p in paras:
        if len(buf) + len(p) + 2 <= size:
            buf = (buf + "\n\n" + p) if buf else p
            continue
        if buf:
            chunks.append(buf)
        # 单段超长：硬切
        if len(p) > size:
            for i in range(0, len(p), size):
                chunks.append(p[i:i + size])
            buf = ""
        else:
            buf = p
    if buf:
        chunks.append(buf)
    return chunks[:max_chunks]



def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def orchestrator_enabled(env: str) -> bool:
    """显式开关优先；否则仅 dev 默认开启。

    兼容保护：若调用方显式设置了 `SCILOOP_DEMO_EXECUTOR`（既有测试与演示脚本会这么干），
    且没有显式指定 `SCILOOP_ORCHESTRATOR`，则不抢占——保持原有行为不被悄悄改变。
    """
    raw = os.getenv(ORCH_FLAG)
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if os.getenv("SCILOOP_DEMO_EXECUTOR") is not None:
        return False
    return env.strip().lower() == "dev"


def pick_template(goal: str) -> str:
    """按目标关键词选 A9 离线模板；命中不了就用 default。"""
    text = (goal or "").lower()
    if any(k in goal for k in ("综述", "文献", "review", "survey")) or "literature" in text:
        return "literature_review"
    if any(k in goal for k in ("实验", "数据", "建模", "回归", "统计")):
        return "experiment_analysis"
    if any(k in text for k in ("experiment", "analysis", "regression", "model")):
        return "experiment_analysis"
    return "default"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class OrchestratorExecutor:
    """一个 run 一个线程：多个 run 并行推进，互不阻塞。"""

    def __init__(self, db: Any, bus: Any, runs: Any, env: str,
                 llm_factory: Any = None, search_fn: Any = None,
                 tick_seconds: float | None = None,
                 hitl_timeout: float | None = None,
                 template: str | None = None,
                 hitl_enabled: bool | None = None,
                 file_service: Any = None,
                 plugins: Any = None,
                 memory: Any = None) -> None:
        self.db = db
        self.bus = bus
        self.runs = runs
        self.env = env
        self.file_service = file_service
        self.plugins = plugins
        self.memory = memory
        self.llm_factory = llm_factory
        self.search_fn = search_fn
        self.tick = tick_seconds if tick_seconds is not None else float(
            os.getenv(TICK_FLAG, "0.6"))
        self.hitl_timeout = hitl_timeout if hitl_timeout is not None else float(
            os.getenv(HITL_TIMEOUT_FLAG, "900"))
        self.template = template
        self.hitl_enabled = (_flag("SCILOOP_ORCH_HITL", True)
                             if hitl_enabled is None else hitl_enabled)
        self._stop = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._workers: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if self._loop_thread and self._loop_thread.is_alive():
            return
        self._stop.clear()
        self._loop_thread = threading.Thread(target=self._loop, name="a9-orchestrator", daemon=True)
        self._loop_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._loop_thread:
            self._loop_thread.join(timeout=3)
        for t in list(self._workers.values()):
            t.join(timeout=1)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._adopt()
            except Exception:
                pass                            # 编排器绝不能拖垮主服务
            self._stop.wait(self.tick)

    def _adopt(self) -> None:
        with self._lock:
            alive = {k: v for k, v in self._workers.items() if v.is_alive()}
            self._workers = alive
            free = max(1, 8) - len(alive)
        if free <= 0:
            return
        rows = self.db.query(
            "SELECT run_uid, tenant_id, goal, brief_json FROM runs "
            "WHERE status='queued' ORDER BY created_at ASC LIMIT ?", (free,))
        for row in rows:
            rid = row["run_uid"]
            with self._lock:
                if rid in self._workers:
                    continue
            thread = threading.Thread(
                target=self._execute_safe, name=f"a9-run-{rid}", daemon=True,
                args=(rid, row["tenant_id"], row["goal"], row["brief_json"]))
            with self._lock:
                self._workers[rid] = thread
            thread.start()

    def _execute_safe(self, rid: str, tenant_id: str, goal: str, brief_json: Any) -> None:
        try:
            self._execute(rid, tenant_id, goal, brief_json)
        except OrchestrationRefused as exc:
            # 拒绝是「有意不跑」，报成执行异常会误导排障
            self._refuse(rid, tenant_id, exc.refusal)
        except Exception as exc:
            self._emit(rid, "run.error", "a9.executor",
                       {"message": f"编排执行异常：{type(exc).__name__}: {exc}"[:300], "stage": "executor"},
                       event_key=f"a9:{rid}:error")
            self._set_status(rid, tenant_id, "failed", "error")

    def _refuse(self, rid: str, tenant_id: str, refusal: Refusal) -> None:
        """把拒绝写成可读的结果：说清为什么不行、应该怎么问。"""
        message = refusal.message()
        stage = refusal.stage or "preflight"
        self._emit(rid, "format.issue", f"a9.{stage}", {
            "source": stage, "message": refusal.reason, "suggestion": refusal.suggestion,
            "detail": refusal.detail, "stage": "intake",
        }, event_key=f"a9:{rid}:{stage}:refused")
        self._emit(rid, "node.finished", f"a9.{stage}", {
            "title": "任务受理检查" if stage == "preflight" else "任务拆解",
            "status": "refused", "ok": False, "summary": refusal.reason,
            "stage": "intake",
        }, event_key=f"a9:{rid}:{stage}:refused:done")
        self._emit(rid, "run.error", f"a9.{stage}", {
            "message": message, "stage": "refused", "reason": refusal.reason,
        }, event_key=f"a9:{rid}:refused")
        self._set_status(rid, tenant_id, "failed", "refused")

    # ---------------- 取消（协作式） ----------------
    def _cancelled(self, rid: str) -> bool:
        """读 runs.status。优先用 RunService 的封装；单测注入的假 runs 也能用。

        用 getattr：测试里有通过 ``__new__`` 造的半成品实例（只测纯逻辑，
        没有 db/runs 属性），不能因为探测取消就把它们弄崩。
        """
        svc = getattr(self, "runs", None)
        if svc is not None and hasattr(svc, "is_cancelled"):
            try:
                return bool(svc.is_cancelled(rid))
            except Exception:
                return False
        db = getattr(self, "db", None)
        if db is None:
            return False
        try:
            return str(db.scalar("SELECT status FROM runs WHERE run_uid=?",
                                 (rid,)) or "") == "cancelled"
        except Exception:
            return False

    def _workspace_of(self, rid: str) -> str:
        """run 的工作空间归属（空串 = 默认空间）。

        记忆的 ns_id 由它派生：不同空间写的结论不会串到另一个课题里。
        """
        db = getattr(self, "db", None)
        if db is None:
            return ""
        try:
            return str(db.scalar("SELECT workspace_id FROM runs WHERE run_uid=?",
                                 (rid,)) or "")
        except Exception:
            return ""

    # ---------------- 主流程 ----------------
    def _execute(self, rid: str, tenant_id: str, goal: str, brief_json: Any) -> None:
        # adopt 与 _execute 之间有时间窗：queued 阶段被取消的 run 不能再被拉回 running
        if self._cancelled(rid):
            return
        self._set_status(rid, tenant_id, "running", "plan")

        brief = self._parse(brief_json, {})

        # 任务分类：文献分析走 A9 DAG，通用办公/代码开发走通用任务通道直接执行。
        # 之前没有这一层，「在桌面建个 Word 文档」会被当研究课题去检索文献，
        # 命中 0 条后写出一篇「证据不足」的综述——整条链路问错了问题。
        category, category_reason = classify_category(goal, brief)
        intent = "research" if category == CATEGORY_LITERATURE else "action"
        label = CATEGORY_LABELS.get(category, category)
        self._emit(rid, "stage.changed", "a9.intent", {
            "stage": "intake",
            "description": f"{label}：{category_reason}",
            "intent": intent, "category": category, "category_label": label,
            "intent_reason": category_reason,
        }, event_key=f"a9:{rid}:intent")
        if intent == "action":
            self._execute_action(rid, tenant_id, goal, brief, category_reason, category)
            return

        # 闸 1：问题本身是否值得跑（太短/寒暄/没对象/超长 → 直接拒绝并给改写建议）
        refusal = check_goal(goal)
        if refusal is not None:
            raise OrchestrationRefused(refusal)

        template = self.template or pick_template(goal)
        supervisor, decompose_mode = self._make_supervisor(rid, template)

        # 拆解是一次**阻塞**的模型调用（8B 本地模型实测 60~90 秒），期间没有任何事件，
        # 前端只能盯着「…」看，用户会以为卡死。开跑前先说明在做什么、大概要多久。
        self._emit(rid, "stage.changed", "a9.supervisor", {
            "stage": "plan", "status": "running",
            "description": "正在用模型拆解任务（通常 30–90 秒，本地小模型更久）",
            "decompose": decompose_mode,
        }, event_key=f"a9:{rid}:plan:running")
        _t0 = time.monotonic()
        tasks, hint = supervisor.decompose({"goal": goal, "brief": brief}, template=template)
        _elapsed = time.monotonic() - _t0
        decompose_mode = getattr(supervisor, "last_mode", decompose_mode)
        decompose_error = getattr(supervisor, "last_error", "")

        # 闸 2：模型在却拆不出来 → 拒绝，不套离线模板硬跑（否则会产出一份无关综述）
        llm_configured = self._llm() is not None
        forced_offline = (os.getenv("SCILOOP_DECOMPOSE") or "").strip().lower() == "offline"
        refusal = check_decomposition(decompose_mode, decompose_error,
                                      llm_configured, forced_offline)
        if refusal is not None:
            raise OrchestrationRefused(refusal)

        tasks = self._prepare_tasks(tasks)
        self._persist_tasks(rid, tenant_id, tasks)

        self._emit(rid, "stage.changed", "a9.supervisor", {
            "stage": "plan",
            "description": f"拆解为 {len(tasks)} 个任务（模板 {template}，用时 {_elapsed:.0f}s）",
            "index": 0, "total": len(tasks),
            "tasks": [{"task_id": t.task_id, "kind": getattr(t.kind, "value", str(t.kind)),
                       "title": t.title, "depends_on": t.depends_on} for t in tasks],
            "granularity": round(hint.granularity_score, 3),
            "parallel_benefit": round(hint.parallel_benefit, 3),
            "elapsed_s": round(_elapsed, 1),   # 拆解耗时（前端可据此解释「为什么慢」）
            "decompose": decompose_mode,       # llm | offline（模型拆解失败会在这标注原因）
            "decompose_error": decompose_error,
        }, event_key=f"a9:{rid}:supervisor:plan")

        registry = CapabilityRegistry()
        try:
            registry.load_roster()
        except Exception as exc:
            self._emit(rid, "format.issue", "a9.supervisor", {
                "source": "roster", "message": f"角色声明加载失败：{type(exc).__name__}",
                "stage": "plan"}, event_key=f"a9:{rid}:roster:error")
        dispatcher = Dispatcher(registry)

        ctx = RunContext(
            run_id=rid, tenant_id=tenant_id, goal=goal,
            workspace_id=self._workspace_of(rid),
            db=self.db, bus=self.bus, runs=self.runs,
            llm=self._llm(), search_fn=self.search_fn,
            emit=lambda etype, node, payload, event_key=None: self._emit(
                rid, etype, node, payload, event_key=event_key),
            constraints=brief.get("constraints") or {}, brief=brief,
            memory=self.memory,
        )

        # 文件分析的关键一环：把随 run 上传的文件注入 ctx.evidence，
        # 否则 read/compute 节点面对的是空证据池（表现为「无待读文献」）。
        # 这一步在图执行之前完成，等价于一个隐式 intake 节点。
        self._intake_kb(rid, tenant_id, ctx)
        self._intake_files(rid, tenant_id, ctx, brief)

        graph = TaskGraph(
            tasks, ctx, dispatcher=dispatcher, max_attempts=2,
            hitl_gate=(self._make_hitl_gate(rid, tenant_id, len(tasks))
                       if self.hitl_enabled else None),
            cancel_check=lambda: self._cancelled(rid))
        result = graph.run()

        # 「验不过就重写」：判定大面积不通过时重跑一轮（受上限约束）。
        # 以前 verify 的结论只影响一次成稿，DAG 单趟；这里补上回边的最小可用形态。
        result = self._maybe_replan(rid, tenant_id, ctx, result, tasks, dispatcher)

        self._finalize(rid, tenant_id, goal, ctx, result, category,
                       template=template, decompose_mode=decompose_mode)

    # ---------------------------------------------------- 回边（重规划）
    def _max_iterations(self) -> int:
        try:
            return max(1, min(3, int(os.getenv("SCILOOP_MAX_ITERATIONS", "2"))))
        except (TypeError, ValueError):
            return 2

    def _needs_replan(self, ctx: RunContext, result: Any) -> tuple[bool, str]:
        """质量裁决：驳回比例过高才重做。证据太少时不折腾——重跑也不会有新东西。"""
        if str(getattr(result, "status", "")) != "completed":
            return False, ""
        verdicts = getattr(ctx, "claim_verdicts", {}) or {}
        claims = getattr(ctx, "claims", []) or []
        if len(claims) < 2 or len(verdicts) < 2:
            return False, "论断太少，重跑无意义"
        # 只有语义校验（有模型）才值得重做。纯元数据判定重跑一万次也还是同一批 DOI，
        # 白白翻倍耗时——这条短路同时也是性能护栏。
        modes = {str(v.get("mode") or "") for v in verdicts.values()}
        if modes and modes <= {"metadata_only"}:
            return False, "仅元数据判定（未配置模型），重跑不会改善"
        rejected = sum(1 for v in verdicts.values()
                       if str(v.get("verdict")) in ("unsupported", "contradicted"))
        ratio = rejected / max(1, len(verdicts))
        try:
            threshold = float(os.getenv("SCILOOP_REPLAN_RATIO", "0.5"))
        except (TypeError, ValueError):
            threshold = 0.5
        if ratio < threshold:
            return False, f"驳回比例 {ratio:.0%} < 阈值 {threshold:.0%}"
        return True, f"驳回比例 {ratio:.0%} ≥ 阈值 {threshold:.0%}（{rejected}/{len(verdicts)}）"

    def _reset_for_replan(self, ctx: RunContext) -> None:
        """只清「本轮推导出来的东西」，保留检索结果——重跑不该再打一遍外部源。"""
        # read 节点会被复用，保留其提取的论断供 verify 重做。
        ctx.verified_claims = set()
        ctx.claim_verdicts = {}
        for name in ("review.md", "review_report.json", "analysis.json"):
            ctx.artifacts.pop(name, None)

    @staticmethod
    def _replan_scope(tasks: list[Any]) -> tuple[list[Any], frozenset[str], dict]:
        """算出「这一轮回边到底重做哪些节点」。

        1. 复用类（search/read/extend/memory/plan）不动：结果已在 ctx，重跑会重复
           打外部源 / 重复写库；其余推导类节点才需要重新生成。
        2. 传播闭包：任何依赖了重做节点的任务必须一起重做。否则它会拿着上一轮
           的旧推导结果，却宣称自己依赖的是新结果——这是最隐蔽的不一致。
        3. 极端情况（全是复用类 / 空图）退回整趟重跑，保持旧行为不退化。

        返回 (本轮要执行的 tasks, 复用节点 id 集合, 事件里带的 scope 摘要)。
        """
        def kind(t: Any) -> str:
            k = getattr(t, "kind", "")
            return getattr(k, "value", str(k))

        rerun_ids = {t.task_id for t in tasks if kind(t) not in REPLAN_REUSE_KINDS}
        changed = True
        while changed:
            changed = False
            for t in tasks:
                if t.task_id in rerun_ids:
                    continue
                if any(d in rerun_ids for d in (getattr(t, "depends_on", []) or [])):
                    rerun_ids.add(t.task_id)
                    changed = True

        def meta(mode: str, rerun: list[Any], kept: frozenset[str]) -> dict:
            return {
                "mode": mode,
                "rerun_count": len(rerun), "kept_count": len(kept),
                "rerun_kinds": sorted({kind(t) for t in rerun}),
                "kept_kinds": sorted({kind(t) for t in tasks
                                      if t.task_id in kept}),
            }

        if not rerun_ids:
            return list(tasks), frozenset(), meta("full", list(tasks), frozenset())
        rerun = [t for t in tasks if t.task_id in rerun_ids]
        kept = frozenset(t.task_id for t in tasks if t.task_id not in rerun_ids)
        return rerun, kept, meta("node_scoped", rerun, kept)

    def _maybe_replan(self, rid: str, tenant_id: str, ctx: RunContext,
                      result: Any, tasks: list[Any], dispatcher: Any) -> Any:
        if self._cancelled(rid):
            return result
        limit = self._max_iterations()
        rerun_tasks, kept_ids, scope = self._replan_scope(tasks)
        while int(getattr(ctx, "iteration", 0) or 0) + 1 < limit:
            need, why = self._needs_replan(ctx, result)
            ctx.iteration = int(getattr(ctx, "iteration", 0) or 0) + 1
            self._emit(rid, "stage.changed", "a9.replan", {
                "stage": "replan", "status": "retry" if need else "settled",
                "iteration": ctx.iteration, "reason": why, "scope": scope,
                "description": (
                    f"判定不达标，按节点级回边重做 {scope['rerun_count']}/{len(tasks)} 个节点"
                    if need else "判定达标，不再重做"),
            }, event_key=f"a9:{rid}:replan:{ctx.iteration}")
            if not need:
                break
            ctx.note(f"[replan] 第 {ctx.iteration} 轮重做：{why}；"
                     f"复用 {scope['kept_count']} 个节点，重做 {scope['rerun_count']} 个")
            if self._cancelled(rid):       # 取消后不再空转重跑一轮
                break
            self._reset_for_replan(ctx)
            graph = TaskGraph(
                rerun_tasks, ctx, dispatcher=dispatcher, max_attempts=2,
                hitl_gate=(self._make_hitl_gate(rid, tenant_id, len(rerun_tasks))
                           if self.hitl_enabled else None),
                cancel_check=lambda: self._cancelled(rid),
                external_done=kept_ids)
            result = graph.run()
        return result

    # ---------------------------------------------------- 通用任务通道（动手请求）

    def _broker(self, rid: str, tenant_id: str) -> ToolBroker:
        return ToolBroker(
            self.plugins, tenant_id,
            publish=lambda etype, node, payload, key=None: self._emit(
                rid, etype, node, payload, event_key=key),
            run_id=rid, workspace_root=self._workspace_root(rid, tenant_id))

    def _workspace_root(self, rid: str, tenant_id: str) -> str:
        """该 run 所属工作空间绑定的根目录；没绑定就返回空串（不限制）。

        读库而不是走缓存：用户可能刚给空间改了根目录，下一次调用就该生效。
        任何异常都当作「没绑定」——路径围栏不该因为读库失败把整条链卡死，
        真正的隔离失效会由「根目录为空 → 不限制」这条语义如实体现。
        """
        try:
            from ..services.workspaces import WorkspaceService

            ws_id = self._workspace_of(rid)
            return WorkspaceService(self.db).root_of(tenant_id, ws_id)
        except Exception:
            return ""

    def _gather_material(self, rid: str, tenant_id: str, goal: str,
                         broker: ToolBroker) -> str:
        """生成文件前先取真实资料：先按路径确定性读取，再让模型自选工具。"""
        if not broker.enabled:
            return ""
        blocks: list[tuple[str, str]] = []
        files, dirs = split_targets(goal)
        if files:
            for path in files[:2]:
                text, ref, err = read_local_file(broker, path, node="a9.tool")
                if text:
                    blocks.append((f"{os.path.basename(path)}（{ref}）", text))
                else:
                    self._emit(rid, "tool.result", "a9.tool", {
                        "tool": "read", "path": path, "ok": False, "error": err,
                    }, event_key=f"a9:{rid}:tool:readfail")
        elif dirs:
            # 只给了目录：列一下有什么，别把目录当文件读
            text, ref, err = list_directory(broker, dirs[0], node="a9.tool")
            if text:
                blocks.append((f"{os.path.basename(dirs[0])}/（{ref}）", text))
        else:
            for out in decide_and_run(broker, self._llm(), goal):
                if out.get("ok") and out.get("text"):
                    blocks.append((f"{out['plugin_id']}:{out['tool']}", out["text"]))
        return build_material(blocks)

    def _execute_action(self, rid: str, tenant_id: str, goal: str,
                        brief: dict, intent_reason: str, category: str = "") -> None:
        """不检索、不写综述：直接把用户要的文件/目录建出来并登记为产物。"""
        self._set_status(rid, tenant_id, "running", "executing")
        broker = self._broker(rid, tenant_id)
        try:
            material = self._gather_material(rid, tenant_id, goal, broker)
        except Exception as exc:                    # 工具挂了也不能拖垮建文件
            material = ""
            self._emit(rid, "tool.result", "a9.tool", {
                "ok": False, "error": f"{type(exc).__name__}: {exc}"[:200],
            }, event_key=f"a9:{rid}:tool:error")
        out = run_action(
            goal=goal, brief=brief, tenant_id=tenant_id,
            llm=self._llm(), file_service=self.file_service,
            emit=lambda etype, node, payload, key=None: self._emit(
                rid, etype, node, payload, event_key=key),
            run_id=rid, category=category, material=material,
            workspace_root=self._workspace_root(rid, tenant_id),
        )

        artifacts: list[str] = []
        if out.ok and out.path:
            artifacts = [out.filename]
            try:
                if self.runs is not None:
                    self.runs.register_artifact(
                        tenant_id, rid, out.filename, out.path, out.size_bytes)
            except Exception:
                pass        # 登记失败不影响文件已经落到磁盘这一事实

        try:
            if self.runs is not None:
                self.runs.update_state(tenant_id, rid, {
                    "artifacts": artifacts,
                    "action": out.as_payload(),
                    "category": category,
                    "metrics": {"n_evidence": 0, "n_citations": 0, "n_claims": 0,
                                "llm_used": out.llm_used},
                }, stage="executing" if out.ok else "failed")
        except Exception:
            pass

        if self._cancelled(rid):
            # 动作已经落到磁盘是既成事实，但不再对外宣告「成功终态」——
            # 取消帧已由 API 发出，重复发 completed 会把前端状态改回去。
            self._emit(rid, "stage.changed", "a9.cancel", {
                "stage": "cancelled", "status": "cancelled",
                "description": "运行已取消，动作产物保留但不宣告成功终态",
            }, event_key=f"a9:{rid}:action:cancelled")
            return

        self._emit(rid, "run.finished", "a9.action", {
            "status": "completed" if out.ok else "failed",
            "detail": "action" if out.ok else "action_failed",
            "goal": goal,
            "intent": "action",
            "category": category,
            "category_label": CATEGORY_LABELS.get(category, category),
            "intent_reason": intent_reason,
            "action_kind": out.kind,
            "artifact": ({"name": out.filename, "size_bytes": out.size_bytes}
                         if out.ok else None),
            "artifacts": artifacts,
            "output_path": out.path,
            "message": out.message,
            "llm_used": out.llm_used,
        }, event_key=f"a9:{rid}:finished")
        self._set_status(rid, tenant_id, "completed" if out.ok else "failed",
                         "done" if out.ok else "failed")

    # ---------------------------------------------------- 知识库与文件摄入（隐式 intake）

    def _intake_kb(self, rid: str, tenant_id: str, ctx: RunContext) -> None:
        rows = self.db.query(
            "SELECT kb_ids_json FROM runs WHERE tenant_id=? AND run_uid=?",
            (tenant_id, rid))
        ids = self._parse(rows[0]["kb_ids_json"], []) if rows else []
        if not ids:
            return
        from kb.service.kb import KBService

        kb = KBService(self.db)
        count = 0
        for raw_id in ids:
            try:
                collection_id = int(raw_id)
                if kb.get_collection(tenant_id, collection_id) is None:
                    raise ValueError("集合不存在或不属于当前用户")
                items = kb.list_items(tenant_id, [collection_id], limit=20)["items"]
                for item in items:
                    content = item.get("content_json") or {}
                    if not isinstance(content, dict):
                        continue
                    ctx.evidence.append({
                        "source": "knowledge_base", "id": str(item["id"]),
                        "title": item.get("title") or "知识库条目",
                        "abstract": content.get("abstract") or content.get("text") or "",
                        "authors": content.get("authors") or [],
                        "year": content.get("year") or "",
                        "venue": content.get("venue") or "",
                        "doi": content.get("doi") or "",
                        "url": content.get("url") or "",
                        "confidence": content.get("confidence") or 0.5,
                    })
                    count += 1
            except (TypeError, ValueError, KeyError) as exc:
                self._emit(rid, "format.issue", "a9.kb", {
                    "source": "knowledge_base", "message": str(exc)[:180],
                    "stage": "intake"})
        ctx.citations = list(ctx.evidence)
        ctx.note(f"[intake] 指定知识库载入 {count} 条资料")

    def _intake_files(self, rid: str, tenant_id: str, ctx: RunContext, brief: dict) -> None:
        """把随 run 上传的文件解析后注入 ctx.evidence。

        这是「文件分析」能真正读到文档内容的关键：上传文件经 /v1/files/upload 落盘，
        其 file_id 随 run 的 brief.file_ids 传入；这里取回内容、解码、切块，作为
        source=upload 的证据条目喂给下游 read/compute 节点。
        """
        file_ids = list(brief.get("file_ids") or [])
        if not file_ids or not self.file_service:
            # 没有上传文件时，若目标里写了本地路径，尝试经 MCP 读进来
            self._intake_local_paths(rid, tenant_id, ctx)
            return

        self._emit(rid, "node.started", "intake", {
            "title": "摄入上传文件", "n": len(file_ids), "stage": "intake",
        }, event_key=f"a9:{rid}:intake:start")

        seeded_files = 0
        total_chars = 0
        total_chunks = 0
        for fid in file_ids:
            info = self.file_service.get_file(tenant_id, fid)
            raw = self.file_service.get_file_content(tenant_id, fid)
            if not info or raw is None:
                ctx.note(f"[intake] 文件 {fid} 不可用，已跳过")
                continue
            text = _decode_text(raw, info.mime_type or "", info.filename or "")
            if text is None:
                ctx.note(f"[intake] 文件「{info.filename}」为不支持的二进制格式，已跳过正文解析")
                continue
            chunks = _chunk_text(text)
            if not chunks:
                ctx.note(f"[intake] 文件「{info.filename}」解码后为空，已跳过")
                continue
            n = len(chunks)
            for idx, chunk in enumerate(chunks, 1):
                ctx.evidence.append({
                    "title": info.filename if n == 1 else f"{info.filename}（第{idx}/{n}段）",
                    "year": None, "venue": None, "source": "upload",
                    "abstract": chunk, "file_id": fid,
                    "doi": None, "url": None, "confidence": 1.0,
                    "traceable": True, "kind": "upload",
                })
            seeded_files += 1
            total_chars += len(text)
            total_chunks += n
            ctx.note(f"[intake] 摄入「{info.filename}」：{len(text)} 字符，切 {n} 段")

        if seeded_files:
            # 上传文件本身就是可引用来源：同步进 citations，否则当 plan 不含 search 节点时
            # ctx.citations 永远为空，最终报告的「参考文献」会把刚分析过的文档也漏掉。
            ctx.citations = list(ctx.evidence)
            ctx.note(f"[intake] 共摄入 {seeded_files} 个文件、{total_chars} 字符，"
                     f"证据池新增 {total_chunks} 段")
        self._emit(rid, "node.finished", "intake", {
            "title": "摄入上传文件",
            "summary": f"已摄入 {seeded_files} 个文件、{total_chunks} 段（{total_chars} 字符）"
                       if seeded_files else "无可用文件",
            "stage": "intake",
        }, event_key=f"a9:{rid}:intake:done")
        if seeded_files:
            self._publish_evidence_state(rid, tenant_id, ctx)

    def _publish_evidence_state(self, rid: str, tenant_id: str, ctx: RunContext) -> None:
        """intake 之后就把证据数投影进 state。

        否则 `/state` 在 run 结束前 evidence 恒为 0，前端看起来像「什么都没读到」，
        实际证据池里已经有东西了。
        """
        try:
            if self.runs is None:
                return
            self.runs.update_state(tenant_id, rid, {
                "evidence": ctx.evidence[:50],
                "citations": ctx.citations[:50],
                "metrics": {
                    "n_evidence": len(ctx.evidence),
                    "n_citations": len(ctx.citations),
                    "n_claims": len(ctx.claims),
                    "llm_used": ctx.llm_used,
                },
            }, stage="intake")
        except Exception:
            pass

    def _intake_local_paths(self, rid: str, tenant_id: str, ctx: RunContext) -> None:
        """目标里出现本地文件路径时，经 MCP（filesystem server）读入证据池。

        没有接入文件读取工具就如实跳过——不假装读过。
        """
        files, dirs = split_targets(ctx.goal)
        paths = files[:2]
        if not paths:
            if dirs:
                ctx.note("[intake] 只给了目录，未指定具体文件，已跳过（可指定到文件）")
            return
        broker = self._broker(rid, tenant_id)
        if not broker.enabled or broker.find_read_tool() is None:
            ctx.note("[intake] 目标里含本地路径，但未接入文件读取工具，已跳过")
            self._emit(rid, "node.finished", "intake", {
                "title": "读取本地文件", "stage": "intake",
                "summary": "未接入文件读取工具（filesystem MCP），已跳过",
            }, event_key=f"a9:{rid}:intake:local:skip")
            return

        self._emit(rid, "node.started", "intake", {
            "title": "读取本地文件", "n": len(paths), "stage": "intake",
            "paths": paths,
        }, event_key=f"a9:{rid}:intake:local:start")

        seeded = 0
        for path in paths:
            text, ref, err = read_local_file(broker, path, node="a9.tool.intake")
            if not text:
                ctx.note(f"[intake] 读取「{path}」失败：{err}")
                continue
            chunks = _chunk_text(text)
            for idx, chunk in enumerate(chunks, 1):
                ctx.evidence.append({
                    "title": (os.path.basename(path) if len(chunks) == 1
                              else f"{os.path.basename(path)}（第{idx}/{len(chunks)}段）"),
                    "year": None, "venue": None, "source": "mcp",
                    "abstract": chunk, "path": path, "tool": ref,
                    "doi": None, "url": None, "confidence": 1.0,
                    "traceable": True, "kind": "local_file",
                })
            ctx.citations = list(ctx.evidence)
            seeded += 1
            ctx.note(f"[intake] 经 {ref} 读入「{path}」：{len(text)} 字符，切 {len(chunks)} 段")

        self._emit(rid, "node.finished", "intake", {
            "title": "读取本地文件", "stage": "intake",
            "summary": f"经 MCP 读入 {seeded} 个文件，证据池新增 {len(ctx.evidence)} 段"
                       if seeded else "未读到可用内容",
        }, event_key=f"a9:{rid}:intake:local:done")
        if seeded:
            self._publish_evidence_state(rid, tenant_id, ctx)

    def _finalize(self, rid: str, tenant_id: str, goal: str,
                  ctx: RunContext, result: Any, category: str = "",
                  template: str = "", decompose_mode: str = "") -> None:
        # 取消是终态：不再投影成功状态、不再发第二帧 run.finished、不写复现清单
        # 与长期记忆（被中途放弃的结论不该变成下一轮的「已知事实」）。
        if self._cancelled(rid):
            self._emit(rid, "stage.changed", "a9.cancel", {
                "stage": "cancelled", "status": "cancelled",
                "description": "运行已取消：后续任务停止，不写结论记忆与复现清单",
                "executed": len(result.executed),
            }, event_key=f"a9:{rid}:cancelled:finalize")
            return
        status = {"completed": "completed", "rejected": "rejected",
                  "failed": "failed", "blocked": "blocked"}.get(result.status, "failed")
        run_status = "rejected" if status == "rejected" else (
            "completed" if status == "completed" else "failed")

        # 把证据/引用/统计投影进 checkpoint，供 /v1/runs/{id}/state 读取
        try:
            if self.runs is not None:
                self.runs.update_state(tenant_id, rid, {
                    "category": category,
                    "evidence": ctx.evidence[:50],
                    "citations": ctx.citations[:50],
                    "claims": ctx.claims[:50],
                    "results": ctx.results,
                    "artifacts": sorted(ctx.artifacts),
                    "tasks": [{"task_id": k, **{"state": "done"}} for k in ctx.node_outputs],
                    "metrics": {
                        "n_evidence": len(ctx.evidence),
                        "n_citations": len(ctx.citations),
                        "n_claims": len(ctx.claims),
                        "llm_used": ctx.llm_used,
                    },
                }, stage="review" if status == "completed" else "failed")
        except Exception:
            pass

        # 主产物优先指向正文（review.md），没有正文才退到第一个产物
        primary = "review.md" if "review.md" in ctx.artifacts else next(iter(ctx.artifacts), "")
        self._emit(rid, "run.finished", f"a9.{'review' if status == 'completed' else 'executor'}", {
            "status": run_status,
            "detail": status,
            "goal": goal,
            "references": len(ctx.citations),
            "artifact": primary,
            "artifacts": sorted(ctx.artifacts),
            "executed": len(result.executed),
            "skipped": len(result.skipped),
            "failed": len(result.failed),
            "blocked": len(result.blocked),
            "blocked_reasons": result.blocked,
            "llm_used": ctx.llm_used,
            "note": result.note,
        }, event_key=f"a9:{rid}:finished")
        self._set_status(rid, tenant_id, run_status,
                         "review" if status == "completed" else "failed")

        # 复现清单：记录「同一输入 + 同一模板 + 同一模型」这个组合，产物才算可复现。
        # 失败不影响 run 结果（内部吞异常），但不能因为怕报错就不写。
        try:
            from ..services.manifest import write_manifest
            from ..config import settings as _settings
            self._emit(rid, "stage.changed", "a9.manifest", {
                "stage": "manifest", "status": "writing",
                "description": "生成 run_manifest.json（复现清单）",
            }, event_key=f"a9:{rid}:manifest")
            out = write_manifest(
                self.db, self.runs, tenant_id, rid,
                extra={"template": template, "decompose_mode": decompose_mode,
                       "env": {"env": _settings.env,
                               "executor": "a9-orchestrator"}})
            self._emit(rid, "stage.changed", "a9.manifest", {
                "stage": "manifest",
                "status": "written" if out.get("ok") else "failed",
                "artifact": "run_manifest.json" if out.get("ok") else "",
                "note": "" if out.get("ok") else str(out.get("error"))[:200],
            }, event_key=f"a9:{rid}:manifest:done")
        except Exception as exc:
            ctx.note(f"[manifest] 复现清单生成失败：{type(exc).__name__}")

        # 长期记忆回流（跨轮复利的上游）：只写成功完成、且通过校验的结论。
        # 失败/取消/驳回的 run 不写——被放弃的结论不能变成下一轮的「已知事实」。
        if status == "completed":
            try:
                from ..services.memory_bridge import persist_run_memories
                memo = persist_run_memories(
                    self.memory, self.db, tenant_id, rid, goal, ctx,
                    brief=getattr(ctx, "brief", {}) or {})
                self._emit(rid, "stage.changed", "a9.memory.write", {
                    "stage": "memory",
                    "status": "written" if memo.get("ok") else "skipped",
                    "ok": bool(memo.get("ok")),
                    "written": memo.get("written", 0),
                    "findings": memo.get("findings", 0),
                    "constraints": memo.get("constraints", 0),
                    "skipped": memo.get("skipped", 0),
                    "errors": memo.get("errors", [])[:3],
                    "description": f"长期记忆回流：{memo.get('reason', '')}",
                }, event_key=f"a9:{rid}:memory:write")
                ctx.note(f"[memory] {memo.get('reason', '')}")
            except Exception as exc:
                # 记忆是增强项，绝不让回流异常把已完成的 run 判成失败
                ctx.note(f"[memory] 回流异常（已忽略）：{type(exc).__name__}")

    # ---------------- HITL 闸门 ----------------
    def _make_hitl_gate(self, rid: str, tenant_id: str, n_tasks: int):
        def _gate(kind: str, task: Any, ctx: RunContext) -> bool:
            request_id = f"hitl_{uuid.uuid4().hex[:10]}"
            estimate = round(0.12 * max(n_tasks, 1), 3)
            self._emit(rid, "hitl.request", f"a9.{kind}", {
                "request_id": request_id,
                "status": "pending",
                "reason": f"{kind} 节点将执行高成本处理（统计与产物生成），需确认预算与参数",
                "hypothesis": f"针对「{ctx.goal[:40]}」的证据统计可在预算内完成",
                "step": f"{kind}:{getattr(task, 'title', '') or kind}",
                "execution": json.dumps({"kinds": [kind], "n_evidence": len(ctx.evidence),
                                         "llm_used": ctx.llm_used}, ensure_ascii=False),
                "estimated_cost": estimate,
                "stage": kind,
            }, event_key=f"a9:{rid}:hitl:{request_id}:pending")
            self._set_status(rid, tenant_id, "waiting_hitl", kind)

            deadline = time.time() + self.hitl_timeout
            while time.time() < deadline and not self._stop.is_set():
                # 最长可能等待 900s，必须能被取消立刻唤醒（否则「停止」形同虚设）
                if self._cancelled(rid):
                    self._emit(rid, "hitl.request", f"a9.{kind}", {
                        "request_id": request_id, "status": "cancelled",
                        "reason": "运行已被用户取消，闸门不再等待人工裁决", "stage": kind,
                    }, event_key=f"a9:{rid}:hitl:{request_id}:cancelled")
                    return False
                rows = self.db.query(
                    "SELECT decision, reason FROM hitl_requests WHERE run_id=? AND request_id=?",
                    (rid, request_id))
                if rows:
                    decision = str(rows[0]["decision"] or "")
                    self._emit(rid, "hitl.request", f"a9.{kind}", {
                        "request_id": request_id, "status": "decided",
                        "decision": decision, "reason": rows[0]["reason"] or "",
                        "stage": kind,
                    }, event_key=f"a9:{rid}:hitl:{request_id}:decided")
                    self._set_status(rid, tenant_id, "running", kind)
                    return decision in ("approve", "edit")
                time.sleep(0.4)

            self._emit(rid, "hitl.request", f"a9.{kind}", {
                "request_id": request_id, "status": "timeout",
                "reason": f"等待人工裁决超过 {int(self.hitl_timeout)}s，按拒绝处理", "stage": kind,
            }, event_key=f"a9:{rid}:hitl:{request_id}:timeout")
            self._set_status(rid, tenant_id, "running", kind)
            return False
        return _gate

    # ---------------- 拆解器选择 ----------------
    def _make_supervisor(self, rid: str, template: str) -> tuple[Any, str]:
        """有模型且没被强制 offline → 用模型拆 DAG；否则走 A9 离线模板。

        `SCILOOP_DECOMPOSE=offline` 可强制回落（回归/压测时不想打模型）。
        """
        forced = (os.getenv("SCILOOP_DECOMPOSE") or "").strip().lower()
        llm = self._llm()
        if forced == "offline" or llm is None:
            return Supervisor(use_mock=True), "offline"

        def _on_fallback(reason: str) -> None:
            self._emit(rid, "format.issue", "a9.supervisor", {
                "source": "decompose",
                "message": f"模型拆解失败，已回落离线模板：{reason}",
                "stage": "plan",
            }, event_key=f"a9:{rid}:decompose:fallback")

        return LLMSupervisor(llm, template=template, on_fallback=_on_fallback), "llm"

    # ---------------- 落库 / 工具 ----------------
    @staticmethod
    def _prepare_tasks(tasks: list[Any]) -> list[Any]:
        """让 A9 模板与本仓库的节点能力对齐，并补齐模型拆解常漏掉的收尾节点。

        1. 标题/描述含「滚雪球」的 search 任务，语义就是二次扩展检索 →
           改判为 `extend`（否则它拿同一检索式白跑一轮）。
        2. 补 `write`：模型拆解经常只拆出 read/review 而漏掉「写报告」——
           「分析完没有报告」对用户等于没做事。只要有可写的证据来源就补一个。
        3. 补 `cite`：按真实条目生成参考文献（不造假条目）。
        4. 补 `arbitrate`：多源同一 DOI 元数据打架时留痕裁决。
        5. 补 `review`，并把它统一挂到最终产物之后（复核的是最终结果，而不是中间态）。

        说明：先把 `review` 从图里摘出来再算叶子节点，避免「review→cite→review」成环。
        """
        def _kind(t: Any) -> str:
            return getattr(t.kind, "value", str(t.kind))

        for task in tasks:
            text = f"{getattr(task, 'title', '') or ''} {getattr(task, 'description', '') or ''}"
            if _kind(task) == "search" and "滚雪球" in text:
                task.kind = TaskKind.EXTEND

        if not tasks:
            return tasks

        root_id = tasks[0].root_id
        reviews = [t for t in tasks if _kind(t) == "review"]
        body = [t for t in tasks if _kind(t) != "review"]
        if not body:                       # 只剩 review 的极端情况，原样返回
            return list(tasks)

        def _leaves(ts: list[Any]) -> list[Any]:
            upstream = {dep for t in ts for dep in t.depends_on}
            return [t for t in ts if t.task_id not in upstream] or [ts[-1]]

        result = list(body)
        kinds = {_kind(t) for t in result}
        evidence_kinds = {"plan", "search", "read", "compute", "verify", "extend", "memory"}

        if "write" not in kinds and kinds & evidence_kinds:
            leaves = _leaves(result)
            result.append(Task(
                kind=TaskKind.WRITE,
                root_id=root_id,
                rq="RQ-08",
                title="撰写综述正文",
                description="基于已提取论断与真实统计撰写报告正文，禁止杜撰数字或文献",
                depends_on=[t.task_id for t in leaves],
                priority=8,
            ))
            kinds.add("write")

        if "cite" not in kinds:
            leaves = _leaves(result)
            result.append(Task(
                kind=TaskKind.CITE,
                root_id=root_id,
                rq="RQ-09",
                title="生成参考文献",
                description="按真实检索条目生成 BibTeX，不造任何虚构条目",
                depends_on=[t.task_id for t in leaves],
                priority=7,
            ))
            kinds.add("cite")

        if "arbitrate" not in kinds:
            leaves = _leaves(result)
            result.append(Task(
                kind=TaskKind.ARBITRATE,
                root_id=root_id,
                rq="RQ-06",
                title="冲突仲裁",
                description="同一文献多源元数据不一致时留痕裁决，证据不足则升级人工",
                depends_on=[t.task_id for t in leaves],
                priority=6,
            ))

        # review 统一收尾：依赖当前所有终端产物
        tail_ids = [t.task_id for t in _leaves(result)]
        if reviews:
            for rt in reviews:
                rt.depends_on = list(tail_ids)
            result.extend(reviews)
        else:
            result.append(Task(
                kind=TaskKind.REVIEW,
                root_id=root_id,
                rq="RQ-11",
                title="自纠正复核",
                description="核对引用可溯源性、论断判定与统计一致性",
                depends_on=list(tail_ids),
                priority=6,
            ))
        return result

    def _persist_tasks(self, rid: str, tenant_id: str, tasks: list[Any]) -> None:
        ts = _now_iso()
        for task in tasks:
            try:
                row = from_a9(task, tenant_id=tenant_id, run_id=rid)
                row["created_at"] = ts
                row["updated_at"] = ts
                cols = list(row)
                sql = (f"INSERT INTO tasks({','.join(cols)}) "
                       f"VALUES({','.join('?' * len(cols))}) "
                       "ON CONFLICT(task_uid) DO UPDATE SET "
                       + ",".join(f"{c}=excluded.{c}" for c in cols
                                  if c not in ("task_uid", "created_at")))
                self.db.execute(sql, tuple(row[c] for c in cols))
            except Exception as exc:
                self._emit(rid, "format.issue", "a9.supervisor", {
                    "source": "tasks", "message": f"任务落库失败：{type(exc).__name__}: {exc}"[:200],
                    "stage": "plan"}, event_key=f"a9:{rid}:task:{getattr(task, 'task_id', '?')}:persist")

    def _llm(self):
        if self.llm_factory is None:
            return None
        try:
            client = self.llm_factory()
        except Exception:
            return None
        return client if getattr(client, "available", False) else None

    def _emit(self, rid: str, etype: str, node: str, payload: dict,
              event_key: str | None = None) -> None:
        try:
            self.bus.append(rid, etype, node, payload, tenant_id="", event_key=event_key)
        except Exception:
            pass

    def _set_status(self, rid: str, tenant_id: str, status: str, stage: str) -> None:
        # 取消后执行线程不得把状态改回 running/completed/failed——否则 API 置的
        # cancelled 会被后台线程静默覆盖，用户点「停止」看起来没生效。
        if status != "cancelled" and self._cancelled(rid):
            return
        try:
            self.db.execute(
                "UPDATE runs SET status=?, stage=?, updated_at=? WHERE run_uid=? "
                "AND status<>'cancelled'",
                (status, stage, _now_iso(), rid))
        except Exception:
            pass

    @staticmethod
    def _parse(raw: Any, default: Any) -> Any:
        if raw is None or raw == "":
            return default
        if isinstance(raw, (dict, list)):
            return raw
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default
