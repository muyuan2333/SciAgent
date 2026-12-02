"""语义校验真机验证：用真实模型 + 真实正文，检查判定是否可信。

不看「接口有没有返回」，只看三件事：
1. 走的是 llm_entailment（真语义判定），basis=fulltext（依据来自正文而非自述）；
2. 原文支持的论断 → supported，且 quote 能在原文里核验到；
3. 原文没有的论断 → 不能判 supported；与原文矛盾的 → contradicted/unsupported。

用法：python _smoke_verify/verify_semantic.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SCILOOP_ENV", "ci")

from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.nodes import verify  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.services.llm import LLMClient, load_settings  # noqa: E402

FULLTEXT = (
    "摘要\n本研究考察钙钛矿薄膜在不同湿度条件下的长期稳定性。\n\n"
    "实验方法\n样品分为封装与未封装两组，各 12 片。测试条件为 85% 相对湿度、"
    "85 摄氏度，持续 1000 小时，每 100 小时测量一次光电转换效率。\n\n"
    "结果\n未封装样品的平均效率在 200 小时后衰减至初始值的 43%，"
    "500 小时后降至 8% 以下。封装样品在同等条件下 1000 小时后"
    "仍保持初始效率的 81%，衰减主要发生在前 150 小时。\n\n"
    "结论\n封装显著延缓了湿度诱导的降解，但并未完全阻止界面处的离子迁移。\n\n"
    "局限\n本研究未开展户外长期老化测试，样本量有限，未评估不同封装材料的影响。"
)


def build_ctx(tmpdir: str, client) -> RunContext:
    db = SqliteDatabase(os.path.join(tmpdir, "sem.sqlite3"))
    initialize_all(db)
    bus = EventBus(db)
    ctx = RunContext(run_id="run_sem", tenant_id="t-sem", goal="钙钛矿薄膜湿度稳定性",
                     db=db, bus=bus, llm=client)
    ctx.emit = lambda et, node, payload, key=None: bus.append(
        "run_sem", et, node, payload, tenant_id="t-sem", event_key=key)
    ctx.audit = AuditLog(db, bus=bus)
    ctx.evidence = [{"title": "Humidity stability of perovskite films",
                     "doi": "10.9999/demo.2026.001",
                     "abstract": "封装样品在 85/85 条件下 1000 小时后保持 81% 效率。",
                     "fulltext": FULLTEXT}]
    ctx.claims = [
        # c1：正文明确支持
        {"claim_id": "c1", "evidence_index": 0,
         "claim": "封装样品在 85/85 条件下 1000 小时后仍保持初始效率的 81%",
         "support": "正文结果段", "ref_title": "Humidity stability of perovskite films",
         "ref_doi": "10.9999/demo.2026.001"},
        # c2：正文完全没有的样本量数字
        {"claim_id": "c2", "evidence_index": 0,
         "claim": "该研究纳入了 1280 名受试者并随访五年",
         "support": "无", "ref_title": "Humidity stability of perovskite films",
         "ref_doi": "10.9999/demo.2026.001"},
        # c3：与正文数字矛盾
        {"claim_id": "c3", "evidence_index": 0,
         "claim": "未封装样品在 1000 小时后效率仍保持在 91% 以上",
         "support": "无", "ref_title": "Humidity stability of perovskite films",
         "ref_doi": "10.9999/demo.2026.001"},
    ]
    return ctx


def main() -> None:
    settings = load_settings()
    base = LLMClient.from_settings(settings)
    if base is None:
        print("SKIP: 未配置模型（需要 base_url / api_key / model）")
        return
    client = base.with_timeout(240)
    print(f"model: {client.model} @ {client.base_url}")

    tmpdir = tempfile.mkdtemp(prefix="sem_verify_")
    ctx = build_ctx(tmpdir, client)
    result = verify(None, ctx)

    print("\n--- summary ---")
    print(result.summary)
    print("\n--- verdicts ---")
    ok = True
    for cid in ("c1", "c2", "c3"):
        v = ctx.claim_verdicts.get(cid, {})
        print(f"{cid}: verdict={v.get('verdict')!r} basis={v.get('basis')!r} "
              f"mode={v.get('mode')!r} quote_verified={v.get('quote_verified')} "
              f"downgraded={v.get('downgraded')}")
        print(f"     quote: {str(v.get('quote'))[:80]!r}")
        print(f"     reason: {str(v.get('reason'))[:120]}")

    v1, v2, v3 = (ctx.claim_verdicts.get(c) or {} for c in ("c1", "c2", "c3"))
    if v1.get("mode") != "llm_entailment":
        print("FAIL: 没有走语义校验（mode != llm_entailment）")
        ok = False
    if v1.get("basis") != "fulltext":
        print("FAIL: 依据不是正文（basis != fulltext）")
        ok = False
    if v1.get("verdict") != "supported":
        print(f"FAIL: 正文支持的论断被判成 {v1.get('verdict')}")
        ok = False
    if not v1.get("quote_verified"):
        print("FAIL: supported 没有可核验的原文引文")
        ok = False
    for cid, v in (("c2", v2), ("c3", v3)):
        if v.get("verdict") == "supported":
            print(f"FAIL: {cid} 原文没有支持却判成 supported")
            ok = False

    print("\nSEMANTIC_VERIFY=" + ("PASS" if ok else "FAIL"))
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
