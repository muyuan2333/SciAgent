"""通用任务通道（action channel）：让「建文档 / 写程序 / 复制文件」这类动手请求真的被执行。

背景
----
A9 流水线只会做一件事：把 goal 当研究课题 → 检索文献 → 写综述。因此
「在桌面新建一个 Word 文档」会被当成研究主题，检索命中 0 条，最后输出一篇
「证据不足」的综述——看起来像答非所问，其实是**整条链路问错了问题**。

本模块在拆解之前做一次意图判定：
- `research`：命中综述/文献/检索等主题形状 → 原 DAG 照旧；
- `action`  ：命中「动作动词 + 文件宾语」→ 直接执行并落盘，不检索、不写综述。

设计红线
--------
1. 不伪造：模型不可用时不编正文，只创建真实文件并把「正文未生成」如实写进事件。
2. 不越权：默认只写用户主目录下的已知文件夹（桌面/下载/文档）；显式绝对路径
   也拒绝系统目录（Windows / Program Files / 盘符根）。绝不覆盖已有文件，
   除非 goal 明确要求「覆盖/替换」，否则自动加 (1)(2) 后缀。
3. 不新增事件类型：沿用 stage.changed / node.started / node.finished / run.finished，
   节点名统一 `a9.action`，与 `a9.read` 等保持同一约定。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------- 意图判定

# ---------------------------------------------------------------- 任务分类

CATEGORY_LITERATURE = "literature"
CATEGORY_OFFICE = "office"
CATEGORY_CODE = "code"

CATEGORY_LABELS = {
    CATEGORY_LITERATURE: "文献分析",
    CATEGORY_OFFICE: "通用办公",
    CATEGORY_CODE: "代码开发",
}
CATEGORIES = tuple(CATEGORY_LABELS)

# 主题形状标记：出现即判定为科研综述请求（优先于动作动词）
_RESEARCH_MARKERS = (
    "综述", "文献", "研究进展", "研究现状", "系统评价", "荟萃分析", "meta分析",
    "meta-analysis", "systematic review", "literature", "survey", "参考文献",
    "文献检索", "研究综述", "检索策略", "证据等级",
)

# 代码开发标记：命中后还要有「动手」语义才算代码任务，否则「分析这段代码」会被误判
_CODE_MARKERS = (
    "程序", "代码", "脚本", "函数", "算法", "接口", "爬虫", "单元测试", "重构",
    "报错", "bug", "调试", "编译", "python", "javascript", "typescript", "java",
    "golang", "rust", "sql", "html", "css", "react", "vue", "正则表达式",
    ".py", ".js", ".ts", ".java", ".go", ".rs", ".sql",
)
# 代码场景的动作词（「分析代码」是研究，「修代码」才是开发）
_CODE_ACTIONS = (
    "写", "生成", "实现", "修", "改", "调试", "重构", "优化", "编译", "跑通",
    "补", "加", "删除", "替换", "迁移", "封装", "打包", "部署", "补全",
)

# 动作动词：必须和「文件宾语」或「路径提示」同现才算动手请求，避免误判正常提问
_ACTION_VERBS = (
    "新建", "创建", "建立", "建一个", "建个", "建一份", "生成", "写一个", "写个",
    "写一份", "做一份", "做一个", "制作", "复制", "拷贝", "移动", "重命名", "改名",
    "整理", "转换", "导出", "合并", "拆分", "保存",
)

# 文件宾语：动作作用的对象
_FILE_OBJECTS = (
    "文档", "文件", "word", "docx", "doc", "txt", "markdown", "md", "脚本",
    "程序", "代码", "表格", "excel", "xlsx", "csv", "幻灯片", "报告", "文稿",
    "周报", "月报", "简历", "会议纪要", "合同", "方案", "计划", "总结",
    "文件夹", "目录", "空文档", "空白文档",
)

# 路径提示：出现即说明用户指定了位置
_PATH_HINTS = ("桌面", "desktop", "下载", "download", "文档文件夹", "documents", "我的文档")

_KNOWN_FORMATS = ("docx", "xlsx", "csv", "md", "txt", "py", "json")
# 代码/标记语言扩展名：按代码通道生成，直接按文本写盘
_CODE_EXT = ("py", "js", "ts", "jsx", "tsx", "java", "go", "rs", "c", "cpp", "h",
             "sql", "html", "css", "sh", "yaml", "yml")


def classify_category(goal: str, brief: dict | None = None) -> tuple[str, str]:
    """判定任务分类，返回 `(category, reason)`，category ∈ literature/office/code。

    规则优先级（越靠前越优先）：
    1. `brief["category"]` 显式指定（前端分类按钮）——用户说了算；
    2. 研究主题词 → 文献分析（这条链路只做综述，误判成建文件代价更大）；
    3. 代码标记 → 代码开发；
    4. 动作动词 + 文件宾语/路径提示 → 通用办公；
    5. 其余 → 文献分析（保持既有行为）。
    """
    text = (goal or "").strip()
    forced = str((brief or {}).get("category") or "").strip().lower()
    if forced in CATEGORY_LABELS:
        return forced, f"用户指定分类「{CATEGORY_LABELS[forced]}」"
    if not text:
        return CATEGORY_LITERATURE, "目标为空"

    low = text.lower()
    for marker in _RESEARCH_MARKERS:
        if marker in low:
            return CATEGORY_LITERATURE, f"命中研究主题词「{marker}」"

    code_hit = next((m for m in _CODE_MARKERS if m in low), "")
    verb = next((v for v in _ACTION_VERBS if v in low), "")
    obj = next((o for o in _FILE_OBJECTS if o in low), "")
    hint = next((h for h in _PATH_HINTS if h in low), "")
    if code_hit:
        code_action = next((a for a in _CODE_ACTIONS if a in low), "")
        # 只有「代码标记 + 动手语义」才算代码开发；「分析这段代码」仍归文献分析。
        # 注意这里不把 obj 当动手语义——「代码/程序」本身就是代码标记，会自我触发。
        if code_action or verb or hint:
            return CATEGORY_CODE, f"命中代码标记「{code_hit}」+ 动作「{code_action or verb or hint}」"

    file_ids = list((brief or {}).get("file_ids") or [])
    if file_ids and not verb:
        # 带附件又没有动作动词 → 是「读并分析这份文档」，仍走文献分析
        return CATEGORY_LITERATURE, "携带附件且无动作动词，按文档分析处理"

    if verb and (obj or hint):
        return CATEGORY_OFFICE, f"命中动作「{verb}」+ 对象「{obj or hint}」"
    return CATEGORY_LITERATURE, "未命中动作模式"


def classify_intent(goal: str, brief: dict | None = None) -> tuple[str, str]:
    """兼容旧接口：文献分析 → research，其余 → action。"""
    category, reason = classify_category(goal, brief)
    return ("research" if category == CATEGORY_LITERATURE else "action"), reason


# ---------------------------------------------------------------- 路径解析


def _win_known_folder(reg_name: str) -> Path | None:
    """读注册表拿真实已知文件夹（中文系统 / OneDrive 重定向后 ~/Desktop 不一定存在）。"""
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            raw, _ = winreg.QueryValueEx(k, reg_name)
        path = Path(os.path.expandvars(str(raw))).expanduser()
        return path if str(path) else None
    except Exception:
        return None


def known_folder(which: str) -> Path:
    """桌面 / 下载 / 文档 三个已知文件夹，逐级回落。"""
    home = Path.home()
    table = {
        "desktop": (("Desktop",), home / "Desktop", home / "桌面"),
        "downloads": (("Downloads", "{374DE290-123F-4565-9164-39C4925E467B}"),
                      home / "Downloads", home / "下载"),
        "documents": (("Personal", "Documents"), home / "Documents", home / "文档"),
    }
    reg_names, *fallbacks = table.get(which, ((), home))
    for name in reg_names:
        got = _win_known_folder(name)
        if got and got.is_dir():
            return got
    for cand in fallbacks:
        if isinstance(cand, Path) and cand.is_dir():
            return cand
    for cand in fallbacks:
        if isinstance(cand, Path):
            return cand
    return home


# 系统目录：显式路径也不许写
_SYSTEM_PREFIXES = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "c:\\$recycle.bin", "/etc", "/usr", "/bin", "/sbin", "/var",
)


def _is_system_dir(path: Path) -> bool:
    s = str(path).replace("/", "\\").lower().rstrip("\\")
    if len(s) == 2 and s[1] == ":":          # 盘符根
        return True
    return any(s == p or s.startswith(p + "\\") for p in _SYSTEM_PREFIXES)


_EXPLICIT_WIN = re.compile(r"\b([A-Za-z]:[\\/][^\s，。；;,、\"'）)】]*)")
_EXPLICIT_POSIX = re.compile(r"(?<![\w:])(/[^\s，。；;,、\"'）)】]+)")


class ActionPathError(ValueError):
    """目标路径不安全或越出工作空间目录。用异常而不是静默改路径，避免「文件去哪了」。"""


def _within_workspace(target: Path, workspace_root: str) -> Path:
    """显式路径落在工作空间内才放行；越界直接拒绝（不静默改写目标）。"""
    if not workspace_root:
        return target
    try:
        from plugins.paths import guard
    except Exception:                      # 理论上不会发生；宁可保守拒绝
        raise ActionPathError("路径校验组件不可用，已拒绝写入工作空间外的位置")
    verdict = guard(workspace_root, {"dir": str(target)})
    if not verdict.get("ok"):
        raise ActionPathError(
            f"目标路径不在当前工作空间目录内：{target}（工作空间仅限 {workspace_root}）。"
            "请改成空间目录内的路径，或先解除该空间的目录绑定。")
    return target


def resolve_target_dir(goal: str, workspace_root: str = "") -> Path:
    """从 goal 解析落盘目录。

    优先级：
    1. goal 里显式写的路径（绑定了工作空间时**必须在根目录内**，否则拒绝）；
    2. 绑定了工作空间 → 根目录本身（不再往桌面/下载/文档丢）；
    3. 未绑定（默认空间）→ 关键词指定的已知文件夹，最后退回桌面。

    第 2 条是本轮修的缺陷：工作空间功能后加，但动手通道仍按「桌面是默认位置」的
    老假设落盘，导致绑定了课题目录却把文件写到桌面上——等于绕过路径围栏。
    """
    text = goal or ""
    root = str(workspace_root or "").strip()
    m = _EXPLICIT_WIN.search(text)
    if m:
        # 用户常写正斜杠（D:/xx）；Windows 上统一成反斜杠再交给 Path
        cand = Path(m.group(1).replace("/", "\\"))
        target = cand if (cand.suffix == "" or cand.is_dir()) else cand.parent
        return _within_workspace(target, root)
    if os.name != "nt":
        m = _EXPLICIT_POSIX.search(text)
        if m and not m.group(1).startswith("//"):
            cand = Path(m.group(1))
            target = cand if (cand.suffix == "" or cand.is_dir()) else cand.parent
            return _within_workspace(target, root)
    if root:
        # 绑定空间：不再按「下载/文档」关键词跳到用户主目录，一律落在课题目录内
        return Path(os.path.realpath(os.path.expanduser(root)))
    low = text.lower()
    if "下载" in low or "download" in low:
        return known_folder("downloads")
    if "文档文件夹" in low or "documents" in low or "我的文档" in low:
        return known_folder("documents")
    return known_folder("desktop")


_QUOTED = re.compile(r"[「“\"'《【]([^」”\"'》】]{1,60})[」”\"'》】]")
# 未加引号但带扩展名的文件名（如「新建 report.md 文档」）；排除路径片段
_BARE_FILE = re.compile(
    r"(?<![\w\\/])([^\s\\/，。；;,、\"'（）【】]{1,60}"
    r"\.(?:docx|doc|md|markdown|txt|py|xlsx|xls|csv|json))(?![\w])", re.I)


def _explicit_name(goal: str) -> str:
    """取用户显式指定的文件名。

    只有当引号里**确实是文件名**时才算数：
    - 带已知扩展名（「接口文档.docx」）；
    - 或者上下文在说「叫 / 名为 / 命名为」（新建一个文件夹叫「实验数据」）。
    否则「关于「SciAgent 平台」的周报文档」会被误当成文件名 `SciAgent 平台.docx`，
    主题词反而丢了。
    """
    text = goal or ""
    naming = any(k in text for k in ("叫", "名为", "命名为", "取名为"))
    m = _QUOTED.search(text)
    if m:
        cand = m.group(1).strip()
        if Path(cand).suffix.lower().lstrip(".") in _KNOWN_FORMATS + _CODE_EXT:
            return cand
        if naming:
            return cand
        return ""
    m = _BARE_FILE.search(text)
    return m.group(1).strip() if m else ""


def detect_format(goal: str) -> str:
    """按目标里的后缀/关键词推断产物格式，默认 docx。"""
    low = (goal or "").lower()
    m = re.search(r"\.(docx|doc|xlsx|xls|csv|md|markdown|txt|py|json)\b", low)
    if m:
        ext = m.group(1)
        return {"doc": "docx", "xls": "xlsx", "markdown": "md"}.get(ext, ext)
    m = re.search(r"\.(" + "|".join(_CODE_EXT) + r")\b", low)
    if m:
        return m.group(1)
    if any(k in low for k in ("excel", "xlsx", "电子表格", "表格")):
        return "xlsx"
    if any(k in low for k in ("ppt", "幻灯片", "演示文稿")):
        return "pptx"
    if any(k in low for k in ("python 脚本", "程序", "脚本", "代码")) or ".py" in low:
        return "py"
    if any(k in low for k in ("markdown", ".md")):
        return "md"
    if any(k in low for k in ("txt", "纯文本")):
        return "txt"
    return "docx"


def is_blank_request(goal: str) -> bool:
    low = (goal or "").lower()
    return any(k in low for k in ("空文档", "空白文档", "空的文档", "blank", "empty"))


_NOISE_WORDS = (
    "在桌面上", "在下载文件夹", "在文档文件夹", "在桌面上", "到桌面", "在桌面",
    "下载文件夹", "文档文件夹", "桌面", "帮我", "请帮我", "请", "新建", "创建",
    "生成", "写一个", "写一份", "写个", "做一份", "做一个", "制作", "复制",
    "空文档", "空白文档", "空文件", "空的文档",
    "Word", "word", "WORD", "文档", "文件", "一个", "一份",
)


def _topic_from_goal(goal: str) -> str:
    """从目标里剥掉动作/位置/格式噪声，留下可作为文件名的主题词。"""
    s = goal or ""
    # 只取第一个短句：文件名不该带逗号后的补充说明
    s = re.split(r"[，。；：,;:]", s)[0]
    for w in sorted(_NOISE_WORDS, key=len, reverse=True):
        s = s.replace(w, "")
    s = re.sub(r"[\\/:*?\"<>|「」《》【】\r\n\t]", "", s)
    s = re.sub(r"\s+", "", s).strip("，。、；：,.的")
    return s[:30]


def build_filename(goal: str, fmt: str, title: str = "") -> str:
    """产物文件名：优先用户显式指定的名称，其次由主题词推导，最后才是通用默认名。"""
    name = _explicit_name(goal)
    stem = ""
    if name:
        p = Path(name)
        if p.suffix.lower().lstrip(".") in _KNOWN_FORMATS:
            return p.name if p.suffix else f"{p.name}.{fmt}"
        stem = p.name
    if not stem and title:
        stem = re.sub(r"[\\/:*?\"<>|\r\n]", "", title).strip()[:60]
    if not stem:
        stem = _topic_from_goal(goal)
    if not stem:
        default = {"docx": "新建文档", "xlsx": "新建表格", "md": "新建文档",
                   "txt": "新建文本", "py": "新建脚本", "csv": "新建表格",
                   "json": "新建数据"}
        stem = default.get(fmt, "新建文档")
    return f"{stem}.{fmt}"


def unique_path(directory: Path, filename: str, overwrite: bool = False) -> Path:
    """同名不覆盖，自动加 (1)(2)；只有用户明确要求覆盖时才替换。"""
    target = directory / filename
    if overwrite or not target.exists():
        return target
    stem, ext = os.path.splitext(filename)
    for i in range(1, 1000):
        cand = directory / f"{stem} ({i}){ext}"
        if not cand.exists():
            return cand
    raise RuntimeError(f"同一目录下同名文件过多：{filename}")


# ---------------------------------------------------------------- 内容生成

_CONTENT_PROMPT = (
    "你是通用办公助手。根据用户要求直接产出**文件正文**，不要解释你在做什么，"
    "不要输出「好的」「以下是」这类前后语，也不要用代码围栏包裹整篇内容。\n"
    "格式要求：markdown 风格，标题用 # 开头，条目用 - 开头。\n"
    "如果信息不足，就写通用且可直接使用的内容，不要反问用户。"
)

_CODE_PROMPT = (
    "你是编程助手。根据用户要求直接给出**完整可运行的代码**，只输出代码本身，"
    "不要解释，不要用代码围栏包裹。"
)


def _llm_available(llm: Any) -> bool:
    return bool(getattr(llm, "available", False))


# 整份文档/代码的生成比单次问答长得多（实测 20s/百字级），默认 60s 会稳定超时
ACTION_TIMEOUT_SECONDS = 180


def generate_content(llm: Any, goal: str, fmt: str,
                     material: str = "") -> tuple[str, bool, str]:
    """返回 `(content, llm_used, error)`。模型不可用时返回空内容 + 原因，绝不编造。

    `material` 是工具（含 MCP）读到的真实资料，会原样附在要求后面，
    并要求模型以此为准——这是「读桌面那个 csv 再分析」能落地的地方。
    """
    if fmt == "pptx":
        return "", False, "当前环境未安装 python-pptx，无法生成幻灯片"
    if not _llm_available(llm):
        return "", False, "模型未配置，未生成正文"
    client = llm
    if hasattr(llm, "with_timeout"):
        try:
            client = llm.with_timeout(ACTION_TIMEOUT_SECONDS)
        except Exception:
            client = llm
    prompt = _CODE_PROMPT if (fmt in _CODE_EXT or fmt == "json") else _CONTENT_PROMPT
    user = goal or "生成一份可直接使用的文档"
    if material:
        user = (f"{user}\n\n以下是工具读取到的真实资料，请严格以此为准，"
                f"资料里没有的事实不要编造：\n\n{material}")
    try:
        raw = client.chat([{"role": "system", "content": prompt},
                           {"role": "user", "content": user}],
                          max_tokens=2000, attempts=2) or ""
    except Exception as exc:
        return "", False, f"{type(exc).__name__}: {exc}"[:200]
    text = (raw or "").strip()
    # 模型偶尔仍会包一层围栏，这里剥掉
    text = re.sub(r"^```[a-zA-Z]*\s*\n?|\n?```$", "", text, flags=re.MULTILINE).strip()
    if not text:
        return "", False, "模型返回空内容"
    return text, True, ""


# ---------------------------------------------------------------- 落盘


def _add_rich_text(paragraph: Any, text: str) -> None:
    """把 `**粗体**` 还原成真正的加粗 run，而不是把星号原样写进 Word。"""
    for part in re.split(r"(\*\*[^*]+\*\*)", text):
        if not part:
            continue
        if len(part) > 4 and part.startswith("**") and part.endswith("**"):
            run = paragraph.add_run(part[2:-2])
            run.bold = True
        else:
            paragraph.add_run(part.replace("`", ""))


def _table_cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_table_sep(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells)


def _add_table(doc: Any, rows: list[list[str]]) -> None:
    if not rows:
        return
    header = rows[0]
    body = [r for r in rows[1:] if r]
    table = doc.add_table(rows=1 + len(body), cols=max(1, len(header)))
    try:
        table.style = "Table Grid"
    except Exception:
        pass
    for i, cell in enumerate(header):
        if i < len(table.columns):
            table.cell(0, i).text = cell.replace("**", "")
    for r, row in enumerate(body, start=1):
        for i, cell in enumerate(row[:len(table.columns)]):
            table.cell(r, i).text = cell.replace("**", "")
    doc.add_paragraph()


def _write_docx(path: Path, markdown: str) -> None:
    """把 markdown 风格正文写成真实 .docx（标题/列表/粗体/表格按层级还原）。"""
    from docx import Document  # 打包时属于可选依赖，缺失由调用方接住

    doc = Document()
    table_buf: list[list[str]] = []

    def flush_table() -> None:
        nonlocal table_buf
        if table_buf:
            _add_table(doc, table_buf)
            table_buf = []

    for raw in (markdown or "").splitlines():
        s = raw.strip()
        if s.startswith("|") and s.count("|") >= 2:
            cells = _table_cells(s)
            if not _is_table_sep(cells):
                table_buf.append(cells)
            continue
        flush_table()
        if not s:
            continue
        if s.startswith("#"):
            level = min(4, len(s) - len(s.lstrip("#")))
            doc.add_heading(s.lstrip("#").replace("*", "").strip(), level=max(1, level))
            continue
        if s.startswith(("- ", "* ", "• ")):
            _add_rich_text(doc.add_paragraph(style="List Bullet"), s[2:].strip())
            continue
        if re.match(r"^\d+[.、)]\s*", s):
            _add_rich_text(doc.add_paragraph(style="List Number"),
                           re.sub(r"^\d+[.、)]\s*", "", s))
            continue
        _add_rich_text(doc.add_paragraph(), s)
    flush_table()
    doc.save(str(path))


def _write_xlsx(path: Path, content: str) -> None:
    from openpyxl import Workbook  # 可选依赖

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    rows = 0
    for raw in (content or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith(("- ", "* ")):
            cells = [c.strip() for c in re.split(r"[|,，、;；\t]", s[2:]) if c.strip()]
        else:
            cells = [c.strip() for c in re.split(r"[|,\t]|\s{2,}", s) if c.strip()]
        if cells:
            ws.append(cells)
            rows += 1
        if rows >= 2000:
            break
    if rows == 0:
        ws.append(["内容", "说明"])
        ws.append(["（模型未生成正文）", "该文件由通用任务通道创建"])
    wb.save(str(path))


def write_file(path: Path, content: str, fmt: str) -> None:
    """按格式落盘；docx/xlsx 走真实二进制写入，其余按 utf-8 文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "docx":
        _write_docx(path, content)
    elif fmt == "xlsx":
        _write_xlsx(path, content)
    else:
        payload = content or ""
        if fmt == "json":
            payload = payload.strip() or "{}"
        path.write_text(payload, encoding="utf-8")


