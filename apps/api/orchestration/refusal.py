"""开跑前的两道闸：问题是否可执行、拆解结果是否可信。

设计取向（本轮明确要求）：
**不做静默兜底**。以前拆解失败会回落到「离线模板 8 个任务」，用户看到的是一份
看似正常、实则与问题无关的综述；问题问得不好也一样，系统硬跑一遍再给一句
「证据不足」。这两种都在浪费用户时间，而且掩盖了真实原因。

现在改成：**拒绝执行 + 说清为什么 + 给出可照抄的改写示例**。
拒绝是显式的（`run.error` + `status=failed/stage=refused`），不是悄悄换个模板继续。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MIN_GOAL_CHARS = 6
MAX_GOAL_CHARS = 2000

#: 纯寒暄/试探，没有任何研究对象
_CHITCHAT = re.compile(
    r"^(你好|hello|hi|嗨|在吗|在么|测试|test|谢谢|多谢|感谢|早上好|晚上好|"
    r"你是谁|你能做什么|help|帮助)[\s。.!！?？~～]*$",
    re.I,
)

#: 只有动作、没有对象（「帮我查一下」「整理下」）
_BARE_VERB = re.compile(
    r"^(请|麻烦|帮我|帮忙)?\s*(帮我|帮忙)?\s*"
    r"(查一下|查查|搜一下|整理一下|整理下|总结一下|总结下|看看|看一下|"
    r"写点东西|写一下|分析一下|分析下|弄一下|搞一下)"
    r"[\s。.!！?？~～]*$"
)

#: 建议里给的句式模板与示例，直接可抄
_SUGGEST_TEMPLATE = (
    "把问题写成「研究对象 + 方法/指标 + 你要的证据类型」，例如：\n"
    "· 研究型：「比较 CRISPR 脱靶检测中 GUIDE-seq 与 CIRCLE-seq 的灵敏度与假阳性率，"
    "给出近五年的对比证据」\n"
    "· 综述型：「梳理钙钛矿电池封装材料在湿热老化下的失效机制，按证据等级归类」\n"
    "· 动手型（不是研究）：「在 D:\\lab 下新建一份本周进展周报」"
)


@dataclass(frozen=True)
class Refusal:
    """一次拒绝：原因 + 怎么办。两者都必须能直接显示给用户。"""

    reason: str
    suggestion: str = _SUGGEST_TEMPLATE
    stage: str = "preflight"
    detail: str = ""

    def message(self) -> str:
        text = f"{self.reason}\n\n{self.suggestion}"
        if self.detail:
            text += f"\n\n（诊断：{self.detail}）"
        return text


class OrchestrationRefused(RuntimeError):
    """编排拒绝执行。由 executor 捕获后转成 run.error + failed，不再往下跑。"""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.reason)
        self.refusal = refusal


def check_goal(goal: str) -> Refusal | None:
    """跑之前先看问题本身值不值得跑。返回 None 表示可以继续。

    只拦「明显跑不出东西」的情况，不做语义好坏的主观判断：
    太短、纯寒暄、只有动词没对象、超长。
    """
    text = (goal or "").strip()
    if not text:
        return Refusal(reason="问题是空的，没有可以研究的对象。")

    if _CHITCHAT.match(text):
        return Refusal(
            reason="这句话不是研究任务，更像是打招呼或试探。"
                   "系统需要的是一个具体问题，而不是寒暄——直接抛问题就行，不用先打招呼。",
            suggestion=("例如：「阿尔茨海默病血液标志物 p-tau217 的诊断准确性有哪些证据？」\n\n"
                        + _SUGGEST_TEMPLATE),
        )

    if _BARE_VERB.match(text):
        return Refusal(
            reason="只说了要做什么动作，没说对什么对象做。我不知道该检索什么。",
            suggestion=_SUGGEST_TEMPLATE,
        )

    body = re.sub(r"[\s。.!！?？~～,，、]", "", text)
    if len(body) < MIN_GOAL_CHARS:
        return Refusal(
            reason=f"问题太短（{len(body)} 个字），信息不足以确定研究对象和范围。",
            suggestion=_SUGGEST_TEMPLATE,
        )

    if len(text) > MAX_GOAL_CHARS:
        return Refusal(
            reason=f"问题过长（{len(text)} 字），一次跑不完，而且检索式会被稀释。",
            suggestion="拆成几轮问：先问清对象与范围，再针对每一小块追问。"
                       "例如先问「X 的检测方法有哪几类」，再逐个问「A 类的证据强度如何」。",
        )

    return None


def check_decomposition(mode: str, error: str, model_configured: bool,
                        forced_offline: bool) -> Refusal | None:
    """拆解环节的闸：模型在但拆不出来 → 拒绝，而不是套模板硬跑。

    只有「压根没配模型」这一种情况仍走离线模板（CI、离线演示需要），
    并且会在事件里标明「内置演示模板」，不假装是真实拆解。
    """
    if mode != "offline" or not model_configured or forced_offline:
        return None
    return Refusal(
        reason="模型没能把这个问题拆成可执行的任务，本轮不执行——"
               "此时若套用内置模板，会跑出一份和你的问题无关的综述，反而更误导。",
        suggestion=(
            "建议二选一：\n"
            "1) 把问题写得更具体（见下例），重新提问；\n"
            "2) 检查模型配置：设置里点「测试连接」，若是重推理模型请开启"
            "「关闭思维链」（否则输出会被思考过程吃掉，只剩空结果）。"
        ),
        stage="decompose",
        detail=(error or "模型输出无法解析为合法任务 JSON")[:200],
    )
