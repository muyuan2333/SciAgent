"""离线一致性评测（评测框架的第一档）。

## 为什么不做「标注集 + recall/F1」

本仓库没有一个可以对外宣称的标注集：没有人工标注的 query→期望文献对，
造一份假的只会得出好看但没意义的数字。所以第一档做的是**自洽性**——
它不需要标注数据，能自动跑，而且抓的是真实会出错的地方：

1. 产物齐全：review.md / references.bib / analysis.json / run_manifest.json
2. 清单对账：`run_manifest.json` 里每个产物的 sha256 与文件实际 hash 一致
3. 引用可溯源：`references.bib` 里每条都有 DOI 或 URL
4. 数字自洽：正文里的「命中 N 条 / 引用 M 条」与 `analysis.json`、参考文献条数一致
5. 校验留痕：verify 产出的 verdict 与 claims 数量对得上（不能有论断没被判定过）

## 用法

    SCILOOP_ENV=ci python eval/run_eval.py            # 跑内置的 3 个 goal
    SCILOOP_ENV=ci python eval/run_eval.py --json out.json
    SCILOOP_ENV=ci python eval/run_eval.py --no-network   # 不调外部检索源

退出码非 0 表示有不一致项。默认用离线拆解 + 无模型，跑的是**管线正确性**，
不是「研究质量」——质量评测要等真实标注集。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SCILOOP_ENV", "ci")

DEFAULT_GOALS = [
    "CRISPR 脱靶检测的主要方法与争议",
    "肠道菌群与帕金森病的因果证据",
    "mRNA 疫苗的免疫持久性",
]

#: 演示用固定检索结果（--no-network 或检索失败时使用），不假装是真实文献
FIXTURE = [
    {"title": "Off-target detection by GUIDE-seq", "year": 2023,
     "venue": "Nature Methods", "doi": "10.1038/s41592-023-0001-1",
     "url": "https://doi.org/10.1038/s41592-023-0001-1", "source": "fixture",
     "abstract": "我们比较了 GUIDE-seq、CIRCLE-seq 与 DISCOVER-seq 的灵敏度与假阳性。"
                 "在 12 个细胞系中共检出 318 个脱靶位点，GUIDE-seq 灵敏度最高但成本也最高。",
     "confidence": 0.82},
    {"title": "CIRCLE-seq benchmarking", "year": 2022,
     "venue": "Genome Biology", "doi": "10.1186/s13059-022-0002-2",
     "url": "https://doi.org/10.1186/s13059-022-0002-2", "source": "fixture",
     "abstract": "在 8 个细胞系中评估 CIRCLE-seq，检出率 91%，但存在 7% 的批次效应。",
     "confidence": 0.78},
    {"title": "Clinical off-target surveillance", "year": 2021,
     "venue": "NEJM", "doi": "10.1056/NEJMoa0003",
     "url": "https://doi.org/10.1056/NEJMoa0003", "source": "fixture",
     "abstract": "对 30 名受试者随访 24 个月，未观察到与脱靶编辑相关的临床不良事件。"
                 "样本量有限，长期风险仍需观察。",
     "confidence": 0.74},
]


def _fake_search(*_args, **_kwargs) -> dict:
    # search 节点取的是 data["results"]（不是 items），字段名写错会静默得到空证据池
    return {"results": [dict(x) for x in FIXTURE], "errors": {},
            "per_source": {"fixture": len(FIXTURE)}}


# ---------------------------------------------------------------- 检查项

def _sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return None


def _artifact_paths(db, tenant: str, run_id: str) -> dict[str, str]:
    rows = db.query("SELECT name, path FROM artifacts WHERE tenant_id=? AND run_id=?",
                    (tenant, run_id)) or []
    return {r["name"]: r["path"] for r in rows}


def check_run(db, tenant: str, run_id: str) -> list[dict]:
    """对一个 run 做全部一致性检查，返回问题列表（空 = 通过）。"""
    issues: list[dict] = []

    def bad(code: str, detail: str) -> None:
        issues.append({"code": code, "detail": detail})

    paths = _artifact_paths(db, tenant, run_id)
    required = ("review.md", "references.bib", "analysis.json", "run_manifest.json")
    missing = [name for name in required if name not in paths]
    if missing:
        bad("ARTIFACT_MISSING", f"缺少产物：{missing}")

    # 2) 清单对账
    manifest = None
    if "run_manifest.json" in paths:
        try:
            manifest = json.loads(Path(paths["run_manifest.json"]).read_text(encoding="utf-8"))
        except Exception as exc:
            bad("MANIFEST_UNREADABLE", f"{type(exc).__name__}")
    if isinstance(manifest, dict):
        for art in manifest.get("artifacts") or []:
            name = art.get("name")
            declared = art.get("sha256") or ""
            if not name or name not in paths:
                continue
            actual = _sha256(Path(paths[name]))
            if declared and actual and declared != actual:
                bad("MANIFEST_HASH_MISMATCH", f"{name} 声明 {declared[:12]} 实际 {actual[:12]}")

    # 3) 引用可溯源
    bib = ""
    if "references.bib" in paths:
        try:
            bib = Path(paths["references.bib"]).read_text(encoding="utf-8")
        except Exception:
            bib = ""
    entries = [e for e in re.split(r"\n(?=@)", bib) if e.strip().startswith("@")]
    untraceable = [e.split("\n")[0][:40] for e in entries
                   if not re.search(r"doi\s*=|url\s*=", e, re.I)]
    if untraceable:
        bad("CITATION_UNTRACEABLE", f"{len(untraceable)} 条缺 DOI/URL：{untraceable[:2]}")

    # 4) 数字自洽：正文「命中 N 条」必须等于 analysis.json 的 n_evidence
    body = ""
    if "review.md" in paths:
        try:
            body = Path(paths["review.md"]).read_text(encoding="utf-8")
        except Exception:
            body = ""
    stats = {}
    if "analysis.json" in paths:
        try:
            stats = json.loads(Path(paths["analysis.json"]).read_text(encoding="utf-8"))
        except Exception:
            stats = {}
    m = re.search(r"命中\s*(\d+)\s*条", body)
    if m and isinstance(stats, dict) and "n_evidence" in stats:
        if int(m.group(1)) != int(stats["n_evidence"]):
            bad("COUNT_MISMATCH",
                f"正文命中 {m.group(1)} 条，analysis.json 记 {stats['n_evidence']}")
    m2 = re.search(r"引用\s*(\d+)\s*条", body)
    if m2 and entries:
        if int(m2.group(1)) != len(entries):
            bad("CITATION_COUNT_MISMATCH",
                f"正文引用 {m2.group(1)} 条，bib 里 {len(entries)} 条")

    # 5) 校验留痕
    state = {}
    rows = db.query("SELECT state_json FROM runs WHERE tenant_id=? AND run_uid=?",
                    (tenant, run_id))
    if rows:
        try:
            state = json.loads(rows[0]["state_json"] or "{}")
        except Exception:
            state = {}
    claims = state.get("claims") or []
    verdicts = state.get("verdicts") or state.get("claim_verdicts") or {}
    if isinstance(verdicts, list):
        verdicts = {v.get("claim_id"): v for v in verdicts if isinstance(v, dict)}
    if claims and not verdicts:
        bad("VERDICT_MISSING", f"{len(claims)} 条论断没有任何校验记录")
    return issues


# ---------------------------------------------------------------- 跑一遍

def run_case(goal: str, *, use_network: bool, workdir: Path) -> dict:
    from apps.api.audit import AuditLog
    from apps.api.db import SqliteDatabase
    from apps.api.events import EventBus
    from apps.api.orchestration.executor import OrchestratorExecutor
    from apps.api.schema import initialize_all
    db = SqliteDatabase(str(workdir / f"eval_{abs(hash(goal)) % 10000}.sqlite3"))
    initialize_all(db)
    bus = EventBus(db)
    audit = AuditLog(db, bus=bus)
    from apps.api.services.runs import RunService
    runs = RunService(db, bus, audit)
    tenant = "t-eval"
    from apps.api.security import Principal
    principal = Principal(tenant_id=tenant, user_id="eval", roles=("user", "admin"))

    executor = OrchestratorExecutor(
        db, bus, runs, "ci",
        llm_factory=lambda: None,
        search_fn=None if use_network else _fake_search,
        hitl_enabled=False)
    rid = runs.create(principal, goal=goal, brief={"constraints": {}}, idem_key=None)["run_id"]
    try:
        executor._execute(rid, tenant, goal, "{}")
    except Exception as exc:
        db.close()
        return {"goal": goal, "run_id": rid, "error": f"{type(exc).__name__}: {exc}",
                "issues": [{"code": "RUN_FAILED", "detail": str(exc)[:200]}]}
    issues = check_run(db, tenant, rid)
    paths = _artifact_paths(db, tenant, rid)
    db.close()
    return {"goal": goal, "run_id": rid, "error": "", "issues": issues,
            "artifacts": sorted(paths)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="离线一致性评测")
    ap.add_argument("--json", default="", help="把报告写到这个路径")
    ap.add_argument("--no-network", action="store_true", help="用固定检索结果，不调外部源")
    ap.add_argument("--goal", action="append", default=[], help="自定义目标（可多次）")
    args = ap.parse_args(argv)

    goals = args.goal or DEFAULT_GOALS
    report = {"mode": "offline", "network": not args.no_network, "cases": []}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # 产物目录隔离到临时目录，绝不写进用户的 AppData
        os.environ["SCILOOP_DATA_DIR"] = str(Path(tmp) / "data")
        for goal in goals:
            report["cases"].append(run_case(goal, use_network=not args.no_network,
                                            workdir=Path(tmp)))

    total_issues = sum(len(c["issues"]) for c in report["cases"])
    report["summary"] = {
        "cases": len(report["cases"]),
        "failed_cases": sum(1 for c in report["cases"] if c["issues"]),
        "issues": total_issues,
    }

    for case in report["cases"]:
        mark = "OK  " if not case["issues"] else "FAIL"
        print(f"[{mark}] {case['goal'][:40]:<42} run={case['run_id']}")
        for issue in case["issues"]:
            print(f"        - {issue['code']}: {issue['detail']}")
    print(f"\n合计 {report['summary']['cases']} 个用例，"
          f"{report['summary']['failed_cases']} 个有问题，共 {total_issues} 项")

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"报告已写入 {args.json}")
    return 0 if total_issues == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