# ---------------------------------------------------------------- 执行入口


@dataclass
class ActionOutcome:
    ok: bool
    kind: str = "write"
    path: str = ""
    filename: str = ""
    size_bytes: int = 0
    message: str = ""
    llm_used: bool = False
    category: str = ""

    def as_payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "action_kind": self.kind, "output_path": self.path,
            "filename": self.filename, "size_bytes": self.size_bytes,
            "message": self.message, "llm_used": self.llm_used,
            "category": self.category,
        }


def _check_dir(directory: Path) -> str:
    """返回空字符串表示可用，否则返回拒绝原因。"""
    try:
        resolved = directory.expanduser().resolve()
    except Exception:
        return f"路径无法解析：{directory}"
    if _is_system_dir(resolved):
        return f"拒绝写入系统目录：{resolved}"
    if resolved.exists() and not resolved.is_dir():
        return f"目标不是目录：{resolved}"
    if not resolved.exists():
        return f"目录不存在：{resolved}"
    return ""


def _copy_uploads(tenant_id: str, brief: dict, file_service: Any,
                  directory: Path) -> list[str]:
    """把随 run 上传的文件复制到目标目录（「复制一份文件」场景）。"""
    done: list[str] = []
    for fid in list(brief.get("file_ids") or []):
        info = file_service.get_file(tenant_id, fid) if file_service else None
        raw = file_service.get_file_content(tenant_id, fid) if file_service else None
        if not info or raw is None:
            continue
        name = os.path.basename(getattr(info, "filename", "") or f"{fid}.bin")
        dest = unique_path(directory, name)
        dest.write_bytes(raw)
        done.append(str(dest))
    return done


