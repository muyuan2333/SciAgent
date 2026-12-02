"""多 Agent 并行委派（fan-out / fan-in）。

## 这个模块解决什么

把一个目标同时派给多个外部 Agent（或插件），各自跑，等全部到终态后汇总。
典型用法：同一个问题分别问「文献 Agent」「数据 Agent」「代码 Agent」，再合并回答。

## 为什么这里能安全并发（和 DAG 不一样）

* 每一路是一次独立的插件调用（A2A 走 HTTP，MCP 走子进程），**不共享 Python 对象**；
* 每路结果写进 `results[i]` 这个预分配数组的**不同下标**，主线程只做 fan-in，
  不存在「两个线程写同一个 dict」的竞态。

对比 DAG 内部：节点共享同一个 `RunContext`，并发就是无锁写（后写的覆盖先写的），
所以 `graph.py` 的顺序执行是有意的。**本模块不改变这一点**，它并行的是 Agent 之间，
不是节点之间。详见 `docs/parallel-delegation.md`。

## 事件投影（零新增事件类型）

事件类型表是冻结契约，这里不新增，复用既有三类，靠 `a3.fanout` 节点前缀区分：

* `stage.changed` / node=`a3.fanout` / `status=started`：开跑，带路数与并发度
* `tool.call` + `tool.result` / node=`a3.fanout.<label>`：单路的发起与结果
* `stage.changed` / node=`a3.fanout` / `status=joined`：汇总完成（带一致性判定）
* `audit.recorded` / node=`a3.fanout.conflict`：仅在检出分歧时留痕，`resolution=unresolved`

汇总阶段由 `fanin.py` 做一致性检查：矛盾一律显式暴露，**不静默择一**。

## 超时的诚实说明

`concurrent.futures` 的线程**杀不掉**。批次超时后我们只是不再等，并把未完成的路
标成 `TIMEOUT`——那些线程会继续跑到自己的 HTTP 超时为止（有界，不是泄漏）。
"""
from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from typing import Any, Callable

from . import fanin

#: 并发上限：再多只会打爆对端，本地也拿不到收益
MAX_CONCURRENCY = 8
DEFAULT_CONCURRENCY = 4
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TARGETS = 16

#: 远端任务没走通时，这些错误码值得原样透出（其余统一成 INVOKE_FAILED）
_PASSTHROUGH_ERRORS = frozenset({
    "A2A_FAILED", "A2A_NO_INPUT", "A2A_NO_TARGET", "A2A_SKILL_NOT_DECLARED",
    "A2A_TASK_FAILED", "MCP_FAILED", "MCP_NO_TARGET", "MCP_TOOL_NOT_DECLARED",
    "HTTP_FAILED", "NO_TARGET", "RATE_LIMITED", "PLUGIN_DISABLED",
    "NOT_FOUND", "HITL_REQUIRED", "OUTBOUND_FORBIDDEN", "DOMAIN_NOT_ALLOWED",
})


class FanoutError(ValueError):
    """参数不合法（会翻成 400）。"""


@dataclass
class Target:
    plugin_id: str
    tool: str = "send"
    params: dict[str, Any] = field(default_factory=dict)
    label: str = ""

    def display_label(self) -> str:
        return self.label or f"{self.plugin_id}:{self.tool}"


def normalize_targets(raw: Any) -> list[Target]:
    """校验并归一化目标列表；错误信息要能直接给前端看。"""
    if not isinstance(raw, list) or not raw:
        raise FanoutError("targets 不能为空")
    if len(raw) > MAX_TARGETS:
        raise FanoutError(f"一次最多 {MAX_TARGETS} 路，当前 {len(raw)} 路")
    targets: list[Target] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise FanoutError(f"第 {i + 1} 路不是对象")
        plugin_id = str(item.get("plugin_id") or "").strip()
        if not plugin_id:
            raise FanoutError(f"第 {i + 1} 路缺少 plugin_id")
        params = item.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise FanoutError(f"第 {i + 1} 路的 params 必须是对象")
        targets.append(Target(
            plugin_id=plugin_id,
            tool=str(item.get("tool") or "send").strip() or "send",
            params=params,
            label=str(item.get("label") or "").strip(),
        ))
    labels = [t.display_label() for t in targets]
    duplicated = {x for x in labels if labels.count(x) > 1}
    if duplicated:
        raise FanoutError(f"路标重复：{'、'.join(sorted(duplicated))}；请给 label 或换 tool 区分")
    return targets


