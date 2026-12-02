"""各 TaskKind 的真实节点实现。

诚实性原则（本文件的硬约束）：
- 有真实数据就基于真实数据算，算不出来就如实报「没有」；
- 没有实现的 TaskKind（memory / extend / arbitrate）返回 `skipped=True`，
  **绝不编造内容**冒充产出；
- 没有配置模型时，`read` / `verify` 降级为「元数据可核性」判断，并在产出里标注依据，
  不假装做了语义蕴含校验。
"""
from __future__ import annotations

import json
import re
import statistics
from typing import Any, Callable

from .context import NodeResult, RunContext
from .mailbox import AgentMailbox
from ..services.workspaces import workspace_ns_id

# 本仓库已实现全部 11 种 TaskKind；未知 kind 由 graph 明确判失败（不静默跳过）
IMPLEMENTED = ("plan", "search", "read", "verify", "compute", "write", "review", "cite",
               "memory", "extend", "arbitrate")

_PLAN_SYSTEM = (
    "你是科研任务规划器。只输出可执行的检索式与子问题，不要寒暄、不要解释过程。"
)
_READ_SYSTEM = (
    "你是文献精读助手。只依据给定的标题与摘要提取论断，"
    "禁止引入摘要之外的任何事实。无法判断时输出空列表。"
)
_VERIFY_SYSTEM = (
    "你是证据校验器。判断每条论断能否由【给定的原文片段】推出。"
    "硬约束：只能依据片段内容，禁止使用背景知识；不要因为论断听起来合理就判通过。"
    "四分类：supported（片段明确支持）/ partial（片段部分支持，或缺少关键限定、"
    "样本量、实验条件）/ unsupported（片段未提及或不支持）/ contradicted（片段与论断矛盾）。"
    "supported 必须给出 quote：从片段中原样复制支撑判断的那句话，不得改写、不得拼接；"
    "判 unsupported 或片段未提及时 quote 留空。只输出 JSON 数组。"
)
_WRITE_SYSTEM = (
    "你是科研综述撰写助手。只能使用给定证据，禁止虚构文献、数字或结论；"
    "证据不足时必须显式写出「证据不足」。"
)


# ---------------------------------------------------------------- 工具

def _client(ctx: RunContext):
    client = ctx.llm
    if client is None or not getattr(client, "available", False):
        return None
    return client


def _ask(ctx: RunContext, system: str, user: str, max_tokens: int = 700) -> str | None:
    client = _client(ctx)
    if client is None:
        return None
    try:
        text = client.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], max_tokens=max_tokens)
    except Exception as exc:                       # 模型故障降级，不阻断 DAG
        ctx.note(f"[llm] 调用失败：{type(exc).__name__}: {exc}"[:200])
        return None
    text = (text or "").strip()
    if not text:
        return None
    ctx.llm_used = True
    return text


def _chunks(text: str, size: int = 120) -> list[str]:
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    return [text[i:i + size] for i in range(0, len(text), size)]


_PURE_JSON = re.compile(r"^\s*[\[\{].*[\]\}]\s*$", re.S)


def _is_machine_json(text: str) -> bool:
    """整段是不是一个 JSON 容器（数组/对象）。

    这类输出是**中间产物**（论断列表、校验结论），不是给人读的正文。
    以前直接推给前端，用户会在气泡里看到裸的 `[]`——模型一条论断都没抽到时
    尤其显眼，看起来像程序出错，其实是「没抽到」。
    """
    body = (text or "").strip()
    if not body or len(body) > 20000:
        return False
    return bool(_PURE_JSON.match(body))


def _stream(ctx: RunContext, stage: str, text: str) -> None:
    """把模型输出流给前端；机器 JSON 不推。

    跳过时留一条 note，排查时仍能看到原始输出（只是不冒充对话正文）。
    """
    if _is_machine_json(text):
        ctx.note(f"[{stage}] 模型返回结构化结果（{text.strip()[:60]}），已按中间产物处理")
        return
    for i, chunk in enumerate(_chunks(text)):
        ctx.publish("llm.delta", f"a9.{stage}", {"text": chunk, "seq": i, "stage": stage},
                    event_key=f"a9:{ctx.run_id}:{stage}:delta:{i}")


def _json_list(text: str) -> list[dict[str, Any]]:
    """从模型输出里稳健提取 JSON 数组（容忍 ```json 包裹与前后废话）。"""
    if not text:
        return []
    raw = text.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
    for candidate in (raw, raw[raw.find("["):raw.rfind("]") + 1] if "[" in raw else "",
                      raw[raw.find("{"):raw.rfind("}") + 1] if "{" in raw else ""):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            for key in ("claims", "items", "results", "data", "verdicts"):
                if isinstance(data.get(key), list):
                    return [x for x in data[key] if isinstance(x, dict)]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    return []


def _artifact_path(ctx: RunContext, name: str):
    from ..services.llm import artifacts_dir
    target = artifacts_dir() / ctx.run_id
    target.mkdir(parents=True, exist_ok=True)
    return target / name


def _save_artifact(ctx: RunContext, name: str, content: str,
                   media_type: str = "text/plain") -> str | None:
    """写产物文件 + 登记到 artifacts 表；失败只记录不抛，避免拖垮整条 DAG。"""
    try:
        path = _artifact_path(ctx, name)
        path.write_text(content, encoding="utf-8")
        size = path.stat().st_size
        if ctx.runs is not None:
            ctx.runs.register_artifact(ctx.tenant_id, ctx.run_id, name, str(path), size)
        ctx.artifacts[name] = {"name": name, "size_bytes": size, "media_type": media_type}
        return name
    except Exception as exc:
        ctx.note(f"[artifact] {name} 写入失败：{type(exc).__name__}: {exc}"[:200])
        return None


def _traceable(item: dict[str, Any]) -> bool:
    return bool(item.get("doi") or item.get("url"))


def _key(item: dict[str, Any]) -> str:
    return (item.get("doi") or item.get("url")
            or f"{item.get('source')}:{item.get('id')}").lower()


def _canon(item: dict[str, Any]) -> str:
    """同一文献的可比口径：标题 + 年份 + 期刊（用于判定多源元数据是否打架）。"""
    return "|".join([
        str(item.get("title") or "").strip().lower(),
        str(item.get("year") or ""),
        str(item.get("venue") or "").strip().lower(),
    ])


def _arbiter_env(ctx: RunContext):
    """懒建 A9 的 Blackboard / Arbiter（每个 run 一套，不跨 run 污染）。"""
    if ctx.blackboard is None:
        from .vendor import Blackboard
        ctx.blackboard = Blackboard()
    if ctx.arbiter is None:
        from .vendor import Arbiter
        ctx.arbiter = Arbiter(ctx.blackboard)
    return ctx.blackboard, ctx.arbiter


def _record_position(ctx: RunContext, item: dict[str, Any]) -> None:
    try:
        blackboard, _ = _arbiter_env(ctx)
        blackboard.put_position(
            object_id=_key(item),
            worker_id=str(item.get("source") or "unknown"),
            artifact_hash=str(item.get("id") or ""),
            conclusion=_canon(item),
            confidence=float(item.get("confidence") or 0.0),
        )
    except Exception:                      # 仲裁设施故障不能阻断检索
        pass