def run_action(*, goal: str, brief: dict, tenant_id: str = "", llm: Any = None,
               file_service: Any = None,
               emit: Callable[[str, str, dict, str | None], None] | None = None,
               run_id: str = "", category: str = "",
               material: str = "", workspace_root: str = "") -> ActionOutcome:
    """执行一次动手请求。返回结构可原样投影进事件与 state。"""
    def _emit(etype: str, node: str, payload: dict, key: str | None = None) -> None:
        if emit is not None:
            try:
                emit(etype, "a9.action", payload, key)
            except Exception:
                pass

    try:
        directory = resolve_target_dir(goal, workspace_root)
    except ActionPathError as exc:
        # 越界不是「悄悄换个位置」，而是明确告诉用户没写、为什么
        _emit("node.finished", "a9.action",
              {"title": "执行操作", "summary": str(exc), "ok": False},
              f"a9:{run_id}:action:reject")
        return ActionOutcome(ok=False, message=str(exc), category=category)
    if category:
        brief = {**brief, "category": category}
    why = _check_dir(directory)
    if why:
        _emit("node.finished", "a9.action",
              {"title": "执行操作", "summary": why, "ok": False}, f"a9:{run_id}:action:fail")
        return ActionOutcome(ok=False, message=why, category=category)

    _emit("node.started", "a9.action", {
        "title": "执行操作", "target_dir": str(directory),
        "goal": goal[:200],
    }, f"a9:{run_id}:action:start")

    # 1) 新建目录
    low = (goal or "").lower()
    if ("文件夹" in low or "目录" in low) and any(v in low for v in ("新建", "创建", "建立", "建个", "建一个")):
        name = _explicit_name(goal) or "新建文件夹"
        dest = unique_path(directory, name)
        dest.mkdir(parents=True, exist_ok=False)
        out = ActionOutcome(ok=True, kind="mkdir", path=str(dest), filename=dest.name,
                            message=f"已创建文件夹：{dest}", category=category)
        _emit("node.finished", "a9.action",
              {"title": "执行操作", "summary": out.message, "ok": True},
              f"a9:{run_id}:action:done")
        return out

    # 2) 复制上传文件
    if any(v in low for v in ("复制", "拷贝")) and brief.get("file_ids"):
        copied = _copy_uploads(tenant_id, brief, file_service, directory)
        if copied:
            out = ActionOutcome(ok=True, kind="copy", path=copied[0],
                                filename=os.path.basename(copied[0]),
                                size_bytes=os.path.getsize(copied[0]),
                                message=f"已复制 {len(copied)} 个文件到 {directory}",
                                category=category)
            _emit("node.finished", "a9.action",
                  {"title": "执行操作", "summary": out.message, "ok": True},
                  f"a9:{run_id}:action:done")
            return out
        # 复制失败不硬失败，继续走「生成新文件」路径

    # 3) 生成文件
    # 先把「已存在的源文件路径」从目标里摘掉：否则「分析 data.csv 生成报告文档」
    # 会被源文件的 .csv 后缀带偏，产物变成 csv 而不是文档。
    clean_goal = goal
    source_paths: list[str] = []
    try:
        from .tools import extract_paths
        source_paths = sorted(extract_paths(goal), key=len, reverse=True)
        # 长的先替换：文件路径通常包含目录路径，先替短的会把它截断
        for p in source_paths:
            clean_goal = clean_goal.replace(p, " ")
    except Exception:
        clean_goal = goal
    fmt = detect_format(clean_goal)
    if category == CATEGORY_CODE and fmt not in _CODE_EXT and fmt != "json":
        fmt = "py"           # 用户选了「代码开发」，但话里没点明语言 → 默认 Python
    # 带了源文件时，用「源文件名-分析报告」当默认名，比「分析的数据并报告」清楚
    title = ""
    if source_paths and any(k in clean_goal for k in ("报告", "分析", "总结")):
        title = f"{os.path.splitext(os.path.basename(source_paths[0]))[0]}-分析报告"
    filename = build_filename(clean_goal, fmt, title=title)
    overwrite = any(v in low for v in ("覆盖", "替换"))
    dest = unique_path(directory, filename, overwrite=overwrite)

    if is_blank_request(goal):
        content, used, err = "", False, ""
    else:
        content, used, err = generate_content(llm, goal, fmt, material=material)

    try:
        if fmt == "docx" or fmt == "xlsx":
            write_file(dest, content, fmt)
        else:
            write_file(dest, content, fmt)
    except ImportError as exc:
        out = ActionOutcome(ok=False, kind="write",
                            message=f"缺少生成 {fmt} 的依赖库：{exc}")
        _emit("node.finished", "a9.action",
              {"title": "执行操作", "summary": out.message, "ok": False},
              f"a9:{run_id}:action:fail")
        return out
    except Exception as exc:
        out = ActionOutcome(ok=False, kind="write",
                            message=f"写文件失败：{type(exc).__name__}: {exc}"[:200])
        _emit("node.finished", "a9.action",
              {"title": "执行操作", "summary": out.message, "ok": False},
              f"a9:{run_id}:action:fail")
        return out

    size = dest.stat().st_size
    if is_blank_request(goal) or used:
        msg = f"已创建：{dest}"
    else:
        msg = f"已创建文件（{err or '正文未生成'}）：{dest}"
    out = ActionOutcome(ok=True, kind="write", path=str(dest), filename=dest.name,
                        size_bytes=size, message=msg, llm_used=used, category=category)
    _emit("node.finished", "a9.action",
          {"title": "执行操作", "summary": msg, "ok": True, "chars": len(content)},
          f"a9:{run_id}:action:done")
    return out


def reveal_in_folder(path: str) -> bool:
    """在系统文件管理器中定位文件；仅用于本机桌面端，失败返回 False。"""
    p = Path(path)
    if not p.exists():
        return False
    try:
        if os.name == "nt":
            import subprocess
            subprocess.run(["explorer", "/select,", str(p)], check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        if os.uname().sysname == "Darwin":       # pragma: no cover - 非 Windows
            import subprocess
            subprocess.run(["open", "-R", str(p)], check=False)
            return True
        import subprocess                          # pragma: no cover - Linux
        subprocess.run(["xdg-open", str(p.parent)], check=False)
        return True
    except Exception:
        return False


__all__ = [
    "ActionOutcome", "classify_intent", "resolve_target_dir", "detect_format",
    "build_filename", "unique_path", "run_action", "reveal_in_folder",
    "known_folder", "is_blank_request", "generate_content", "write_file",
]