def _extract_text(out: dict) -> str:
    """从各种插件的返回形状里抠出可读文本（顺序即优先级）。"""
    if not isinstance(out, dict):
        return str(out)[:4000]
    for key in ("text", "raw"):
        value = out.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    data = out.get("data")
    if isinstance(data, (dict, list)):
        try:
            return json.dumps(data, ensure_ascii=False)[:4000]
        except Exception:
            pass
    return ""


def _one(runtime: Any, tenant_id: str, target: Target, actor: str) -> dict:
    """跑一路。所有异常都就地转成结构，绝不抛到线程外。"""
    started = time.perf_counter()
    try:
        out = runtime.invoke(tenant_id, target.plugin_id, target.tool,
                             target.params, actor=actor)
    except Exception as exc:                       # invoke 本身不该抛，兜底
        return _result(target, False, error="INVOKE_FAILED",
                       message=f"{type(exc).__name__}", elapsed_ms=_ms(started))
    elapsed = _ms(started)
    if not isinstance(out, dict):
        return _result(target, True, text=str(out)[:4000], elapsed_ms=elapsed)

    if out.get("degraded"):
        return _result(target, False, error="DEGRADED",
                       message=f"插件已熔断：{out.get('reason') or 'circuit_open'}",
                       elapsed_ms=elapsed)
    err = str(out.get("error") or "")
    if err:
        code = err if err in _PASSTHROUGH_ERRORS else "INVOKE_FAILED"
        return _result(target, False, error=code,
                       message=str(out.get("message") or err)[:300],
                       elapsed_ms=elapsed)

    text = _extract_text(out)
    # 有些插件会自带置信度；透出给 fan-in 的立场留痕，缺省时按 1.0 处理
    try:
        confidence = float(out["confidence"]) if out.get("confidence") is not None else None
    except (TypeError, ValueError):
        confidence = None
    # 远端任务失败时 handler 已经返回 ok=False（A2A_TASK_FAILED），到这里就是成功
    return _result(target, True, text=text,
                   state=str(out.get("state") or ""),
                   task_id=str(out.get("task_id") or ""),
                   elapsed_ms=elapsed, confidence=confidence)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _result(target: Target, ok: bool, *, text: str = "", error: str = "",
            message: str = "", state: str = "", task_id: str = "",
            elapsed_ms: int = 0, confidence: float | None = None) -> dict:
    out = {
        "label": target.display_label(),
        "plugin_id": target.plugin_id,
        "tool": target.tool,
        "ok": ok,
        "state": state,
        "elapsed_ms": elapsed_ms,
        "chars": len(text),
        "text": text,
    }
    if task_id:
        out["task_id"] = task_id
    if confidence is not None:
        out["confidence"] = confidence
    if not ok:
        out["error"] = error or "FAILED"
        out["message"] = message
    return out


def _emit(bus: Any, run_id: str, tenant_id: str, event_type: str, node: str,
          payload: dict, key: str = "") -> None:
    if bus is None or not run_id:
        return
    try:
        bus.append(run_id, event_type, node, payload, tenant_id=tenant_id,
                   event_key=key or None)
    except Exception:
        pass                                       # 事件发不出去不影响委派本身


