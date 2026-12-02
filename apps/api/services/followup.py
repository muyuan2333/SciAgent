"""基于已完成 run 的多轮追问。

与「再开一个 run」的区别：追问**复用该 run 已经检索到的证据与引用**，不重新检索，
也不推进 DAG。它回答的是「你刚才那份东西里，第二点再展开说说」这类问题。

两条规矩：

1. **没模型就说没模型**。`LLMClient.from_settings()` 返回 None 时直接报
   「未配置模型」，不拿模板拼一段看起来像答案的话——那是编造。
2. **引用只能来自该 run 的证据池**。模型输出里出现的引文编号要能对回
   `citations`，对不上的不写进 citations 字段。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from .runs import RunService, _jload

FOLLOWUP_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS run_followups (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        turn INTEGER NOT NULL,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        citations_json TEXT NOT NULL DEFAULT '[]',
        model TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (tenant_id, run_id, turn)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_followups_run ON run_followups(tenant_id, run_id, id)",
]

MAX_CONTEXT_CHARS = 12_000          # 喂给模型的证据/正文上限
MAX_QUESTION_CHARS = 2_000
MAX_FULLTEXT_EXCERPT = 1400         # 单篇正文节选上限（按问题挑相关段落）

#: 这些轮次「没有真正回答」，只是写给用户的原因说明。
#: 它们保留在对话里（刷新后还能看到为什么没答），但不进下一轮的上下文。
_FAILURE_MARKERS = ("模型调用失败", "模型返回了空内容", "模型返回空内容",
                    "未配置模型")

_SYSTEM = (
    "你是科研助手，正在回答用户针对一份已生成的综述提出的追问。"
    "只能基于给定的证据与正文作答；证据里没有的，明确说「给定材料中未涉及」，"
    "不要引入外部知识，也不要编造引用编号。"
    "标注为「正文」的材料是我们抓到的原文，可以直接引用其中语句；"
    "标注为「摘要」的只有摘要级信息，不要据此断言原文里的数字或细节。"
    "回答用中文，简明。"
)


def _norm_title(text: Any) -> str:
    """标题归一：去标点、压空白、小写，用来把 citation 对回 evidence。"""
    import re

    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(text or "").lower())


def _evidence_index(evidence: list[Any]) -> dict[str, dict]:
    """按 doi / 归一标题建索引，供 citation → evidence 反查正文。"""
    index: dict[str, dict] = {}
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        doi = str(item.get("doi") or "").strip().lower()
        if doi:
            index[f"doi:{doi}"] = item
        title = _norm_title(item.get("title"))
        if title:
            index[f"t:{title}"] = item
    return index


def _find_evidence(index: dict[str, dict], cite: dict) -> dict | None:
    doi = str(cite.get("doi") or "").strip().lower()
    if doi and f"doi:{doi}" in index:
        return index[f"doi:{doi}"]
    title = _norm_title(cite.get("title"))
    if title and f"t:{title}" in index:
        return index[f"t:{title}"]
    return None


def _locate(text: str, excerpt: str) -> int:
    """在原文里定位节选，返回起始偏移；定不到返回 -1。

    节选是**压过空白**的（`_best_excerpt` 会 `" ".join(split())`），不能直接
    `find`，所以用前几个词的「空白弹性」匹配——CJK 没有空格，第一个词往往就很长，
    匹配到即定位。定不到就不标页码，不猜。
    """
    import re

    words = [w for w in str(excerpt or "").split() if w][:6]
    if not words:
        return -1
    pattern = r"\s+".join(re.escape(w) for w in words)
    m = re.search(pattern, str(text or ""))
    return m.start() if m else -1


def _page_label(pages: list[Any], start: int, length: int) -> str:
    """节选落在第几页（跨页给区间）；定不了就返回空串，不猜页码。"""
    if not pages or start < 0:
        return ""
    end = start + max(0, length)
    hit: list[int] = []
    for span in pages:
        if not isinstance(span, (list, tuple)) or len(span) < 3:
            continue
        try:
            page_no, s, e = int(span[0]), int(span[1]), int(span[2])
        except (TypeError, ValueError):
            continue
        if e <= start or s >= end:
            continue
        hit.append(page_no)
    if not hit:
        return ""
    low, high = min(hit), max(hit)
    return f"（原文第 {low} 页）" if low == high else f"（原文第 {low}–{high} 页）"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


#: 文件格式别名 → 规范化名。出现这些词基本只可能是「要这个格式的文件」。
#: 顺序无关，`_detect_format` 会按别名长度降序匹配（避免 "md" 抢走 "markdown"）。
_FORMAT_ALIASES: tuple[tuple[str, str], ...] = (
    ("word", "docx"), ("docx", "docx"),
    ("markdown", "md"), ("md", "md"),
    ("pdf", "pdf"),
    ("excel", "xlsx"), ("xlsx", "xlsx"),
    ("ppt", "pptx"), ("pptx", "pptx"),
    ("csv", "csv"), ("bibtex", "bib"),
)
#: 真能产出的格式（其余如实说做不到）
_SUPPORTED_FORMATS = ("docx", "md")

#: 指向「这份文档本身」的词：用来识别改稿 / 导出请求
_DOC_WORDS = ("文档", "报告", "正文", "稿件", "稿子", "综述", "全文", "文稿",
              "段落", "章节", "这一节", "这段", "这一章", "这章", "表格")

#: 改稿动词：在现有正文上动刀
_REVISE_VERBS = ("修改", "改写", "润色", "扩写", "精简", "压缩", "重写", "补充",
                 "调整", "删掉", "删除", "加一段", "加一节", "改一下", "再展开",
                 "展开", "太长", "过长", "啰嗦", "简化", "缩短", "翻译")
#: 产出动词：要一份文件出来
_EXPORT_VERBS = ("导出", "输出", "保存", "另存", "转成", "转换成", "整理", "汇总",
                 "归整", "生成", "做一份", "做一个", "写一份", "打包", "下载",
                 "给我", "发我", "要一份", "来一份", "弄一份", "弄个")
#: 疑问标记：出现这些说明用户在**问内容**，不是要产出文件
_QUESTION_MARKERS = ("?", "？", "吗", "什么", "为什么", "怎么", "如何", "哪", "是否",
                     "多少", "几篇", "几页", "几个", "是不是", "有没有")

#: 「第三章」「第二节」这类章节指代
_CHAPTER_RE = re.compile(r"第[一二三四五六七八九十两\d]+[章节部分]")


def _detect_format(text: str) -> str:
    """识别用户点名的文件格式，返回规范化名；没点名返回空串。

    英文别名要按词边界匹配：`md` 不能命中 `command` 之类的子串。
    """
    for alias, canon in sorted(_FORMAT_ALIASES, key=lambda x: -len(x[0])):
        if alias.isascii():
            if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", text):
                return canon
        elif alias in text:
            return canon
    return ""


def classify_followup_action(question: str) -> str:
    """追问里夹带动作时，判断能不能就地执行。

    返回：`export`（导出文档）/ `revise`（改现有文档）/ `request`（普通提问）/ `unsupported`。

    为什么不再一律当「新任务」推走：追问本来就是会话的一部分，
    「把这份文档第三章再展开」「整理成 word 发我」都是在改上一轮的产物，
    推去新建一轮既慢又可能得到不同结论（用户明确指出这样很不好）。

    **判定不能靠「动词 + 后缀」的组合**。真实事故：用户说「整理**一个** word 文档」，
    而词表里只写了「整理成 / 整理为」，少一个字就漏判成普通提问，模型于是回
    「给定材料中未涉及如何整理 Word 文档」。所以改成按**信号强度**分层：

    1. 点名了格式（word/docx/pdf/…）→ 几乎只可能是要这个格式的文件；
       不支持的格式直接说做不到，不猜。
    2. 指向「这份文档本身」+ 改稿动词（扩写/精简/润色…）→ revise。
    3. 指向「这份文档本身」+ 产出动词（整理/汇总/写一份…）→ export。
    4. 指向文档但是疑问句（在哪一页/讲了什么）→ request。
    5. 都没有 → request。
    """
    text = (question or "").strip().lower()
    if not text:
        return "request"

    fmt = _detect_format(text)
    if fmt:
        if fmt not in _SUPPORTED_FORMATS:
            return "unsupported"
        # 「把这份 word 文档第三章扩写一下」：既要格式又要改稿 → 先改稿（导出可后续再说）
        if any(v in text for v in _REVISE_VERBS):
            return "revise"
        return "export"

    points_at_doc = (any(w in text for w in _DOC_WORDS)
                     or bool(_CHAPTER_RE.search(text)))
    if not points_at_doc:
        return "request"

    if any(v in text for v in _REVISE_VERBS):
        return "revise"
    if any(v in text for v in _EXPORT_VERBS):
        return "export"
    # 提到文档却没有动作词：是疑问就老实回答；不是疑问就当成「给我一份」的省略说法
    if any(m in text for m in _QUESTION_MARKERS):
        return "request"
    return "export"


class FollowupService:
    def __init__(self, db: Any, bus: Any, runs: RunService,
                 llm_factory: Callable[[], Any] | None = None) -> None:
        self.db = db
        self.bus = bus
        self.runs = runs
        self.llm_factory = llm_factory

    # ------------------------------------------------------------ 读上下文
    def _context(self, tenant_id: str, run_id: str, question: str = "") -> dict:
        """从 run 的 state 投影出追问可用的材料。

        **优先用正文**：`read` 阶段抓到的 `fulltext` 就在 `state.evidence` 里，
        只读 abstract 等于把已付费抓到的原文扔了——追问也就答不了
        「原文怎么写的、在第几页」这类问题。
        """
        state = self.runs.state(tenant_id, run_id).get("state") or {}
        citations = state.get("citations") or []
        if not isinstance(citations, list):
            citations = []
        evidence = state.get("evidence") or []
        if not isinstance(evidence, list):
            evidence = []
        index = _evidence_index(evidence)

        lines: list[str] = []
        budget = MAX_CONTEXT_CHARS
        n_full = n_abs = 0
        for i, item in enumerate(citations, 1):
            if not isinstance(item, dict):
                continue
            head = f"[{i}] {item.get('title') or '（无标题）'}"
            meta = " · ".join(str(x) for x in (
                item.get("venue"), item.get("year"),
                item.get("doi") and f"doi:{item['doi']}") if x)
            ev = _find_evidence(index, item)
            full = str((ev or {}).get("fulltext") or "").strip()
            block = ""
            if full:
                excerpt = self._excerpt(full, question)
                if excerpt:
                    pos = _locate(full, excerpt)
                    label = _page_label((ev or {}).get("fulltext_pages") or [],
                                        pos, len(excerpt)) if pos >= 0 else ""
                    block = f"{head}\n{meta}\n正文{label}：{excerpt}\n"
            if block and len(block) + 40 <= budget:
                n_full += 1
            else:
                # 正文放不下（或没有正文）：退回摘要，别把整条条目丢掉
                block = f"{head}\n{meta}\n摘要：{str(item.get('abstract') or '')[:400]}\n"
                n_abs += 1
            if len(block) + 40 > budget:
                break
            lines.append(block)
            budget -= len(block)

        # 正文（review.md 优先）
        body = ""
        try:
            row = self.db.query(
                "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? "
                "AND name IN ('review.md','review_report.json') ORDER BY id LIMIT 1",
                (tenant_id, run_id))
            if row:
                from pathlib import Path
                path = Path(str(row[0]["path"] or ""))
                if path.is_file():
                    body = path.read_text(encoding="utf-8", errors="replace")[:budget]
        except Exception:
            body = ""
        return {"citations": citations, "evidence_count": len(evidence),
                "digest": "\n".join(lines), "body": body,
                "basis": {"fulltext": n_full, "abstract": n_abs},
                "goal": str(state.get("goal") or "")}

    @staticmethod
    def _excerpt(full: str, question: str) -> str:
        """按问题挑相关段落；挑不出来就退回开头（不返回空）。"""
        try:
            from ..orchestration.nodes import _best_excerpt

            return _best_excerpt(full, question or "", window=MAX_FULLTEXT_EXCERPT)
        except Exception:
            return full[:MAX_FULLTEXT_EXCERPT]

    # ------------------------------------------------------------ 追问
    def ask(self, principal: Any, run_id: str, question: str) -> dict:
        question = str(question or "").strip()
        if not question:
            raise ValueError("问题不能为空")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"问题过长（上限 {MAX_QUESTION_CHARS} 字）")

        # 追问里可能夹带「改文件 / 导出文件」的动作：能就地做的就做，不推去新建一轮
        action = classify_followup_action(question)
        if action == "unsupported":
            turn = self._next_turn(principal.tenant_id, run_id)
            answer = ("目前只能导出 Word（docx）或 Markdown；"
                      "PDF / Excel / PPT 还没有实现，换个格式或先要 docx 再自行另存。")
            self._save(principal.tenant_id, run_id, turn, question, answer, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False,
                       status="unsupported_format")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": answer,
                    "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}
        if action == "export":
            return self._export(principal, run_id, question)

        ctx = self._context(principal.tenant_id, run_id, question)
        if action == "revise":
            return self._revise(principal, run_id, question, ctx)
        llm = self.llm_factory() if self.llm_factory else None
        turn = self._next_turn(principal.tenant_id, run_id)

        if llm is None or not getattr(llm, "available", False):
            # 如实说没模型，而不是拼一段看起来像答案的话
            answer = ("未配置模型，无法回答追问。请先在「设置」里填写大模型的 "
                      "base_url / api_key / model，再重新提问。")
            self._save(principal.tenant_id, run_id, turn, question, answer, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False,
                       basis=ctx.get("basis"))
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": answer, "citations": [], "model": "",
                    "context_basis": ctx.get("basis"), "answered": False}

        history = self._history(principal.tenant_id, run_id)
        messages = [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": self._prompt(ctx, history, question)},
        ]
        try:
            answer = (llm.chat(messages, max_tokens=1200) or "").strip()
        except Exception as exc:
            # 模型抖动（上游 500/超时）不能让整个接口 500：追问失败是可预期状态，
            # 如实写进对话并把输入解锁，比前端只看到「追问失败：HTTP 500」有用。
            msg = (f"模型调用失败（{type(exc).__name__}），这条追问没有回答。\n\n"
                   "多为临时网络或额度问题，稍后重试即可。"
                   "只想把这一轮的正文导出成文档的话，可以说「导出成 word」，"
                   "那条路不依赖模型。")
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False,
                       basis=ctx.get("basis"), status="model_error")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "",
                    "context_basis": ctx.get("basis"), "answered": False,
                    "artifacts": []}
        if not answer:
            msg = ("模型返回了空内容，这条追问没有回答。可以换个问法，"
                   "或把问题聚焦到某一篇文献的具体结论上。")
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False,
                       basis=ctx.get("basis"), status="empty")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "",
                    "context_basis": ctx.get("basis"), "answered": False,
                    "artifacts": []}

        used = self._pick_citations(answer, ctx["citations"])
        model = str(getattr(llm, "model", "") or "")
        self._save(principal.tenant_id, run_id, turn, question, answer, used, model)
        self._emit(principal.tenant_id, run_id, turn, answered=True,
                   basis=ctx.get("basis"))
        return {"run_id": run_id, "turn": turn, "question": question,
                "answer": answer, "citations": used, "model": model,
                "context_basis": ctx.get("basis"), "answered": True}

    # ------------------------------------------------------------ 追问里的动作
    def _export(self, principal: Any, run_id: str, question: str) -> dict:
        """「整理成 word 发我」→ 直接把已写好的正文导出，不重新检索。"""
        turn = self._next_turn(principal.tenant_id, run_id)
        try:
            fmt = _detect_format(question.lower())
            out = (self.runs.export_markdown(principal.tenant_id, run_id)
                   if fmt == "md" else self.runs.export_docx(principal.tenant_id, run_id))
        except Exception as exc:
            msg = f"导出失败：{getattr(exc, 'detail', None) or exc}"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False,
                       status="export_failed")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "",
                    "context_basis": None, "answered": False, "artifacts": []}

        name = out["artifact"]
        size_kb = max(1, round(int(out["size_bytes"]) / 1024))
        answer = (f"已按这一轮的正文导出{' Markdown' if fmt == 'md' else ' Word'}：**{name}**（{size_kb} KB）。\n\n"
                  f"文件位置：{out['path']}\n"
                  "右侧「本轮产物」里可以直接下载或定位到文件夹。")
        self._save(principal.tenant_id, run_id, turn, question, answer, [], "")
        self._emit(principal.tenant_id, run_id, turn, answered=True, status="exported")
        return {"run_id": run_id, "turn": turn, "question": question,
                "answer": answer, "citations": [], "model": "",
                "context_basis": None, "answered": True, "artifacts": [name]}

    def _revise(self, principal: Any, run_id: str, question: str, ctx: dict) -> dict:
        """「第三章再展开」→ 基于现有正文 + 证据池重写，产出新版正文（不覆盖旧稿）。"""
        turn = self._next_turn(principal.tenant_id, run_id)
        body = self._review_markdown(principal.tenant_id, run_id)
        if not body:
            msg = "这一轮还没有正文（review.md），没有可以修改的对象。"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="no_body")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}

        section = None
        if len(body) > 6000:
            requested = _CHAPTER_RE.search(question)
            headings = list(re.finditer(r"(?m)^(#{1,6})\s+(.+)$", body))
            for index, heading in enumerate(headings):
                if requested and requested.group(0) in heading.group(2):
                    end = next((later.start() for later in headings[index + 1:]
                                if len(later.group(1)) <= len(heading.group(1))), len(body))
                    section = (heading.start(), end)
                    break
        source = body[section[0]:section[1]] if section else body
        if len(source) > 6000:
            msg = "正文过长，请点名一个不超过 6000 字的 Markdown 章节再修改。"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="too_long")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}

        llm = self.llm_factory() if self.llm_factory else None
        if llm is None or not getattr(llm, "available", False):
            msg = ("未配置模型，无法改写正文。请先在「设置」里填好模型后重试；"
                   "只想导出成 Word 的话可以直接说「导出成 word」。")
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="no_model")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}

        messages = [
            {"role": "system", "content": (
                "你在修改一份已有的文献综述。只做用户要求的改动，其余内容保持原样；"
                "不得引入正文之外的新事实，也不得编造引用编号。"
                "输出所给部分的完整 Markdown，不要解释、不要加代码围栏。")},
            {"role": "user", "content": (
                f"现有正文：\n\n{source}\n\n"
                f"可用证据（供核对，不要照抄）：\n{ctx.get('digest', '')[:2500]}\n\n"
                f"用户要求：{question}\n\n请输出修改后的完整 Markdown。")},
        ]
        try:
            revised = (llm.chat(messages, max_tokens=7000) or "").strip()
        except Exception as exc:
            msg = f"模型调用失败：{type(exc).__name__}"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="model_error")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}
        if not revised:
            msg = "模型返回空内容，正文没有改动。"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="empty")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}

        if section:
            revised = body[:section[0]] + revised + body[section[1]:]

        name = self._write_revision(principal.tenant_id, run_id, turn, revised)
        if not name:
            msg = "修订稿保存失败，请重试。"
            self._save(principal.tenant_id, run_id, turn, question, msg, [], "")
            self._emit(principal.tenant_id, run_id, turn, answered=False, status="save_failed")
            return {"run_id": run_id, "turn": turn, "question": question,
                    "answer": msg, "citations": [], "model": "", "context_basis": None,
                    "answered": False, "artifacts": []}
        answer = (f"已按你的要求改好，另存为 **{name}**（原 review.md 未覆盖）。\n\n"
                  "右侧「本轮产物」可下载；如果这版满意，也可以再让我「导出成 word」。")
        used = self._pick_citations(revised, ctx.get("citations") or [])
        model = str(getattr(llm, "model", "") or "")
        self._save(principal.tenant_id, run_id, turn, question, answer, used, model)
        self._emit(principal.tenant_id, run_id, turn, answered=True, status="revised")
        return {"run_id": run_id, "turn": turn, "question": question,
                "answer": answer, "citations": used, "model": model,
                "context_basis": ctx.get("basis"), "answered": True,
                "artifacts": [name] if name else []}

    def _review_markdown(self, tenant_id: str, run_id: str) -> str:
        try:
            rows = self.db.query(
                "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? "
                "AND (name='review.md' OR name LIKE 'review-v%.md') ORDER BY id DESC LIMIT 1",
                (tenant_id, run_id))
            if not rows:
                return ""
            from pathlib import Path as _P

            p = _P(str(rows[0]["path"] or ""))
            return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        except Exception:
            return ""

    def _write_revision(self, tenant_id: str, run_id: str, turn: int, text: str) -> str:
        """新版正文另存为 review-v<N>.md 并登记为产物（不覆盖原稿，便于对照）。"""
        try:
            from pathlib import Path as _P

            rows = self.db.query(
                "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? "
                "AND (name='review.md' OR name LIKE 'review-v%.md') ORDER BY id DESC LIMIT 1",
                (tenant_id, run_id))
            if not rows:
                return ""
            src = _P(str(rows[0]["path"] or ""))
            dest = src.parent / f"review-v{turn}.md"
            dest.write_text(str(text), encoding="utf-8")
            size = dest.stat().st_size
            self.runs.register_artifact(tenant_id, run_id, dest.name, str(dest), size)
            return dest.name
        except Exception:
            return ""

    # ------------------------------------------------------------ 内部
    @staticmethod
    def _prompt(ctx: dict, history: list[dict], question: str) -> str:
        hist = ""
        if history:
            hist = "\n".join(f"问：{h['question']}\n答：{h['answer'][:600]}" for h in history[-3:])
        return (
            f"研究目标：{ctx['goal']}\n\n"
            f"可用参考文献（共 {len(ctx['citations'])} 条，证据池 {ctx['evidence_count']} 条；"
            f"其中带正文 {ctx.get('basis', {}).get('fulltext', 0)} 条）：\n"
            f"{ctx['digest'] or '（无）'}\n\n"
            f"已生成正文（节选）：\n{ctx['body'] or '（无）'}\n\n"
            + (f"此前的追问：\n{hist}\n\n" if hist else "")
            + f"用户追问：{question}\n\n"
            "请基于以上材料回答；若材料不足以回答，直接说「给定材料中未涉及」。"
        )

    @staticmethod
    def _pick_citations(answer: str, citations: list[dict]) -> list[dict]:
        """只保留回答里真的引用到的编号，且必须能对回证据池。"""
        import re
        used: list[dict] = []
        for num in sorted({int(m) for m in re.findall(r"\[(\d{1,3})\]", answer)}):
            if 1 <= num <= len(citations) and isinstance(citations[num - 1], dict):
                item = citations[num - 1]
                used.append({"index": num, "title": item.get("title"),
                             "doi": item.get("doi"), "url": item.get("url")})
        return used

    def _next_turn(self, tenant_id: str, run_id: str) -> int:
        with self.db.transaction(lock_key=f"followups:{tenant_id}:{run_id}"):
            last = self.db.scalar(
                "SELECT MAX(turn) FROM run_followups WHERE tenant_id=? AND run_id=?",
                (tenant_id, run_id))
            turn = int(last or 0) + 1
            self.db.execute(
                "INSERT INTO run_followups (tenant_id,run_id,turn,question,answer,"
                "citations_json,model,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (tenant_id, run_id, turn, "", "", "[]", "", _now()))
        return turn

    def _history(self, tenant_id: str, run_id: str, limit: int = 5) -> list[dict]:
        """最近几轮问答，作为下一轮的上下文。

        跳过「没回答成功」的轮次（模型报错 / 返回空 / 未配置模型）：
        这些记录是写给用户看的，喂给模型只会让它顺着「调用失败」往下聊。
        """
        try:
            rows = self.db.query(
                "SELECT question, answer FROM run_followups WHERE tenant_id=? AND run_id=? "
                "AND answer<>'' "
                "ORDER BY turn DESC LIMIT ?", (tenant_id, run_id, limit + 3))
        except Exception:
            return []
        out = [dict(r) for r in (rows or [])
               if not str(r["answer"] or "").startswith(_FAILURE_MARKERS)]
        return list(reversed(out[:limit]))

    def _save(self, tenant_id: str, run_id: str, turn: int, question: str,
              answer: str, citations: list[dict], model: str) -> None:
        self.db.execute(
            "UPDATE run_followups SET question=?,answer=?,citations_json=?,model=? "
            "WHERE tenant_id=? AND run_id=? AND turn=?",
            (question, answer, json.dumps(citations, ensure_ascii=False), model,
             tenant_id, run_id, turn))

    def _emit(self, tenant_id: str, run_id: str, turn: int, answered: bool,
              basis: dict | None = None, status: str = "") -> None:
        try:
            payload = {"stage": "followup",
                       "status": status or ("finished" if answered else "no_model"),
                       "turn": turn, "answered": answered}
            if isinstance(basis, dict):
                # 让前端能看出这次追问用的是正文还是只有摘要
                payload["basis"] = basis
            self.bus.append(run_id, "stage.changed", "a3.followup", payload,
                            tenant_id=tenant_id,
                            event_key=f"followup:{run_id}:{turn}")
        except Exception:
            pass

    # ------------------------------------------------------------ 查询
    def list(self, tenant_id: str, run_id: str) -> dict:
        rows = self.db.query(
            "SELECT turn, question, answer, citations_json, model, created_at "
            "FROM run_followups WHERE tenant_id=? AND run_id=? AND answer<>'' ORDER BY turn",
            (tenant_id, run_id))
        items = []
        for r in rows or []:
            d = dict(r)
            d["citations"] = _jload(d.pop("citations_json", "[]"), [])
            items.append(d)
        return {"run_id": run_id, "followups": items, "total": len(items)}


__all__ = ["FollowupService", "FOLLOWUP_DDL"]
