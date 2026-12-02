"""工具代理：让一次 run 在运行中真正调用已注册插件（含 MCP server 的工具）。

设计原则
--------
1. **先确定性、后模型决策**：
   - 目标里出现明确的本地文件路径 → 直接按路径读（不需要模型猜）；
   - 路径不明确时才让模型在工具清单里挑，且最多 2 轮，避免无限自我调用。
2. **失败不致命**：工具不可用 / 超时 / 报错，都记进 notes 并继续跑主流程，
   绝不因为一个 MCP server 挂了就让整次 run 失败。
3. **可观测**：每次调用发 `tool.call` / `tool.result`，带插件、工具、参数、耗时、结果摘要。
4. **不伪造**：读到什么就是什么，读不到就如实写「未读到」，不编造内容。
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# 单次注入生成提示词的资料上限（字符），防止把上下文撑爆
MATERIAL_LIMIT = 6000
# 模型自选工具的最大轮次
MAX_MODEL_ROUNDS = 2

_PATH_WIN = re.compile(r"\b([A-Za-z]:[\\/][^\s，。；;,、\"'）)】]+)")
_PATH_POSIX = re.compile(r"(?<![\w:])(/[^\s，。；;,、\"'）)】]+)")

# 读文件类工具名（不同 server 叫法不同）
_READ_TOOLS = ("read_text_file", "read_file", "read_multiple_files", "get_file_contents")
_LIST_TOOLS = ("list_directory", "directory_tree", "list_files")


@dataclass
class ToolSpec:
    plugin_id: str
    tool: str
    description: str = ""
    schema: dict = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"{self.plugin_id}:{self.tool}"

    def signature(self) -> str:
        """给模型看的紧凑签名：`read_text_file(path: string)`。"""
        props = ((self.schema or {}).get("properties") or {})
        if not props:
            return self.tool
        parts = []
        for name, spec in list(props.items())[:6]:
            typ = ""
            if isinstance(spec, dict):
                typ = str(spec.get("type") or "")
            parts.append(f"{name}: {typ}" if typ else name)
        return f"{self.tool}({', '.join(parts)})"


def split_targets(goal: str) -> tuple[list[str], list[str]]:
    """把目标里的路径分成「文件」和「目录」——目录要用 list 工具，不能当文件读。"""
    files: list[str] = []
    dirs: list[str] = []
    for p in extract_paths(goal):
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            dirs.append(p)
    return files, dirs


def extract_paths(goal: str) -> list[str]:
    """从目标里抠出显式路径（存在的才算，避免把版本号当路径）。"""
    text = goal or ""
    found: list[str] = []
    for m in _PATH_WIN.finditer(text):
        raw = m.group(1).replace("/", "\\")
        if os.path.exists(raw) and raw not in found:
            found.append(raw)
    if os.name != "nt":
        for m in _PATH_POSIX.finditer(text):
            raw = m.group(1)
            if os.path.exists(raw) and raw not in found:
                found.append(raw)
    return found


class ToolBroker:
    """对 PluginRuntime 的薄封装：只暴露「列工具」和「调用」两件事。"""

    def __init__(self, plugins: Any, tenant_id: str,
                 publish: Callable[[str, str, dict, str | None], None] | None = None,
                 run_id: str = "", workspace_root: str = "") -> None:
        self.plugins = plugins
        self.tenant_id = tenant_id
        self.publish = publish
        self.run_id = run_id
        #: 该 run 所属工作空间绑定的根目录；空串表示不限制（默认空间）
        self.workspace_root = workspace_root
        self.calls: list[dict[str, Any]] = []
        self.enabled = plugins is not None

    # ------------------------------------------------------------ 发现
    def specs(self) -> list[ToolSpec]:
        if not self.enabled:
            return []
        try:
            plugins = self.plugins.list_plugins(self.tenant_id) or []
        except Exception:
            return []
        out: list[ToolSpec] = []
        for p in plugins:
            if not isinstance(p, dict) or not p.get("enabled", True):
                continue
            pid = p.get("plugin_id") or p.get("id") or ""
            meta = p.get("tool_meta") or []
            names = p.get("tools") or []
            if isinstance(meta, list) and meta:
                for item in meta:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    out.append(ToolSpec(pid, str(item["name"]),
                                        str(item.get("description") or "")[:200],
                                        item.get("input_schema") or {}))
            else:
                for name in names if isinstance(names, list) else []:
                    out.append(ToolSpec(pid, str(name), "", {}))
        return out

    def find_read_tool(self, specs: list[ToolSpec] | None = None) -> ToolSpec | None:
        specs = specs if specs is not None else self.specs()
        for want in _READ_TOOLS:
            for s in specs:
                if s.tool == want:
                    return s
        return None

    def find_list_tool(self, specs: list[ToolSpec] | None = None) -> ToolSpec | None:
        specs = specs if specs is not None else self.specs()
        for want in _LIST_TOOLS:
            for s in specs:
                if s.tool == want:
                    return s
        return None

    # ------------------------------------------------------------ 调用
    def invoke(self, spec: ToolSpec, args: dict[str, Any],
               node: str = "a9.tool") -> dict[str, Any]:
        """调一次工具，并发布 tool.call / tool.result。返回结构化结果。"""
        started = time.time()
        self._emit("tool.call", node, {
            "tool": spec.tool, "plugin_id": spec.plugin_id,
            "args": {k: (str(v)[:200] if not isinstance(v, (int, float, bool)) else v)
                     for k, v in (args or {}).items()},
            "signature": spec.signature(),
        })
        ok, text, error = False, "", ""
        try:
            raw = self.plugins.invoke(self.tenant_id, spec.plugin_id, spec.tool,
                                      args or {},
                                      workspace_root=self.workspace_root)
            if isinstance(raw, dict) and raw.get("error"):
                error = str(raw.get("message") or raw.get("error"))[:300]
            else:
                text = _result_text(raw)
                ok = True
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]

        duration = int((time.time() - started) * 1000)
        self.calls.append({
            "tool": spec.tool, "plugin_id": spec.plugin_id, "args": args,
            "ok": ok, "chars": len(text), "error": error, "ms": duration,
        })
        self._emit("tool.result", node, {
            "tool": spec.tool, "plugin_id": spec.plugin_id,
            "ok": ok, "duration_ms": duration, "chars": len(text),
            "preview": text[:300], "error": error,
        })
        return {"ok": ok, "text": text, "error": error, "ms": duration}

    def _emit(self, etype: str, node: str, payload: dict) -> None:
        if self.publish is None:
            return
        try:
            self.publish(etype, node, payload, f"a9:{self.run_id}:{etype}:{len(self.calls)}")
        except Exception:
            pass


def _result_text(raw: Any) -> str:
    """把插件返回值压成纯文本：MCP handler 给 text，openapi 给 data。"""
    if not isinstance(raw, dict):
        return str(raw)[:MATERIAL_LIMIT]
    if isinstance(raw.get("text"), str) and raw["text"]:
        return raw["text"]
    data = raw.get("data")
    if isinstance(data, dict) and isinstance(data.get("raw"), str):
        return data["raw"]
    return json.dumps(raw, ensure_ascii=False)[:MATERIAL_LIMIT]


# ---------------------------------------------------------------- 资料组装


def read_local_file(broker: ToolBroker, path: str,
                    node: str = "a9.tool") -> tuple[str, str, str]:
    """经 MCP 读一个本地文件。返回 `(text, tool_ref, error)`。"""
    spec = broker.find_read_tool()
    if spec is None:
        return "", "", "没有可用的文件读取工具（未接入 filesystem MCP）"
    out = broker.invoke(spec, {"path": path}, node=node)
    if not out["ok"]:
        return "", spec.ref, out["error"]
    if out["text"].startswith("Error:"):
        # MCP filesystem 把业务错误也放在 content 里，需要按失败处理
        return "", spec.ref, out["text"][:200]
    return out["text"], spec.ref, ""


def list_directory(broker: ToolBroker, path: str,
                   node: str = "a9.tool") -> tuple[str, str, str]:
    """经 MCP 列目录。返回 `(text, tool_ref, error)`。"""
    spec = broker.find_list_tool()
    if spec is None:
        return "", "", "没有可用的目录列举工具"
    out = broker.invoke(spec, {"path": path}, node=node)
    if not out["ok"]:
        return "", spec.ref, out["error"]
    return out["text"], spec.ref, ""


def build_material(blocks: list[tuple[str, str]], limit: int = MATERIAL_LIMIT) -> str:
    """把若干段资料拼成注入提示词的材料块。"""
    chunks: list[str] = []
    used = 0
    for name, text in blocks:
        if not text:
            continue
        head = f"### 资料：{name}\n"
        body = text.strip()
        remain = limit - used
        if remain <= len(head):
            break
        body = body[:max(0, remain - len(head))]
        chunks.append(head + body)
        used += len(head) + len(body)
        if used >= limit:
            break
    return "\n\n".join(chunks)


# ---------------------------------------------------------------- 模型决策


_TOOL_DECIDE_PROMPT = (
    "你可以调用工具获取真实数据。只输出一个 JSON 对象，不要解释。\n"
    "需要调用时：{\"tool\": \"插件ID:工具名\", \"args\": {...}}\n"
    "信息已足够时：{\"done\": true}\n"
    "不要编造工具名；args 必须是对象。"
)


def decide_and_run(broker: ToolBroker, llm: Any, goal: str,
                   specs: list[ToolSpec] | None = None,
                   max_rounds: int = MAX_MODEL_ROUNDS) -> list[dict[str, Any]]:
    """让模型在工具清单里挑着调。返回执行记录（可能为空）。"""
    if llm is None or not getattr(llm, "available", False):
        return []
    specs = specs if specs is not None else broker.specs()
    if not specs:
        return []
    catalog = "\n".join(f"- {s.ref}  {s.signature()}  {s.description}" for s in specs[:20])
    history: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for _ in range(max_rounds):
        user = (f"任务：{goal}\n\n可用工具：\n{catalog}\n\n"
                f"已获得的结果：\n{json.dumps(history, ensure_ascii=False)[:3000] if history else '（暂无）'}")
        try:
            raw = llm.chat([{"role": "system", "content": _TOOL_DECIDE_PROMPT},
                            {"role": "user", "content": user}], max_tokens=300)
        except Exception:
            break
        decision = _parse_decision(raw)
        if not decision or decision.get("done"):
            break
        ref = str(decision.get("tool") or "")
        args = decision.get("args") if isinstance(decision.get("args"), dict) else {}
        spec = next((s for s in specs if s.ref == ref or s.tool == ref), None)
        if spec is None:
            history.append({"error": f"未知工具 {ref}"})
            continue
        out = broker.invoke(spec, args)
        results.append({**out, "tool": spec.tool, "plugin_id": spec.plugin_id})
        history.append({"tool": spec.ref, "ok": out["ok"],
                        "text": out["text"][:800] if out["ok"] else out["error"]})
    return results


def _parse_decision(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


__all__ = ["ToolSpec", "ToolBroker", "extract_paths", "split_targets",
           "read_local_file", "list_directory", "build_material",
           "decide_and_run", "MATERIAL_LIMIT"]