def run_fanout(runtime: Any, tenant_id: str, raw_targets: Any, *,
               actor: str = "system", max_concurrency: int = DEFAULT_CONCURRENCY,
               timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
               bus: Any = None, run_id: str = "") -> dict:
    """并发跑 N 路，返回汇总结果（不抛异常，参数错才抛 ``FanoutError``）。"""
    targets = normalize_targets(raw_targets)
    try:
        workers = int(max_concurrency or DEFAULT_CONCURRENCY)
    except (TypeError, ValueError):
        workers = DEFAULT_CONCURRENCY
    workers = max(1, min(workers, MAX_CONCURRENCY, len(targets)))
    try:
        budget = float(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        budget = DEFAULT_TIMEOUT_SECONDS
    budget = max(1.0, min(budget, 3600.0))

    started = time.perf_counter()
    labels = [t.display_label() for t in targets]
    _emit(bus, run_id, tenant_id, "stage.changed", "a3.fanout", {
        "stage": "fanout", "status": "started", "targets": len(targets),
        "concurrency": workers, "labels": labels,
        "timeout_seconds": budget,
    }, key=f"fanout:{run_id}:started")
    for t in targets:
        _emit(bus, run_id, tenant_id, "tool.call", f"a3.fanout.{t.display_label()}", {
            "tool": f"{t.plugin_id}:{t.tool}", "plugin_id": t.plugin_id,
            "params_preview": json.dumps(t.params, ensure_ascii=False)[:200],
            "source": "fanout",
        })

    results: list[dict | None] = [None] * len(targets)
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fanout")
    try:
        futures = {
            executor.submit(_one, runtime, tenant_id, t, actor): i
            for i, t in enumerate(targets)
        }
        try:
            for fut in as_completed(futures, timeout=budget):
                idx = futures[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:           # 理论上 _one 不抛，双保险
                    results[idx] = _result(targets[idx], False,
                                           error="INVOKE_FAILED",
                                           message=type(exc).__name__)
        except FuturesTimeout:
            pass                                   # 剩余的在下面统一标超时
    finally:
        # 不等慢路：它们的 HTTP 超时自有上界
        executor.shutdown(wait=False, cancel_futures=True)

    for i, item in enumerate(results):
        if item is None:
            results[i] = _result(targets[i], False, error="TIMEOUT",
                                 message=f"超过 {int(budget)}s 未返回，已放弃等待",
                                 elapsed_ms=int(budget * 1000))

    for r in results:
        assert r is not None
        _emit(bus, run_id, tenant_id, "tool.result", f"a3.fanout.{r['label']}", {
            "tool": f"{r['plugin_id']}:{r['tool']}", "plugin_id": r["plugin_id"],
            "ok": r["ok"], "error": r.get("error", ""),
            "elapsed_ms": r["elapsed_ms"], "chars": r["chars"],
            "text_preview": r["text"][:200], "source": "fanout",
        })

    final: list[dict] = [r for r in results if r is not None]
    succeeded = sum(1 for r in final if r["ok"])
    failed = len(final) - succeeded
    elapsed_ms = _ms(started)

    # fan-in 一致性检查：多路结论矛盾要显式暴露，不能靠「拼在一起」蒙混过去。
    # 注意 ok 的语义保持不变——它只表示「各路调用是否都成功」，与结论是否一致无关。
    report = fanin.analyze(final)
    conflicts = report["conflicts"]
    consensus = report["consensus"]
    joined = fanin.build_joined_text(final, conflicts)
    summary = {
        "total": len(final), "succeeded": succeeded, "failed": failed,
        "concurrency": workers, "elapsed_ms": elapsed_ms,
        "serial_baseline_ms": sum(r["elapsed_ms"] for r in final),
        "conflict_count": len(conflicts),
        "consensus": consensus["status"],
    }
    _emit(bus, run_id, tenant_id, "stage.changed", "a3.fanout", {
        "stage": "fanout", "status": "joined", **summary,
        "failed_labels": [r["label"] for r in final if not r["ok"]],
        "conflicts": conflicts,
        "consensus_detail": consensus,
    }, key=f"fanout:{run_id}:joined")

    # 冲突留痕：落进可查询/可回放的事件流（v1.1 冻结类型 audit.recorded）。
    # 同一批冲突用内容派生 event_key，重复汇总不会重复留痕。
    if conflicts and bus is not None and run_id:
        digest = hashlib.sha256(
            "|".join(c["conflict_id"] for c in conflicts).encode("utf-8")
        ).hexdigest()[:12]
        _emit(bus, run_id, tenant_id, "audit.recorded", "a3.fanout.conflict", {
            "action": "fanout.conflict.detected", "source": "a3.fanin",
            "conflict_count": len(conflicts), "conflicts": conflicts,
            "resolution": "unresolved", "hint": fanin.UNRESOLVED_HINT,
        }, key=f"fanout:{run_id}:conflict:{digest}")

    return {"ok": failed == 0, "summary": summary, "results": final,
            "joined_text": joined, "conflicts": conflicts,
            "consensus": consensus}


__all__ = ["run_fanout", "normalize_targets", "Target", "FanoutError",
           "MAX_CONCURRENCY", "MAX_TARGETS", "DEFAULT_CONCURRENCY"]