def _merge_ctx(ctx: RunContext, incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并去重 + 冲突留痕：同一 DOI 的多源记录若元数据打架，登记到 Blackboard。"""
    index = {_key(i): i for i in ctx.evidence}
    for item in incoming:
        key = _key(item)
        seen = index.get(key)
        if seen is not None and _canon(seen) != _canon(item):
            _record_position(ctx, seen)
            _record_position(ctx, item)
        elif seen is None:
            index[key] = item        # 让同一批里后续同 DOI 的记录也能互相比较
    ctx.evidence = _merge(ctx.evidence, incoming)
    ctx.citations = ctx.evidence
    return ctx.evidence


def _merge(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 DOI/URL 去重合并，保留置信度更高的那条（同一文献多源命中时不重复计入）。"""
    merged: dict[str, dict[str, Any]] = {}
    for item in list(existing) + list(incoming):
        key = (item.get("doi") or item.get("url")
               or f"{item.get('source')}:{item.get('id')}").lower()
        current = merged.get(key)
        if current is None or float(item.get("confidence") or 0) > float(current.get("confidence") or 0):
            merged[key] = item
    # 阅读进度和论断引用使用证据列表位置，后续检索不能重排已入池的文献。
    return list(merged.values())


# ---------------------------------------------------------------- 记忆

def _tokens(text: str) -> set[str]:
    """粗粒度词集：英文按词、中文按 bigram。只为判相关性，不追求分词质量。"""
    low = str(text or "").lower()
    en = set(re.findall(r"[a-z0-9]{2,}", low))
    zh = re.sub(r"[^\u4e00-\u9fff]", " ", low)
    grams: set[str] = set()
    for seg in zh.split():
        grams.update(seg[i:i + 2] for i in range(max(0, len(seg) - 1)))
    return en | grams


# ---------------------------------------------------------------- 原文依据定位
#: read 阶段保留的正文上限。太短会切掉后文的依据，太长会撑爆上下文与 checkpoint。
FULLTEXT_KEEP_CHARS = 18_000
#: 单条论断送给校验器的原文预算（按论断定位后的一段，不是整篇）
EXCERPT_CHARS = 1_400

_QUOTE_STRIP = re.compile(r"[\s，。；：、,.!?;:'\"“”‘’（）()\[\]【】<>《》—–\-]+")


def _norm_quote(text: str) -> str:
    """引文比对前归一：去掉空白与标点，避免模型改标点就判成「编造」。"""
    return _QUOTE_STRIP.sub("", str(text or "")).lower()


def _split_blocks(text: str, target: int = 420) -> list[str]:
    """按句子边界切块并合并到约 target 字，用于「定位最相关的原文段落」。"""
    body = " ".join(str(text or "").split())
    if not body:
        return []
    parts = re.split(r"(?<=[。！？!?；;])\s*|(?<=\.)\s+", body)
    blocks: list[str] = []
    buf = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        buf = f"{buf} {part}".strip() if buf else part
        if len(buf) >= target:
            blocks.append(buf)
            buf = ""
    if buf:
        blocks.append(buf)
    return blocks


def _best_excerpt(text: str, claim: str, window: int = EXCERPT_CHARS) -> str:
    """从原文里挑出与论断词面最相关的一段（含前后文）。

    不用整篇做蕴含校验：一是 token 撑不住，二是整篇越长模型越容易顺着结论编依据。
    命中的块取前后各一块，保留上下文，避免把限定条件（样本量、条件、局限）切掉。
    """
    body = " ".join(str(text or "").split())
    if not body:
        return ""
    if len(body) <= window:
        return body
    blocks = _split_blocks(body)
    if not blocks:
        return body[:window]
    toks = _tokens(claim)
    best_i, best_score = 0, -1
    for i, block in enumerate(blocks):
        score = len(toks & _tokens(block))
        if score > best_score:
            best_i, best_score = i, score
    lo, hi = max(0, best_i - 1), min(len(blocks), best_i + 2)
    out = ""
    for block in blocks[lo:hi]:
        if out and len(out) + len(block) > window:
            break
        out = f"{out}\n{block}".strip() if out else block
    return (out or body[:window])[:window]


def _quote_in_source(quote: str, source: str) -> bool:
    """引文是否真的出自原文。

    这是「不编造」的最后一道闸：模型可以编一句听起来像论文的话，
    但它编的话不会出现在我们抓到的正文里。太短的引文（<8 字）不予认定，
    因为「结果表明」这种碎片随处可命中，等于没核验。
    """
    q = _norm_quote(quote)
    if len(q) < 8:
        return False
    return q in _norm_quote(source)


def _claim_evidence(ctx: RunContext, claim: dict[str, Any]
                    ) -> tuple[str, str, str, list[list[int]]]:
    """取论断对应的依据：返回 (送给模型的相关段落, 核验引文用的依据全文, 级别, 页码范围)。

    级别是**诚实性字段**，决定 write 敢不敢把结论写成确定语气：

    - `fulltext`：我们独立抓到的正文（最强）；
    - `abstract`：只有摘要；
    - `none`：什么都没有，判 unverified。

    页码范围只在 `fulltext` 下有意义（摘要没有页的概念），其余一律返回空列表。
    """
    idx = claim.get("evidence_index")
    item: dict[str, Any] | None = None
    if isinstance(idx, int) and 0 <= idx < len(ctx.evidence):
        item = ctx.evidence[idx] or None
    if item is None and ctx.evidence:
        # 老 claim / 非 read 产出的 claim：按 DOI 或标题在证据池里认领同一篇文献
        doi = str(claim.get("ref_doi") or "").strip().lower()
        title = str(claim.get("ref_title") or "").strip()
        for ev in ctx.evidence:
            if not isinstance(ev, dict):
                continue
            ev_doi = str(ev.get("doi") or "").strip().lower()
            ev_title = str(ev.get("title") or "").strip()
            if (doi and ev_doi and doi == ev_doi) or (title and ev_title and title == ev_title):
                item = ev
                break

    if item is not None:
        body = str(item.get("fulltext") or "").strip()
        if body:
            spans = item.get("fulltext_pages")
            return (_best_excerpt(body, claim.get("claim", "")), body, "fulltext",
                    spans if isinstance(spans, list) else [])
        abstract = str(item.get("abstract") or "").strip()
        if abstract:
            return (_best_excerpt(abstract, claim.get("claim", ""), window=900),
                    abstract, "abstract", [])

    # support 是模型在上一节点的自述，不能作为独立原文再次校验。
    return "", "", "none", []


def _page_of_quote(source: str, pages: list[Any], quote: str) -> int | None:
    """引文落在第几页；找不到就返回 None——不猜页码。

    做法是按页切片后复用引文核验的比较口径（去空白 + 小写），而不是算字符偏移：
    偏移在正文被截断、换行被压平时会错位，切片比较错不了，只是跨页引文会返回 None，
    这比标一个错的页码好。
    """
    if not pages or not source or not quote:
        return None
    for span in pages:
        if not isinstance(span, (list, tuple)) or len(span) < 3:
            continue
        try:
            page_no, start, end = int(span[0]), int(span[1]), int(span[2])
        except (TypeError, ValueError):
            continue
        if start < 0 or end <= start:
            continue
        if _quote_in_source(quote, source[start:end]):
            return page_no
    return None


def _memory_text(item: dict[str, Any]) -> str:
    value = item.get("value")
    if isinstance(value, dict):
        for key in ("text", "content", "note", "value", "summary"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()[:300]
        return json.dumps(value, ensure_ascii=False)[:300]
    return str(value or "")[:300]


def _load_memories(ctx: RunContext, limit: int = 8) -> list[dict[str, Any]]:
    """取出与该目标相关的长期记忆。

    只走 ``iter_for_context``——它已经过滤了 restricted / 过期 / superseded，
    并在 sensitive 上做脱敏。绕过它自己查表等于把隐私约束丢掉。
    """
    if ctx.memory is None or ctx.db is None:
        return []
    want_ns = workspace_ns_id(ctx.tenant_id, getattr(ctx, "workspace_id", ""))
    try:
        items = ctx.memory.iter_for_context(
            ctx.db, ctx.tenant_id, limit=200, project_ns_id=want_ns)
    except Exception as exc:
        ctx.note(f"[plan] 长期记忆读取失败：{type(exc).__name__}")
        return []

    goal_tokens = _tokens(ctx.goal)
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        # project 空间的记忆按工作空间隔离：别的课题的结论不能拿来当本课题的前提。
        # user/thread 空间保持跨课题（用户偏好、单次会话上下文本来就该通用）。
        if (str(item.get("namespace") or "") == "project"
                and str(item.get("ns_id") or "") != want_ns):
            continue
        text = _memory_text(item)
        if not text:
            continue
        overlap = len(goal_tokens & _tokens(text))
        # 偏好与约束天然适用于所有 run；其余类型要有词面相关性才注入
        if overlap or str(item.get("memory_type") or "") in ("preference", "constraint"):
            scored.append((overlap, item))
    scored.sort(key=lambda pair: -pair[0])
    picked: list[dict[str, Any]] = []
    for overlap, item in scored[:limit]:
        picked.append({
            "memory_type": item.get("memory_type"),
            "text": _memory_text(item),
            "namespace": item.get("namespace"),
            "relevance": overlap,
            "source_run_id": item.get("source_run_id"),
        })
    return picked


# ---------------------------------------------------------------- plan

def plan(task: Any, ctx: RunContext) -> NodeResult:
    """生成检索式与子问题。中文目标先转英文检索式（显著提升三源命中率）。"""
    goal = ctx.goal
    # 先复用长期记忆：偏好/约束会改变检索与写作的口径，不能等写完才想起来
    ctx.memories = _load_memories(ctx)
    if ctx.memories:
        ctx.publish("stage.changed", "a9.plan", {
            "stage": "plan", "status": "memory_loaded",
            "count": len(ctx.memories),
            "types": sorted({str(m.get("memory_type")) for m in ctx.memories}),
            "description": f"复用 {len(ctx.memories)} 条长期记忆",
        }, event_key=f"a9:{ctx.run_id}:memory")
        ctx.note(f"[plan] 复用 {len(ctx.memories)} 条长期记忆")
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", goal))

    query = ""
    text = _ask(ctx, _PLAN_SYSTEM,
                f"研究目标：{goal}\n\n"
                "请输出两行：\n"
                "第一行 `QUERY:` 后接一条英文文献检索式（关键词，空格分隔，不要布尔运算符）；\n"
                "第二行起每行一个子问题（2-4 个），以 `Q:` 开头。", max_tokens=300)
    sub_questions: list[str] = []
    if text:
        for line in text.splitlines():
            line = line.strip()
            if line.upper().startswith("QUERY:"):
                query = line.split(":", 1)[1].strip().strip('"').strip("'")
            elif line.upper().startswith("Q:"):
                q = line.split(":", 1)[1].strip()
                if q:
                    sub_questions.append(q)
        _stream(ctx, "plan", text)

    if not query:
        query = goal if not has_cjk else goal     # 无模型时如实退回原目标
        ctx.note("[plan] 未配置模型，检索式直接采用研究目标原文"
                 + ("（中文目标命中率可能偏低）" if has_cjk else ""))
    if not sub_questions:
        sub_questions = [goal]

    ctx.query = query
    ctx.sub_questions = sub_questions[:5]
    return NodeResult(summary=f"检索式：{query}；子问题 {len(ctx.sub_questions)} 个",
                      data={"query": query, "sub_questions": ctx.sub_questions,
                            "query_derived_by_llm": bool(text and ctx.llm_used)})


# ---------------------------------------------------------------- search

def search(task: Any, ctx: RunContext) -> NodeResult:
    """真打外部学术源；单源失败如实上报，不补假命中。"""
    query = ctx.query or ctx.goal
    ctx.query = query
    node = "a9.search"
    ctx.publish("tool.call", node, {
        "tool": "academic_search", "stage": "search",
        "args": {"query": query, "sources": ["pubmed", "arxiv", "crossref"], "limit": 5},
    }, event_key=f"a9:{ctx.run_id}:search:call")

    data: dict[str, Any] = {}
    error = ""
    if ctx.search_fn is None:
        error = "检索服务未注入"
    else:
        try:
            data = ctx.search_fn(query, 5) or {}
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:200]

    results = data.get("results") or []
    per_source = data.get("per_source") or {}
    errors = data.get("errors") or {}
    if error:
        errors = {**errors, "_all": error}

    ctx.publish("tool.result", node, {
        "tool": "academic_search", "stage": "search",
        "count": len(results), "per_source": per_source,
        "errors": errors,
    }, event_key=f"a9:{ctx.run_id}:search:result")

    if not results:
        reason = error or "；".join(f"{k}: {v}" for k, v in errors.items()) or "未命中"
        ctx.publish("citation.resolved", node, {
            "source": "—", "hits": 0, "confidence": 0.0, "traceable": False,
            "note": f"检索未返回可用结果：{reason}", "stage": "search",
        }, event_key=f"a9:{ctx.run_id}:citation:none")
        ctx.search_errors = errors or {"_all": reason}
        ctx.note(f"[search] 未命中：{reason}")
        return NodeResult(ok=True, summary=f"未命中（{reason[:60]}）",
                          data={"hits": 0, "per_source": per_source, "errors": errors})

    grouped: dict[str, list[dict]] = {}
    for item in results:
        grouped.setdefault(item.get("source", "unknown"), []).append(item)

    # 逐源发事件：0 命中也如实显示（否则用户会以为只搜了一个源）
    for source in per_source:
        items = grouped.get(source, [])
        if not items:
            ctx.publish("citation.resolved", node, {
                "source": source, "hits": 0, "confidence": 0.0, "traceable": False,
                "note": "该源未命中", "stage": "search",
            }, event_key=f"a9:{ctx.run_id}:citation:{source}")
            continue
        ctx.publish("citation.resolved", node, {
            "source": source,
            "hits": len(items),
            "confidence": round(max(float(i.get("confidence") or 0) for i in items), 2),
            "traceable": any(_traceable(i) for i in items),
            "top": [{"title": (i.get("title") or "")[:120], "year": i.get("year", ""),
                     "doi": i.get("doi", ""), "url": i.get("url", "")}
                    for i in items[:3]],
            "stage": "search",
        }, event_key=f"a9:{ctx.run_id}:citation:{source}")

    for source, message in errors.items():
        ctx.publish("format.issue", node, {
            "source": source, "message": str(message)[:200], "stage": "search",
        }, event_key=f"a9:{ctx.run_id}:search-error:{source}")

    _merge_ctx(ctx, results)
    ctx.search_errors = errors
    ctx.note(f"[search] 命中 {len(results)} 条，来源 {', '.join(grouped)}；累计 {len(ctx.evidence)} 条")
    return NodeResult(summary=f"命中 {len(results)} 条（{', '.join(f'{k}:{v}' for k, v in per_source.items())}）",
                      data={"hits": len(results), "per_source": per_source,
                            "errors": errors, "cumulative": len(ctx.evidence)})


# ---------------------------------------------------------------- 全文

def _attach_fulltext(ctx: RunContext, items: list[dict[str, Any]]
                     ) -> tuple[dict[int, str], dict[int, list[Any]], dict[str, Any]]:
    """尽力给这几篇抓正文。返回 (序号→正文, 序号→页码范围, 统计)。

    严格受配额约束：一篇都不多抓。抓不到就退回摘要，原因记在 stats 里，
    由 read 的 NodeResult 带出去——**不静默**。
    """
    import os

    if (os.getenv("SCILOOP_PDF_FULLTEXT", "1") or "").strip().lower() in ("0", "false", "off"):
        return {}, {}, {"enabled": False}
    try:
        per_run = max(0, int(os.getenv("SCILOOP_PDF_MAX_PER_RUN", "3")))
    except (TypeError, ValueError):
        per_run = 3
    if per_run == 0:
        return {}, {}, {"enabled": False}
    import time as _time
    try:
        budget = max(1.0, float(os.getenv("SCILOOP_PDF_BUDGET_SECONDS", "45")))
    except (TypeError, ValueError):
        budget = 45.0
    deadline = _time.monotonic() + budget

    try:
        from ..services.llm import artifacts_dir
        cache_dir = artifacts_dir() / "_fulltext_cache"
    except Exception as exc:
        return {}, {}, {"enabled": True, "error": f"缓存目录不可用：{type(exc).__name__}"}

    from .fulltext import candidate_pdf_urls, fetch_fulltext

    # 仅测试环境会开：线上抓内网地址等于给自己装了个内网探测器
    allow_loopback = (os.getenv("SCILOOP_PDF_ALLOW_LOOPBACK", "0") or "").strip().lower() \
        in ("1", "true", "yes", "on")

    texts: dict[int, str] = {}
    pages_map: dict[int, list[Any]] = {}
    stats: dict[str, Any] = {"enabled": True, "attempted": 0, "fetched": 0, "failures": []}
    for index, item in enumerate(items):
        if len(texts) >= per_run:
            break
        if _time.monotonic() > deadline:
            stats["budget_exceeded"] = True
            break
        urls = candidate_pdf_urls(item)
        if not urls:
            continue
        for url in urls[:2]:                 # 每篇最多试两个地址，别在死链上耗
            stats["attempted"] += 1
            res = fetch_fulltext(url, cache_dir, allow_loopback=allow_loopback)
            if res.get("ok"):
                texts[index] = str(res.get("text") or "")
                spans = res.get("pages")
                if isinstance(spans, list) and spans:
                    pages_map[index] = spans
                stats["fetched"] += 1
                ctx.publish("tool.result", "a9.read", {
                    "tool": "pdf.extract", "stage": "read",
                    "ok": True, "chars": res.get("chars"), "cached": res.get("cached"),
                    "url": str(url)[:160],
                }, event_key=f"a9:{ctx.run_id}:pdf:{index}")
                break
            stats["failures"].append({"index": index, "url": str(url)[:120],
                                      "error": str(res.get("error"))[:120]})
    if stats["fetched"]:
        ctx.note(f"[read] 抓到 {stats['fetched']} 篇正文（尝试 {stats['attempted']} 次）")
    elif stats["attempted"]:
        ctx.note(f"[read] 全文抓取未成功（尝试 {stats['attempted']} 次），退回摘要")
    return texts, pages_map, stats


# ---------------------------------------------------------------- read

def read(task: Any, ctx: RunContext) -> NodeResult:
    """从命中文献提取论断。有模型走真读摘要，无模型只做结构化，不编 claim。"""
    start = max(0, ctx.read_cursor)
    items = ctx.evidence[start:start + 5]
    ctx.read_cursor = start + len(items)
    if not items:
        return NodeResult(ok=True, summary="无待读文献（上游未命中或已读完）",
                          data={"items": [], "claims": [], "empty": True})

    # 优先读正文：摘要几乎不写样本量、失败案例与局限，而这些正是综述最该引用的
    fulltext_map, pages_map, fetched = _attach_fulltext(ctx, items)

    # 正文要留给 verify：校验得对着原文，而不是对着模型自己写的 support 自评。
    # 存回 ctx.evidence（同一批 dict 对象），有上限避免撑爆内存与 checkpoint。
    for rel, body in (fulltext_map or {}).items():
        idx = start + rel
        if isinstance(body, str) and body.strip() and 0 <= idx < len(ctx.evidence):
            ctx.evidence[idx]["fulltext"] = body[:FULLTEXT_KEEP_CHARS]
            spans = (pages_map or {}).get(rel)
            if spans:
                ctx.evidence[idx]["fulltext_pages"] = spans

    def _source_of(i: int, it: dict[str, Any]) -> str:
        body = fulltext_map.get(i)
        if body:
            return f"正文（前 {min(len(body), 6000)} 字）：{body[:6000]}"
        return f"摘要：{(it.get('abstract') or '（无摘要）')[:4000]}"

    digest = "\n\n".join(
        f"[{i + 1}] {it.get('title', '')} ({it.get('year') or 'n.d.'}, {it.get('venue') or it.get('source')})\n"
        f"{_source_of(i, it)}"
        for i, it in enumerate(items))

    claims: list[dict[str, Any]] = []
    offset = len(ctx.claims)
    text = _ask(ctx, _READ_SYSTEM,
                f"研究目标：{ctx.goal}\n\n文献：\n{digest}\n\n"
                "输出 JSON 数组，每项 {\"claim\": \"论断\", \"ref\": 文献序号, \"support\": \"原文中的依据片段\"}。"
                "有全文时依据必须来自正文，否则使用摘要。数字和结论必须出现在对应来源。只输出 JSON。",
                max_tokens=1600)
    if text:
        _stream(ctx, "read", text)
        for idx, raw in enumerate(_json_list(text)[:8], 1):
            claim = str(raw.get("claim") or "").strip()
            if not claim:
                continue
            ref = raw.get("ref")
            item = items[ref - 1] if isinstance(ref, int) and 1 <= ref <= len(items) else None
            claims.append({
                "claim_id": f"c{offset + idx}",
                "claim": claim[:400],
                "support": str(raw.get("support") or "")[:400],
                # 指回 ctx.evidence，verify 靠它找到原文；不存正文副本，避免重复占内存
                "evidence_index": (start + ref - 1
                                   if isinstance(ref, int) and 1 <= ref <= len(items)
                                   else None),
                "ref_title": (item or {}).get("title", ""),
                "ref_doi": (item or {}).get("doi", ""),
                "ref_url": (item or {}).get("url", ""),
                "extraction": ("llm_from_fulltext"
                               if isinstance(ref, int) and ref - 1 in fulltext_map
                               else "llm_from_abstract"),
            })
    empty_reason = ""
    if not claims:
        if _client(ctx) is None:
            empty_reason = "未配置模型，未做语义提取"
        elif not text:
            empty_reason = "模型调用失败或未返回正文"
        else:
            empty_reason = "模型回复中没有可解析的论断"
        ctx.note(f"[read] {empty_reason}")

    ctx.claims.extend(claims)
    return NodeResult(
        summary=f"阅读 {len(items)} 篇，提取论断 {len(claims)} 条"
                + (f"（{empty_reason}）" if empty_reason else ""),
        data={"items": [
            {"title": it.get("title", ""), "year": it.get("year", ""),
             "venue": it.get("venue", ""), "doi": it.get("doi", ""),
             "confidence": it.get("confidence", 0.0),
             "abstract_len": len(it.get("abstract") or "")}
            for it in items],
            "claims": claims,
            # 全文抓取是尽力而为：抓到几篇、为什么没抓到，都留痕
            "fulltext": fetched})


# ---------------------------------------------------------------- verify

_VERDICTS = ("supported", "partial", "unsupported", "contradicted")


def verify(task: Any, ctx: RunContext) -> NodeResult:
    """论断校验：**对着原文**判蕴含，而不是让模型给自己写的 support 打分。

    旧实现的依据是 read 产出的 `support`（模型自己的措辞），等于自我评价——
    顺着自己的话当然能判 supported。现在依据换成抓到的正文/摘要，并且：

    - 每条论断从原文里定位相关段落（不是整篇，避免越读越顺）；
    - 要求模型给出原文引文，`_quote_in_source` 核对引文是否真的存在；
    - supported 但拿不出可核验引文 → 降级 partial（写确定结论必须有出处）；
    - 完全没有原文的论断 → `unverified`，不冒充校验过。
    """
    pending = [c for c in ctx.claims if c["claim_id"] not in ctx.verified_claims]
    if not pending:
        summary = "无待校验论断（已全部校验过）" if ctx.claims else "未提取论断，本轮未执行语义校验"
        return NodeResult(ok=True, summary=summary,
                          data={"verdicts": [], "mode": "no_claims", "counts": {}})

    prepared: list[dict[str, Any]] = []
    for claim in pending:
        excerpt, source, basis, pages = _claim_evidence(ctx, claim)
        prepared.append({"claim": claim, "excerpt": excerpt,
                         "source": source, "basis": basis, "pages": pages})
    judged = [p for p in prepared if p["excerpt"]]

    verdicts: list[dict[str, Any]] = []
    if _client(ctx) is None:
        # 无模型：只判定引用能否溯源，明确标注这不是语义校验（与升级前一致）
        for claim in pending:
            verdicts.append({
                "claim_id": claim["claim_id"],
                "verdict": "partial" if (claim.get("ref_doi") or claim.get("ref_url")) else "unsupported",
                "reason": ("元数据可溯源（有 DOI/URL）；未做语义蕴含校验"
                           if (claim.get("ref_doi") or claim.get("ref_url"))
                           else "引用无可追溯标识（既无 DOI 也无 URL）"),
                "mode": "metadata_only",
                "traceable": _traceable(claim),
            })
        ctx.note("[verify] 未配置模型：只做元数据可核性判定，未做语义校验")
    else:
        text = ""
        if judged:
            listing = "\n\n".join(
                f"[{p['claim']['claim_id']}] 论断：{p['claim']['claim']}\n"
                f"原文片段（来源级别 {p['basis']}）：\n{p['excerpt']}"
                for p in judged)
            text = _ask(ctx, _VERIFY_SYSTEM,
                        f"研究目标：{ctx.goal}\n\n{listing}\n\n"
                        "输出 JSON 数组，每项 {\"claim_id\", \"verdict\", \"reason\", \"quote\"}。"
                        "只输出 JSON。", max_tokens=1200) or ""
        if text:
            _stream(ctx, "verify", text)
            by_id = {str(v.get("claim_id") or ""): v for v in _json_list(text)}
            for p in judged:
                claim, basis = p["claim"], p["basis"]
                v = by_id.get(claim["claim_id"], {})
                verdict = str(v.get("verdict") or "").lower()
                quote = str(v.get("quote") or "")[:400]
                reason = str(v.get("reason") or "")[:300]
                quote_ok = bool(quote) and _quote_in_source(quote, p["source"])
                # 只有正文才有页：摘要无页，硬标一个页码就是编
                page = (_page_of_quote(p["source"], p.get("pages") or [], quote)
                        if quote_ok and basis == "fulltext" else None)
                missing = verdict not in _VERDICTS
                downgraded = False
                if missing:
                    # 模型没答（漏条）：既不能当通过，也不该算成被驳回
                    verdict = "partial"
                    reason = "模型未对该条给出判定（保守降级，不计入通过）"
                elif verdict == "supported" and not quote_ok:
                    # 要写确定结论，就必须能指到原文是哪一句支持的
                    verdict = "partial"
                    downgraded = True
                    reason = f"未提供可核验的原文引文，降级为部分支持：{reason}"[:300]
                verdicts.append({
                    "claim_id": claim["claim_id"], "verdict": verdict,
                    "reason": reason, "quote": quote, "quote_verified": quote_ok,
                    "quote_page": page,
                    "basis": basis, "mode": "llm_entailment",
                    "traceable": _traceable(claim),
                    "missing": missing, "downgraded": downgraded,
                })
            paged = sum(1 for v in verdicts if v.get("quote_page"))
            ctx.note(f"[verify] 语义校验 {len(judged)} 条依据原文"
                     f"（全文 {sum(1 for p in judged if p['basis'] == 'fulltext')} / "
                     f"摘要 {sum(1 for p in judged if p['basis'] == 'abstract')}）"
                     + (f"；{paged} 条可定位到页码" if paged else ""))
        else:
            # 有原文但模型没给出判定（超时/返回空）：如实标「未完成」，不冒充校验
            for p in judged:
                claim = p["claim"]
                verdicts.append({
                    "claim_id": claim["claim_id"], "verdict": "unverified",
                    "reason": "模型调用失败或返回空，未完成语义校验",
                    "quote": "", "quote_verified": False, "basis": p["basis"],
                    "mode": "llm_failed", "traceable": _traceable(claim),
                })

        # 没有原文依据的：无论模型是否可用，都不能假装校验过
        for p in prepared:
            if p["excerpt"]:
                continue
            claim = p["claim"]
            verdicts.append({
                "claim_id": claim["claim_id"], "verdict": "unverified",
                "reason": "未取到可核验的原文依据（既无正文也无摘要），无法做语义校验",
                "quote": "", "quote_verified": False, "basis": "none",
                "mode": "no_evidence", "traceable": _traceable(claim),
            })

    ctx.verified_claims.update(v["claim_id"] for v in verdicts)
    # 光有 id 集合没用：write 要知道每条是 supported 还是被驳回
    ctx.claim_verdicts.update({v["claim_id"]: v for v in verdicts})
    counts: dict[str, int] = {}
    for v in verdicts:
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    # 依据级别与引文核验情况单独统计：这是「校验到底有多硬」的证据，
    # 只报 supported 数量会掩盖「全是摘要级、引文全编造」这种空转。
    basis_counts = {
        b: sum(1 for v in verdicts if v.get("basis") == b)
        for b in ("fulltext", "abstract", "claim_support", "none")
    }
    quote_verified = sum(1 for v in verdicts if v.get("quote_verified"))
    quote_paged = sum(1 for v in verdicts if v.get("quote_page"))
    downgraded = sum(1 for v in verdicts if v.get("downgraded"))

    _BASIS_SHORT = (("fulltext", "正文"), ("abstract", "摘要"),
                    ("claim_support", "自述"), ("none", "无依据"))
    basis_desc = " / ".join(f"{label} {basis_counts[key]}"
                            for key, label in _BASIS_SHORT if basis_counts[key]) or "无"

    for v in verdicts:
        if v["verdict"] in ("unsupported", "contradicted"):
            claim = next((c for c in ctx.claims if c["claim_id"] == v["claim_id"]), {})
            ctx.publish("format.issue", "a9.verify", {
                "source": claim.get("ref_title", "")[:80] or v["claim_id"],
                "message": f"论断 {v['claim_id']} 判定为 {v['verdict']}：{v['reason'][:160]}",
                "stage": "verify",
            }, event_key=f"a9:{ctx.run_id}:verify:{v['claim_id']}")

    return NodeResult(
        summary=(f"校验 {len(verdicts)} 条："
                 + "，".join(f"{k} {n}" for k, n in counts.items())
                 + f"（依据 {basis_desc}；引文可核验 {quote_verified} 条"
                 + (f"，其中 {quote_paged} 条定位到页码" if quote_paged else "")
                 + (f"，{downgraded} 条因引文不可核验降级" if downgraded else "") + "）"),
        data={"verdicts": verdicts, "counts": counts,
              "basis_counts": basis_counts,
              "quote_verified": quote_verified,
              "quote_paged": quote_paged,
              "downgraded": downgraded,
              "mode": verdicts[0]["mode"] if verdicts else "none"})


# ---------------------------------------------------------------- compute

def _summarize(ctx: RunContext) -> dict[str, Any]:
    """真实统计（纯计算，可复算）。

    ★ 独立成函数：`literature_review` 模板里根本没有 compute 节点，
    若 write / review 只读 `ctx.results`，正文就会写出「命中 0 条」而参考文献却是 20 条。
    凡是需要统计的节点都调这里，保证数字永远与证据池一致。
    """
    items = ctx.evidence
    confidences = [float(i.get("confidence") or 0) for i in items]
    years: dict[str, int] = {}
    sources: dict[str, int] = {}
    for item in items:
        year = str(item.get("year") or "n.d.")
        years[year] = years.get(year, 0) + 1
        src = str(item.get("source") or "unknown")
        sources[src] = sources.get(src, 0) + 1

    traceable_n = sum(1 for i in items if _traceable(i))
    stats = {
        "n_evidence": len(items),
        "n_traceable": traceable_n,
        "traceable_ratio": round(traceable_n / len(items), 3) if items else 0.0,
        "confidence_mean": round(statistics.fmean(confidences), 3) if confidences else 0.0,
        "confidence_median": round(statistics.median(confidences), 3) if confidences else 0.0,
        "confidence_min": round(min(confidences), 3) if confidences else 0.0,
        "confidence_max": round(max(confidences), 3) if confidences else 0.0,
        "by_year": dict(sorted(years.items())),
        "by_source": sources,
        "n_claims": len(ctx.claims),
        "search_errors": ctx.search_errors,
        "llm_used": ctx.llm_used,
    }
    ctx.results = stats
    return stats


def _sandbox_recompute(ctx: RunContext, stats: dict[str, Any]) -> dict[str, Any]:
    """让云端沙箱**独立复算**同一批统计量，与本进程结果对账。

    为什么要这么做：`_summarize` 是本地算的，写进正文的「可溯源率 63%」没人复核过。
    真沙箱能提供一次独立计算——两个实现给出同一组数字，才谈得上「可复算」。

    未配置沙箱时返回 `{"status": "not_configured"}`，**不假装算过**；
    复算脚本只吃我们传进去的 JSON，不读文件、不联网。
    """
    from .. import sandbox

    if not sandbox.base_url():
        return {"status": "not_configured",
                "detail": "未配置 SCILOOP_SANDBOX_URL，本轮统计仅在本地完成"}

    # 只传复算需要的字段，避免把整池证据塞进沙箱
    rows = [{"confidence": float(i.get("confidence") or 0),
             "year": i.get("year"),
             "traceable": bool(i.get("doi") or i.get("url") or i.get("pdf_url"))}
            for i in ctx.evidence if isinstance(i, dict)]
    payload = json.dumps(rows, ensure_ascii=False)

    code = (
        "import json\n"
        f"rows = json.loads({payload!r})\n"
        "n = len(rows)\n"
        "conf = [r['confidence'] for r in rows]\n"
        "trace = sum(1 for r in rows if r['traceable'])\n"
        "print(json.dumps({\n"
        "    'n_evidence': n,\n"
        "    'traceable_ratio': round(trace / n, 4) if n else 0.0,\n"
        "    'confidence_mean': round(sum(conf) / n, 4) if n else 0.0,\n"
        "}, ensure_ascii=False))\n"
    )
    res = sandbox.execute(code, language="python", timeout=30)
    if not res.get("ok"):
        ctx.note(f"[compute] 云端沙箱复算未完成：{res.get('error')} {res.get('detail', '')}"[:200])
        return {"status": "failed", "error": res.get("error"),
                "detail": str(res.get("detail") or "")[:200]}

    try:
        remote = json.loads((res.get("stdout") or "").strip().splitlines()[-1])
    except Exception:
        return {"status": "failed", "error": "BAD_OUTPUT",
                "detail": "沙箱输出不是 JSON，无法对账"}

    diffs: list[str] = []
    if int(remote.get("n_evidence", -1)) != int(stats.get("n_evidence", -2)):
        diffs.append(f"n_evidence 本地 {stats.get('n_evidence')} vs 沙箱 {remote.get('n_evidence')}")
    for key in ("traceable_ratio", "confidence_mean"):
        try:
            if abs(float(remote.get(key) or 0) - float(stats.get(key) or 0)) > 0.01:
                diffs.append(f"{key} 本地 {stats.get(key)} vs 沙箱 {remote.get(key)}")
        except (TypeError, ValueError):
            diffs.append(f"{key} 无法比较")

    if diffs:
        # 对不上就说对不上，不能悄悄用本地值覆盖
        ctx.publish("format.issue", "a9.compute", {
            "source": "compute", "stage": "compute",
            "message": "沙箱复算与本地统计不一致：" + "；".join(diffs)[:180],
        }, event_key=f"a9:{ctx.run_id}:compute:crosscheck")
    return {"status": "ok" if not diffs else "mismatch",
            "remote": remote, "diffs": diffs,
            "duration_ms": res.get("duration_ms")}


def compute(task: Any, ctx: RunContext) -> NodeResult:
    """统计节点：算出指标并落 analysis.json；配了云端沙箱就做一次独立复算对账。"""
    node = "a9.compute"
    ctx.publish("tool.call", node, {
        "tool": "stat.summary", "stage": "compute",
        "args": {"n": len(ctx.evidence),
                 "fields": ["confidence", "year", "source", "traceable"]},
    }, event_key=f"a9:{ctx.run_id}:compute:call")

    stats = _summarize(ctx)
    crosscheck = _sandbox_recompute(ctx, stats)
    stats["sandbox_crosscheck"] = crosscheck

    artifact = _save_artifact(ctx, "analysis.json",
                              json.dumps(stats, ensure_ascii=False, indent=2),
                              media_type="application/json")
    ctx.publish("tool.result", node, {
        "tool": "stat.summary", "stage": "compute",
        "n_evidence": stats["n_evidence"], "traceable_ratio": stats["traceable_ratio"],
        "confidence_mean": stats["confidence_mean"],
        "sandbox": crosscheck.get("status"),
    }, event_key=f"a9:{ctx.run_id}:compute:result")

    if not ctx.evidence:
        ctx.publish("format.issue", node, {
            "source": "compute",
            "message": "无检索结果，统计量为空（未填占位数字）", "stage": "compute",
        }, event_key=f"a9:{ctx.run_id}:compute:empty")

    extra = {"ok": "（沙箱复算一致）", "mismatch": "（沙箱复算不一致，见 analysis.json）"}.get(
        str(crosscheck.get("status")), "")
    return NodeResult(
        summary=f"n={stats['n_evidence']}，可溯源率 {stats['traceable_ratio']:.0%}，"
                f"置信度均值 {stats['confidence_mean']}{extra}",
        data=stats, artifacts=[artifact] if artifact else [])


# ---------------------------------------------------------------- write

def _evidence_basis_note(ctx: RunContext) -> str:
    """按 verify 的实际依据级别写「局限」。

    这里不能写死「本稿未接入全文解析」——接了全文之后那句话就是假的；
    但也不能反过来吹「已全文校验」，因为实际可能整批只有摘要。
    """
    verdicts = getattr(ctx, "claim_verdicts", {}) or {}
    basis = [str(v.get("basis") or "") for v in verdicts.values() if isinstance(v, dict)]
    if not basis:
        return "本轮未产出论断校验结果，结论强度不可评估。"
    full = sum(1 for b in basis if b == "fulltext")
    abs_ = sum(1 for b in basis if b == "abstract")
    self_ = sum(1 for b in basis if b == "claim_support")
    none = sum(1 for b in basis if b == "none")
    if full and not abs_ and not self_ and not none:
        return (f"{full} 条论断均以抓取到的正文原文为依据完成语义校验，"
                "要求引文可在原文中定位；正文未覆盖的细节仍属推断。")
    parts: list[str] = []
    if full:
        parts.append(f"{full} 条以正文原文为依据")
    if abs_:
        parts.append(f"{abs_} 条仅有摘要级依据")
    if self_:
        parts.append(f"{self_} 条的依据来自上一阶段自述、未与独立原文比对")
    if none:
        parts.append(f"{none} 条无可用原文、未完成语义校验")
    tail = ("" if not abs_ else
            "；摘要通常不报告样本量、失败案例与实验条件，摘要级结论强度受此限制")
    return "论断校验依据：" + "、".join(parts) + tail + "。"


def write(task: Any, ctx: RunContext) -> NodeResult:
    """撰写 review.md：正文可来自模型，但**结论强度必须服从 verify 的判定**。

    改造前这里只读 `ctx.claims[:8]`，完全不看验证结果——verify 白跑，正文照样把
    没通过校验的论断写成事实。现在按 verdict 分组：
    supported 可断言 / partial 须写明强度有限 / unsupported·contradicted 只能进「局限」。
    """
    stats = _summarize(ctx)          # 模板里可能没有 compute 节点，这里自己算
    verdicts = getattr(ctx, "claim_verdicts", {}) or {}

    def _verdict(claim: dict) -> str:
        return str((verdicts.get(claim.get("claim_id", "")) or {}).get("verdict") or "")

    supported = [c for c in ctx.claims if _verdict(c) == "supported"]
    partial = [c for c in ctx.claims if _verdict(c) == "partial"]
    rejected = [c for c in ctx.claims if _verdict(c) in ("unsupported", "contradicted")]
    # "unverified"（无原文依据 / 模型未判定）也算未经校验，和「压根没有 verdict」同组
    unverified = [c for c in ctx.claims
                  if _verdict(c) not in ("supported", "partial", "unsupported", "contradicted")]

    _BASIS_LABEL = {"fulltext": "正文原文", "abstract": "仅摘要",
                    "claim_support": "上阶段自述", "none": "无原文"}

    def _fmt(items: list[dict]) -> str:
        lines: list[str] = []
        for c in items[:8]:
            basis = str((verdicts.get(c.get("claim_id", "")) or {}).get("basis") or "")
            suffix = f"；依据：{_BASIS_LABEL[basis]}" if basis in _BASIS_LABEL else ""
            lines.append(f"- {c['claim']}（出处：{c.get('ref_title') or '未标注'}{suffix}）")
        return "\n".join(lines) or "（无）"

    digest = (
        f"【已通过校验·可写成确定结论】\n{_fmt(supported)}\n\n"
        f"【证据部分支持·须写明强度有限】\n{_fmt(partial)}\n\n"
        f"【未通过校验或被反驳·禁止当作结论，只能写进「局限」并说明】\n{_fmt(rejected)}\n\n"
        f"【未经校验·不得断言】\n{_fmt(unverified)}"
    )
    memory_note = ""
    if ctx.memories:
        lines = "\n".join(
            f"- [{m.get('memory_type') or 'note'}] {m.get('text')}"
            for m in ctx.memories[:8])
        memory_note = f"已知的用户偏好与约束（来自长期记忆，须遵守）：\n{lines}\n\n"

    body = _ask(ctx, _WRITE_SYSTEM,
                f"研究目标：{ctx.goal}\n\n"
                f"{memory_note}"
                f"已提取论断（按校验结果分组）：\n{digest}\n\n"
                f"统计数据：{json.dumps(stats, ensure_ascii=False)}\n\n"
                "写一段 300-500 字的中文综述正文，分「研究现状」「证据强度」「局限」三小节。"
                "硬约束：只有【已通过校验】的论断可以写成确定结论；"
                "【部分支持】要标注证据强度有限；"
                "【未通过校验/被反驳】的不许写进结论，必须放在「局限」里说明哪条被驳回及原因；"
                "【未经校验】的不得断言。数字只能引用给定统计，禁止杜撰。"
                "依据级别也要体现在措辞上：「依据：正文原文」可写成确定结论，"
                "「依据：仅摘要」须写成「摘要报告了…」这类限定语气。", max_tokens=2000)
    if body:
        _stream(ctx, "write", body)
    else:
        ctx.note("[write] 未配置模型：正文按模板生成（图表化事实 + 真实统计），未做自由撰写")
        strength = (f"其中 {len(supported)} 条通过校验、{len(partial)} 条证据部分支持、"
                    f"{len(rejected)} 条未通过校验")
        body = (
            "### 研究现状\n\n"
            f"围绕「{ctx.goal}」，本次检索命中 {stats.get('n_evidence', 0)} 条文献，"
            f"来源分布为 {json.dumps(stats.get('by_source', {}), ensure_ascii=False)}。\n\n"
            "### 证据强度\n\n"
            f"可溯源比例 {stats.get('traceable_ratio', 0):.0%}，"
            f"元数据置信度均值 {stats.get('confidence_mean', 0)}。"
            f"共提取论断 {len(ctx.claims)} 条，{strength}。"
            + ("\n\n已通过校验的结论：\n" + "\n".join(f"- {c['claim']}" for c in supported[:5])
               if supported else "") + "\n\n"
            "### 局限\n\n"
            + _evidence_basis_note(ctx)
            + (f"另有 {len(rejected)} 条论断未通过校验，未写入结论："
               + "；".join(
                   f"{c['claim']}（{(verdicts.get(c['claim_id']) or {}).get('reason', '无依据')[:60]}）"
                   for c in rejected[:3])
               if rejected else "")
            + ("检索存在失败源：" + "；".join(f"{k}:{v}" for k, v in ctx.search_errors.items())
               if ctx.search_errors else "")
        )

    if rejected:
        ctx.publish("format.issue", "a9.write", {
            "source": "write",
            "message": (f"{len(rejected)} 条论断未通过校验，已按约束降级进「局限」而非写成结论："
                        + "、".join(c["claim_id"] for c in rejected[:6])),
            "stage": "write",
        }, event_key=f"a9:{ctx.run_id}:write:rejected")

    lines = [f"# {ctx.goal}", "",
             "> 由 SciLoop A9 编排引擎生成：任务拆解、派发决策、证据检索、统计与产物均落库可追溯。",
             "", "## 摘要", "", body.strip(), "", "## 参考文献", ""]
    if ctx.citations:
        for i, item in enumerate(ctx.citations, 1):
            authors = ", ".join(item.get("authors") or []) or "佚名"
            venue = item.get("venue") or item.get("source") or ""
            link = item.get("url") or (f"https://doi.org/{item['doi']}" if item.get("doi") else "")
            lines.append(f"{i}. {authors}. {item.get('title', '')}. {venue}, "
                         f"{item.get('year') or 'n.d.'}. {link}".rstrip())
    else:
        lines.append("_本次运行未检索到可引用文献（检索源不可用或未命中）。_")

    content = "\n".join(lines) + "\n"
    artifact = _save_artifact(ctx, "review.md", content, media_type="text/markdown")
    return NodeResult(summary=f"生成 review.md（{len(content)} 字符，引用 {len(ctx.citations)} 条）",
                      data={"artifact": artifact, "chars": len(content),
                            "references": len(ctx.citations)},
                      artifacts=[artifact] if artifact else [])


# ---------------------------------------------------------------- review

def peer_roles() -> list[dict[str, Any]]:
    """从 roster 读可用角色（只读，不改 vendor）。

    读不到就返回空列表——调用方用兜底角色名，不能让「roster 坏了」把协商整条掐掉。
    """
    try:
        from .vendor import CapabilityRegistry

        reg = CapabilityRegistry()
        reg.load_roster()
        out: list[dict[str, Any]] = []
        for w in reg.active_workers():
            kinds = sorted({getattr(k, "value", str(k))
                            for c in w.capabilities for k in c.task_kinds})
            out.append({"worker_id": w.worker_id, "role": w.role,
                        "display_name": w.display_name, "task_kinds": kinds})
        return out
    except Exception:
        return []


def _pick_peer(kind: str, fallback: str) -> str:
    """按能力挑一个角色 id：优先 worker_id，其次 role，最后兜底名。"""
    for w in peer_roles():
        if kind in (w.get("task_kinds") or []):
            return str(w.get("worker_id") or w.get("role") or fallback)
    return fallback


def _peer_system(to_role: str, from_role: str) -> str:
    return (f"你是科研协作团队里的 {to_role}，正在和 {from_role} 就同一份研究结论对齐。"
            "只回答对方问的那一点：明确表态（撤回 / 修正 / 维持），并给出理由。"
            "没有依据就直说无法判断，不要编造文献或数字。回答控制在 120 字以内。")


def _ask_peer_style_reply(to_role: str, from_role: str, question: str,
                          max_tokens: int = 400) -> tuple[str | None, str]:
    """HTTP 路由用的版本：没有 RunContext，模型从设置里现取。

    返回 `(回复, 失败原因)`；拿不到回复时**不编造立场**。
    """
    try:
        from ..services.llm import LLMClient

        client = LLMClient.from_settings()
    except Exception as exc:
        return None, f"模型配置读取失败：{type(exc).__name__}"
    if client is None or not getattr(client, "available", False):
        return None, "未配置模型，无法生成回复（不代填立场）"
    try:
        text = client.chat([
            {"role": "system", "content": _peer_system(to_role, from_role)},
            {"role": "user", "content": str(question)[:4000]},
        ], max_tokens=max_tokens)
    except Exception as exc:
        return None, f"模型调用失败：{type(exc).__name__}"
    text = (text or "").strip()
    if not text:
        return None, "模型返回空，未生成回复"
    return text[:800], ""


def _consult_peer(ctx: RunContext, from_role: str, to_role: str,
                  question: str, max_tokens: int = 400) -> dict[str, Any]:
    """让 `to_role` 回答 `from_role` 的问题：先落库，再生成回复，再落库。

    **没有模型就不生成回复**：返回 `reply=None` 并给出原因，绝不代对方填一句「同意」。
    这样协商记录里「谁说了什么」每一条都能追到真实来源。
    """
    try:
        mailbox = AgentMailbox(ctx.db)
        sent = mailbox.send(ctx.run_id, ctx.tenant_id, from_role, to_role,
                            question, kind="question")
    except Exception as exc:
        return {"asked": question, "reply": None, "seq": None,
                "reason": f"消息落库失败：{type(exc).__name__}"}

    system = _peer_system(to_role, from_role)
    reply = _ask(ctx, system, question, max_tokens=max_tokens)
    if not reply:
        return {"asked": question, "reply": None, "seq": sent.get("seq"),
                "reply_seq": None,
                "reason": "未配置模型或调用失败，未生成回复（不代填立场）"}
    reply = reply.strip()[:800]
    try:
        got = mailbox.reply(ctx.run_id, ctx.tenant_id, to_role, from_role,
                            reply, reply_to=int(sent.get("seq") or 0))
        reply_seq = got.get("seq")
    except Exception:
        reply_seq = None
    return {"asked": question, "reply": reply, "seq": sent.get("seq"),
            "reply_seq": reply_seq, "from_role": from_role, "to_role": to_role}


def _negotiate(ctx: RunContext, verdicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对「被驳回/被反驳」的论断开一轮角色间协商（最多 2 条，避免刷模型）。"""
    contested = [v for v in verdicts
                 if str(v.get("verdict")) in ("contradicted", "unsupported")]
    if not contested:
        return []
    if _client(ctx) is None:
        ctx.note("[review] 未配置模型，无法开展角色间协商（不以固定话术代替）")
        return []
    author = _pick_peer("write", "author")
    reviewer = _pick_peer("review", "reviewer")
    out: list[dict[str, Any]] = []
    for v in contested[:2]:
        claim = next((c for c in ctx.claims if c.get("claim_id") == v.get("claim_id")), {})
        text = str(claim.get("claim") or "")[:120]
        question = (f"你负责的论断「{text}」在语义校验中被判为 {v.get('verdict')}，"
                    f"理由：{str(v.get('reason') or '')[:160]}。"
                    "请回应：撤回、修正还是维持？并给出可核验的依据。")
        res = _consult_peer(ctx, author, reviewer, question)
        res["claim_id"] = v.get("claim_id")
        out.append(res)
    done = sum(1 for r in out if r.get("reply"))
    ctx.note(f"[review] 角色间协商 {len(out)} 轮（{author} → {reviewer}），"
             f"收到回复 {done} 条")
    return out


def review(task: Any, ctx: RunContext) -> NodeResult:
    """自纠正：核对引用可溯源性、论断判定结果与统计一致性，产出 review_report.json。"""
    issues: list[dict[str, str]] = []
    if not ctx.citations:
        issues.append({"kind": "no_citation", "detail": "无参考文献，不得声称有文献支撑"})
    for item in ctx.citations:
        if not _traceable(item):
            issues.append({"kind": "untraceable",
                           "detail": f"《{(item.get('title') or '')[:60]}》既无 DOI 也无 URL"})
    for claim in ctx.claims:
        if not claim.get("ref_doi") and not claim.get("ref_url"):
            issues.append({"kind": "claim_without_ref",
                           "detail": f"论断「{claim.get('claim', '')[:50]}」未绑定可溯源出处"})
    stats = _summarize(ctx)
    if stats["n_evidence"] and stats["traceable_ratio"] < 0.5:
        issues.append({"kind": "weak_evidence",
                       "detail": f"可溯源率仅 {stats['traceable_ratio']:.0%}，结论强度应下调"})

    # 角色间协商：让作者 agent 对被反驳的论断表态，评审 agent 回应。
    # 协商记录只追加到 agent_messages，正文不因「协商过」就放松结论强度。
    negotiations = _negotiate(ctx, list((getattr(ctx, "claim_verdicts", {}) or {}).values()))

    report = {
        "run_id": ctx.run_id,
        "goal": ctx.goal,
        "llm_used": ctx.llm_used,
        "n_evidence": len(ctx.evidence),
        "n_citations": len(ctx.citations),
        "n_claims": len(ctx.claims),
        "traceable_ratio": stats["traceable_ratio"],
        "issues": issues,
        "negotiations": negotiations,
        "artifacts": sorted(ctx.artifacts),
    }
    artifact = _save_artifact(ctx, "review_report.json",
                              json.dumps(report, ensure_ascii=False, indent=2),
                              media_type="application/json")

    for i, issue in enumerate(issues):
        ctx.publish("format.issue", "a9.review", {
            "source": issue["kind"], "message": issue["detail"][:200], "stage": "review",
        }, event_key=f"a9:{ctx.run_id}:review:{i}")

    spoke = sum(1 for n in negotiations if n.get("reply"))
    base = f"核查完成，问题 {len(issues)} 条" if issues else "核查完成，未发现问题"
    if negotiations:
        base += f"；角色间协商 {len(negotiations)} 轮，收到回复 {spoke} 条"
    return NodeResult(
        summary=base,
        data=report, artifacts=[artifact] if artifact else [])


# ---------------------------------------------------------------- cite

def cite(task: Any, ctx: RunContext) -> NodeResult:
    """按真实条目生成 BibTeX；无条目就生成空文件并说明，不造条目。"""
    entries: list[str] = []
    used: set[str] = set()
    for item in ctx.citations:
        first_author = (item.get("authors") or ["anon"])[0]
        surname = re.sub(r"[^A-Za-z]", "", str(first_author).split()[-1] if str(first_author).split() else "anon") or "anon"
        year = item.get("year") or "nd"
        word = re.sub(r"[^A-Za-z]", "", (item.get("title") or "").split(" ")[0]) or "untitled"
        key = f"{surname.lower()}{year}{word.lower()}"
        base, n = key, 2
        while key in used:
            key, n = f"{base}{n}", n + 1
        used.add(key)
        fields = [
            f"  title = {{{item.get('title', '')}}}",
            f"  author = {{{' and '.join(item.get('authors') or ['Anonymous'])}}}",
            f"  year = {{{item.get('year') or 'n.d.'}}}",
        ]
        if item.get("venue"):
            fields.append(f"  journal = {{{item['venue']}}}")
        if item.get("doi"):
            fields.append(f"  doi = {{{item['doi']}}}")
        if item.get("url"):
            fields.append(f"  url = {{{item['url']}}}")
        entries.append(f"@article{{{key},\n" + ",\n".join(fields) + "\n}")

    content = ("\n\n".join(entries) if entries
               else "% 本次运行无可用文献条目，未生成任何虚构引用。\n")
    artifact = _save_artifact(ctx, "references.bib", content, media_type="text/plain")
    return NodeResult(summary=f"生成 BibTeX {len(entries)} 条",
                      data={"count": len(entries), "artifact": artifact},
                      artifacts=[artifact] if artifact else [])


# ---------------------------------------------------------------- memory

_MEMORY_COLLECTION = "A9 自动入库"
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "under", "into", "using",
    "based", "study", "analysis", "effect", "effects", "review", "via", "its",
})


def _kb_collection(svc: Any, tenant_id: str, workspace_id: str = "") -> dict:
    """拿（或建）本租户的「A9 自动入库」集合，重复运行不会建一堆同名集合。"""
    existing = svc.list_collections(tenant_id, limit=500).get("items") or []
    for coll in existing:
        if (coll.get("name") == _MEMORY_COLLECTION
                and (coll.get("project_id") or "") == workspace_id):
            return coll
    return svc.create_collection(
        tenant_id, name=_MEMORY_COLLECTION, field="general",
        project_id=workspace_id or None)


def memory(task: Any, ctx: RunContext) -> NodeResult:
    """把本轮检索到的证据写进知识库（可重复运行，按 source_ref 去重）。

    知识库不可用（表缺失/权限异常）时**如实标记失败**，不假装入库成功。
    """
    if not ctx.evidence:
        return NodeResult(ok=True, summary="无证据可入库",
                          data={"ingested": 0, "duplicates": 0, "note": "上游未命中"})

    node = "a9.memory"
    ctx.publish("tool.call", node, {
        "tool": "kb.ingest", "stage": "memory",
        "args": {"n": len(ctx.evidence[:20]), "collection": _MEMORY_COLLECTION},
    }, event_key=f"a9:{ctx.run_id}:memory:call")

    try:
        from kb.service.kb import KBService

        svc = KBService(ctx.db)
        coll = _kb_collection(svc, ctx.tenant_id, ctx.workspace_id)
        existing = {
            row["source_ref"] for row in ctx.db.query(
                "SELECT source_ref FROM kb_items WHERE tenant_id=? AND collection_id=? "
                "AND source_ref IS NOT NULL", (ctx.tenant_id, coll["id"]))
        }
        ingested, duplicates = 0, 0
        for item in ctx.evidence[:20]:
            ref = (item.get("doi") or item.get("url")
                   or f"{item.get('source')}:{item.get('id')}")
            if not ref or ref in existing:
                duplicates += 1
                continue
            svc.create_item(
                tenant_id=ctx.tenant_id,
                collection_id=coll["id"],
                kind="evidence",
                title=(item.get("title") or "未命名文献")[:200],
                content={
                    "abstract": item.get("abstract") or "",
                    "authors": item.get("authors") or [],
                    "year": item.get("year") or "",
                    "venue": item.get("venue") or "",
                    "doi": item.get("doi") or "",
                    "url": item.get("url") or "",
                    "confidence": item.get("confidence"),
                    "run_id": ctx.run_id,
                },
                source_ref=ref,
                subject_tags=[str(item.get("source") or "")],
                changed_by="a9.memory",
            )
            existing.add(ref)
            ingested += 1
    except Exception as exc:
        reason = f"知识库入库失败：{type(exc).__name__}: {exc}"[:220]
        ctx.note(f"[memory] {reason}")
        ctx.publish("format.issue", node, {
            "source": "kb", "message": reason, "stage": "memory",
        }, event_key=f"a9:{ctx.run_id}:memory:error")
        return NodeResult(ok=True, summary="入库失败（已如实上报）",
                          data={"ingested": 0, "duplicates": 0, "error": reason},
                          skipped=True, skip_reason=reason)

    ctx.publish("tool.result", node, {
        "tool": "kb.ingest", "stage": "memory",
        "ingested": ingested, "duplicates": duplicates,
        "collection_id": coll["id"],
    }, event_key=f"a9:{ctx.run_id}:memory:result")

    return NodeResult(summary=f"入库 {ingested} 条（重复跳过 {duplicates} 条）",
                      data={"ingested": ingested, "duplicates": duplicates,
                            "collection_id": coll["id"], "collection": _MEMORY_COLLECTION})


# ---------------------------------------------------------------- extend

def _keywords(titles: list[str], limit: int = 6) -> list[str]:
    """从标题里取高频实词，用于滚雪球检索（不依赖模型）。"""
    counts: dict[str, int] = {}
    for title in titles:
        for word in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", title or ""):
            low = word.lower()
            if low in _STOPWORDS:
                continue
            counts[low] = counts.get(low, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:limit]]


def extend(task: Any, ctx: RunContext) -> NodeResult:
    """滚雪球检索：用已命中文献的高频术语再搜一轮，补充证据池。

    这是真实二次检索，不是编造「更多文献」；新增为 0 也如实上报。
    """
    node = "a9.extend"
    if not ctx.evidence:
        return NodeResult(ok=True, summary="无种子文献可扩展（上游未命中）",
                          data={"added": 0, "query": ""})
    if ctx.search_fn is None:
        return NodeResult(ok=True, summary="检索服务未注入，跳过扩展",
                          data={"added": 0}, skipped=True, skip_reason="检索服务未注入")

    seed_titles = [i.get("title") or "" for i in ctx.evidence[:5]]
    terms = _keywords(seed_titles)
    query = " ".join(terms) if terms else (ctx.query or ctx.goal)

    ctx.publish("tool.call", node, {
        "tool": "academic_search", "stage": "extend",
        "args": {"query": query, "mode": "snowball", "seeds": len(seed_titles)},
    }, event_key=f"a9:{ctx.run_id}:extend:call")

    before = {i.get("title") for i in ctx.evidence}
    try:
        data = ctx.search_fn(query, 5) or {}
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:200]
        ctx.publish("format.issue", node, {
            "source": "extend", "message": f"滚雪球检索失败：{reason}", "stage": "extend",
        }, event_key=f"a9:{ctx.run_id}:extend:error")
        return NodeResult(ok=True, summary="扩展检索失败（已上报）", data={"added": 0},
                          skipped=True, skip_reason=reason)

    incoming = data.get("results") or []
    fresh = [i for i in incoming if (i.get("title") or "") not in before]
    _merge_ctx(ctx, incoming)
    added = len(ctx.evidence) - len(before)

    ctx.publish("tool.result", node, {
        "tool": "academic_search", "stage": "extend",
        "query": query, "fetched": len(incoming), "added": added,
    }, event_key=f"a9:{ctx.run_id}:extend:result")
    for source, hits in (data.get("per_source") or {}).items():
        ctx.publish("citation.resolved", node, {
            "source": source, "hits": hits,
            "confidence": 0.0, "traceable": False,
            "note": f"滚雪球补充检索（query: {query[:60]}）", "stage": "extend",
        }, event_key=f"a9:{ctx.run_id}:extend:citation:{source}")

    return NodeResult(summary=f"扩展检索新增 {added} 条（累计 {len(ctx.evidence)} 条，检索式：{query}）",
                      data={"query": query, "fetched": len(incoming), "added": added,
                            "total": len(ctx.evidence),
                            "new_titles": [i.get("title") for i in fresh][:5]})


# ---------------------------------------------------------------- arbitrate

def arbitrate(task: Any, ctx: RunContext) -> NodeResult:
    """冲突仲裁：同一 DOI 的多源元数据打架时，留痕后再裁决，绝不静默择一。

    裁决依据：元数据置信度（有 DOI / 摘要够长 / 有年份 / 有作者）。
    置信度差额太小（< 0.15）视为证据不足 → A9 `Arbiter` 会自动升级 HITL 并留痕。
    """
    node = "a9.arbitrate"
    blackboard, arbiter = _arbiter_env(ctx)
    unresolved = blackboard.get_unresolved_conflicts()

    if not unresolved:
        return NodeResult(ok=True, summary="无未决冲突（多源元数据一致）",
                          data={"conflicts": 0, "resolved": 0, "escalated": 0})

    ctx.publish("tool.call", node, {
        "tool": "arbiter.resolve", "stage": "arbitrate",
        "args": {"conflicts": len(unresolved),
                 "rule": "metadata_confidence_margin", "hitl_below": 0.15},
    }, event_key=f"a9:{ctx.run_id}:arbitrate:call")

    decisions: list[dict[str, Any]] = []
    resolved, escalated = 0, 0
    for conflict in unresolved:
        positions = sorted(conflict.positions,
                           key=lambda p: float(p.get("confidence") or 0), reverse=True)
        top = positions[0]
        second = positions[1] if len(positions) > 1 else None
        margin = float(top.get("confidence") or 0) - float((second or {}).get("confidence") or 0)
        verdict = str(top.get("conclusion") or "")
        # 差额越大越有信心；差额过小时 A9 会按 <0.7 自动升级 HITL
        decision_confidence = round(min(0.95, 0.55 + margin), 3)
        evidence = (f"按元数据置信度择优：{top.get('worker_id')} {top.get('confidence')}"
                    f" vs {(second or {}).get('worker_id', '—')} "
                    f"{(second or {}).get('confidence', '—')}，差额 {margin:.2f}")

        arbiter.create_arbitration_task(conflict)
        record = arbiter.submit_arbitration_result(
            conflict.conflict_id, "a9.arbitrate", verdict=verdict,
            evidence=evidence, confidence=decision_confidence)

        hitl = bool(getattr(record, "escalated_to_hitl", False))
        decisions.append({
            "conflict_id": conflict.conflict_id,
            "object_id": conflict.object_id,
            "verdict": verdict,
            "confidence": decision_confidence,
            "margin": round(margin, 3),
            "positions": len(positions),
            "escalated_to_hitl": hitl,
            "resolution": getattr(getattr(record, "resolution", ""), "value",
                                  str(getattr(record, "resolution", ""))),
        })
        if hitl:
            escalated += 1
            ctx.publish("format.issue", node, {
                "source": conflict.object_id[:80],
                "message": f"证据置信度差额仅 {margin:.2f}，已升级人工裁决（冲突 {conflict.conflict_id}）",
                "stage": "arbitrate",
            }, event_key=f"a9:{ctx.run_id}:arbitrate:{conflict.conflict_id}:hitl")
        else:
            resolved += 1
        ctx.note(f"[arbitrate] {conflict.object_id[:60]} → {decision_confidence}")

    ctx.publish("tool.result", node, {
        "tool": "arbiter.resolve", "stage": "arbitrate",
        "conflicts": len(unresolved), "resolved": resolved, "escalated": escalated,
    }, event_key=f"a9:{ctx.run_id}:arbitrate:result")

    ctx.conflicts = decisions
    return NodeResult(
        summary=f"仲裁 {len(unresolved)} 个冲突：自动裁决 {resolved}，升级人工 {escalated}",
        data={"conflicts": len(unresolved), "resolved": resolved,
              "escalated": escalated, "decisions": decisions})


NODES: dict[str, Callable[[Any, RunContext], NodeResult]] = {
    "plan": plan,
    "search": search,
    "read": read,
    "verify": verify,
    "compute": compute,
    "write": write,
    "review": review,
    "cite": cite,
    "memory": memory,
    "extend": extend,
    "arbitrate": arbitrate,              # 有冲突才裁决；无冲突直接说明「无标的」
}
