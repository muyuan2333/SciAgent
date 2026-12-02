"""A9 Supervisor 的模型拆解适配（不改 vendor，只换底层客户端）。

背景
----
A9 `Supervisor._decompose_llm` 里写死了 `from intern_client import InternClient`（书生 SDK），
本仓库没装这个 SDK，所以之前只能走离线模板。但那段逻辑真正依赖的只是：
`client.chat(messages, model=..., max_tokens=..., temperature=...) -> resp.content`。
本模块用一个 shim 把仓库自己的 `LLMClient`（OpenAI 兼容）包成这个形状——
vendor 一行不改，模型拆解即可用。

失败即降级：模型没配 / 返回不是合法 JSON / kind 不在 A9 枚举里 / 任务数不合理，
统统回落到 A9 的离线模板，并把实际使用的模式记在 `last_mode` 上（事件里会如实展示）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from .vendor import DecompositionHint, Supervisor, Task

MAX_TASKS = 12          # A9 拆解粒度公式：total_tasks > 20 属于拆太细，这里再收紧一档
MIN_TASKS = 2           # 少于 2 个任务说明拆解没意义，用离线模板更稳

# vendor 的 TaskKind 枚举（与 vendor/state.py 保持一致），用于把模型自定义 kind 归一化。
_ALLOWED_KINDS = ("plan", "search", "read", "verify", "compute", "write",
                  "cite", "memory", "extend", "review")
# 常见别名 → 合法 kind；模型经常用 literature_search / define_scope 之类自定义值。
_KIND_ALIASES = {
    # 规划 / 界定范围
    "define_scope": "plan", "scope": "plan", "planning": "plan",
    "scope_definition": "plan", "define": "plan", "framework": "plan",
    "rq_mapping": "plan", "decomposition": "plan",
    # 检索
    "literature_search": "search", "literature_review": "search",
    "search_literature": "search", "retrieval": "search", "retrieve": "search",
    "systematic_search": "search", "screening": "search", "collect": "search",
    # 阅读 / 抽取
    "ingest": "read", "parse": "read", "extract": "read",
    "evidence_extraction": "read", "extraction": "read", "structure": "read",
    "data_extraction": "read", "data_collection": "read", "reading": "read",
    "full_text": "read", "annotation": "read",
    # 验证 / 评级
    "quality_assessment": "verify", "validation": "verify", "check": "verify",
    "evidence_grading": "verify", "grading": "verify", "bias_assessment": "verify",
    "evidence_check": "verify", "fact_check": "verify", "audit": "verify",
    # 计算 / 综合
    "evidence_synthesis": "compute", "synthesis": "compute", "analysis": "compute",
    "analyze": "compute", "statistics": "compute", "statistical_analysis": "compute",
    "data_analysis": "compute", "modeling": "compute", "classification": "compute",
    # 写作
    "writing": "write", "draft": "write", "report": "write", "reporting": "write",
    "summarize": "write", "summary": "write", "conclusion": "write",
    "drafting": "write", "composition": "write",
    # 引用
    "citation": "cite", "references": "cite", "bibliography": "cite",
    "citation_management": "cite", "reference_check": "cite",
    # 记忆 / 复查
    "knowledge_base": "memory", "normalize": "memory",
    "full_review": "review", "self_correction": "review", "proofread": "review",
}


def _norm_kind(raw: Any) -> str:
    """把常见别名映射成合法 kind；**无法识别的原样返回**。

    故意不兜底成某个合法值：vendor 的 `TaskKind(...)` 会对未知值抛错并
    让 decompose 如实回落离线模板（契约 test_unknown_kind_falls_back）。
    静默把 "teleport" 改成 "write" 会把模型幻觉伪装成正常任务。
    """
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in _ALLOWED_KINDS:
        return key
    if key in _KIND_ALIASES:
        return _KIND_ALIASES[key]
    for allowed in _ALLOWED_KINDS:
        if allowed in key:
            return allowed
    return key or "write"


def _norm_deps(raw: Any, count: int) -> list[int]:
    """把 depends_on 归一成 0 基整数索引（模型常写 "1"/"2" 或标题字符串）。"""
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for d in raw:
        if isinstance(d, bool):
            continue
        if isinstance(d, int) and 0 <= d < count:
            out.append(d)
        elif isinstance(d, str) and d.strip().isdigit():
            n = int(d.strip())
            # 模型有时用 1 基编号；越界时尝试减 1
            if 0 <= n < count:
                out.append(n)
            elif 1 <= n <= count:
                out.append(n - 1)
    return out


def _normalize_decomposition(text: str) -> str:
    """把模型输出规范化成 vendor 期望的 `{"tasks":[...]}` 对象。

    vendor._extract_json 用 `\\{.*\\}` 抓对象、_tasks_from_json 只认 data["tasks"]，
    且 TaskKind(...) 遇到自定义 kind 会抛 ValueError → vendor 静默回落离线模板。
    实测 OpenAI 兼容模型经常输出「顶层数组 + 自定义 kind」，导致「模型明明配了却
    一直在跑离线模板、也不发 llm.delta」。这里在适配层做归一化，vendor 保持逐字副本。
    """
    raw = (text or "").strip()
    if not raw:
        return raw
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
    data: Any = None
    wrapper: dict[str, Any] = {}
    specs: list[Any] = []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        data = None

    if isinstance(data, list):
        specs = data
    elif isinstance(data, dict) and isinstance(data.get("tasks"), list):
        specs = data["tasks"]
        wrapper = dict(data)
    else:
        # JSON 被 max_tokens 截断 / 模型输出半截：逐个抠出完整的 task 对象，
        # 丢弃最后那个残缺的。这样即使只写出前 2~3 个任务也能走真实 LLM 拆解。
        salvaged: list[dict[str, Any]] = []
        decoder = json.JSONDecoder()
        for m in re.finditer(r"\{", raw):
            try:
                obj, _ = decoder.raw_decode(raw[m.start():])
            except (ValueError, TypeError):
                continue
            if isinstance(obj, dict) and ("kind" in obj or "title" in obj):
                salvaged.append(obj)
        if salvaged:
            specs = salvaged
        else:
            return text

    norm: list[dict[str, Any]] = []
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict):
            continue
        item = dict(spec)
        item["kind"] = _norm_kind(item.get("kind"))
        item.setdefault("index", i)
        item.setdefault("title", f"任务 {i + 1}")
        item.setdefault("description", "")
        item["index"] = i
        norm.append(item)
    if not norm:
        return text
    count = len(norm)
    for item in norm:
        item["depends_on"] = _norm_deps(item.get("depends_on"), count)
    wrapper["tasks"] = norm
    wrapper.setdefault("estimated_total_tokens", count * 2000)
    return json.dumps(wrapper, ensure_ascii=False)


class _ChatResponse:
    """A9 期望的返回形状：只要 `.content`。"""

    __slots__ = ("content",)

    def __init__(self, content: str) -> None:
        self.content = content


class _LLMShim:
    """把 `LLMClient.chat(messages, max_tokens) -> str` 包成 A9 期望的签名。"""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.last_error = ""

    def chat(self, messages: list[dict[str, str]], model: str | None = None,
             max_tokens: int = 2048, temperature: float | None = None) -> _ChatResponse:
        # 目标模型的 temperature 由 LLMClient 自身配置决定，这里只传 token 上限
        try:
            raw = self._client.chat(messages, max_tokens=max_tokens) or ""
            # 归一化输出形状：vendor 只认 {"tasks":[...]} + 固定 TaskKind，
            # 而 OpenAI 兼容模型常给「顶层数组 + 自定义 kind」。不归一化会静默回落离线模板。
            return _ChatResponse(_normalize_decomposition(raw))
        except Exception as exc:
            # vendor 会把异常吞掉并回落离线模板，真原因必须记在这里才能上报
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            raise


class LLMSupervisor(Supervisor):
    """用配置好的模型做 DAG 拆解；任何异常回落到离线模板。"""

    def __init__(self, llm_client: Any, template: str = "default",
                 on_fallback: Callable[[str], None] | None = None) -> None:
        super().__init__(api_key="", model=getattr(llm_client, "model", "") or "llm",
                         use_mock=False)
        # ★ vendor: `self.use_mock = use_mock or not api_key`，空 key 会被强制成 mock，
        #   这里显式改回来，否则永远走离线模板、模型拆解形同不存在。
        self.use_mock = False
        self._shim = _LLMShim(llm_client)
        self.template = template
        self.on_fallback = on_fallback
        self.last_mode = "offline"
        self.last_error = ""
        self._used_offline = False

    def _get_client(self):                      # 绕过 intern_client
        return self._shim

    def _decompose_offline(self, brief: dict[str, Any], template: str = "default"
                           ) -> tuple[list[Task], DecompositionHint]:
        """★ 覆写只为留痕：A9 的 `_decompose_llm` 在异常时**自己**回落到离线模板，
        外层看不到任何异常。不标记的话会把「回落结果」误报成「模型拆解成功」。"""
        self._used_offline = True
        return super()._decompose_offline(brief, template)

    def decompose(self, brief: dict[str, Any],
                  template: str = "") -> tuple[list[Task], DecompositionHint]:
        tpl = template or self.template
        self._used_offline = False
        self.last_error = ""
        try:
            tasks, hint = super().decompose(brief)
        except Exception as exc:                # 模型/解析异常
            return self._fallback(brief, tpl, f"{type(exc).__name__}: {exc}")

        if self._used_offline:                  # vendor 内部已静默回落
            return self._fallback(
                brief, tpl,
                self._shim.last_error or self.last_error
                or "模型输出无法解析为合法任务 JSON")

        if len(tasks) < MIN_TASKS:
            return self._fallback(brief, tpl, f"模型只拆出 {len(tasks)} 个任务")
        if len(tasks) > MAX_TASKS:
            return self._fallback(brief, tpl, f"模型拆出 {len(tasks)} 个任务，超过 {MAX_TASKS} 上限")

        self.last_mode = "llm"
        self.last_error = ""
        return tasks, hint

    def _fallback(self, brief: dict[str, Any], template: str,
                  reason: str) -> tuple[list[Task], DecompositionHint]:
        self.last_mode = "offline"
        self.last_error = reason[:200]
        if self.on_fallback is not None:
            try:
                self.on_fallback(reason[:200])
            except Exception:
                pass
        return self._decompose_offline(brief, template)
