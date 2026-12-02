"""run 复现清单（run_manifest.json）。

一次 run 到底是怎么跑出来的，光看产物看不出来。这份清单把「能用来复现的最小信息集」
落到产物目录里并登记成产物：

* 目标 / 约束 / brief（输入）
* 模板名与拆解模式（offline 模板还是模型拆解）
* 模型标识（base_url 主机名 + model，**不含 api_key**）
* 产物的 sha256 与大小
* 事件条数（判断是否有事件丢失）
* 起止时间

刻意**不写**的东西：用户 api_key、原始 prompt 全文（可能很长且含敏感内容）、
证据池正文。要复现的是「同一输入 + 同一模板 + 同一模型」这个组合，不是把用户数据再存一遍。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MANIFEST_NAME = "run_manifest.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _jload(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _model_identity() -> dict:
    """模型标识只留主机名与模型名，绝不把 key 写进产物。"""
    try:
        from .llm import load_settings
        llm = (load_settings() or {}).get("llm") or {}
    except Exception:
        return {"configured": False}
    base = str(llm.get("base_url") or "")
    host = ""
    try:
        host = urlsplit(base).hostname or ""
    except Exception:
        host = ""
    return {
        "configured": bool(base and llm.get("api_key") and llm.get("model")),
        "provider_host": host,
        "model": str(llm.get("model") or ""),
        "temperature": llm.get("temperature"),
    }


def _sha256_of(path: str) -> str | None:
    try:
        target = Path(path)
        if not target.is_file():
            return None
        digest = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return None


def build_manifest(db: Any, tenant_id: str, run_id: str,
                   extra: dict[str, Any] | None = None) -> dict:
    """组装清单。只读库，不写文件。"""
    rows = db.query(
        "SELECT goal, status, stage, brief_json, state_json, created_at, updated_at "
        "FROM runs WHERE tenant_id=? AND run_uid=?", (tenant_id, run_id))
    if not rows:
        raise ValueError(f"run 不存在：{run_id}")
    run = dict(rows[0])
    state = _jload(run.get("state_json"), {})
    brief = _jload(run.get("brief_json"), {})

    artifacts = []
    for a in db.query(
            "SELECT name, path, sha256, size_bytes FROM artifacts "
            "WHERE tenant_id=? AND run_id=? ORDER BY id", (tenant_id, run_id)) or []:
        item = dict(a)
        digest = item.get("sha256") or _sha256_of(str(item.get("path") or ""))
        artifacts.append({
            "name": item.get("name"),
            "size_bytes": int(item.get("size_bytes") or 0),
            "sha256": digest or "",
        })

    try:
        events = int(db.scalar("SELECT COUNT(*) FROM run_events WHERE run_id=?", (run_id,)) or 0)
    except Exception:
        events = -1

    return {
        "manifest_version": 1,
        "run_id": run_id,
        "tenant_id": tenant_id,
        "generated_at": _now(),
        "goal": run.get("goal") or "",
        "status": run.get("status") or "",
        "stage": run.get("stage") or "",
        "brief": brief if isinstance(brief, dict) else {},
        "constraints": state.get("constraints") or {},
        "kb_ids": state.get("kb_ids") or [],
        "template": str((extra or {}).get("template") or brief.get("template") or ""),
        "decompose_mode": str((extra or {}).get("decompose_mode") or ""),
        "model": _model_identity(),
        "counts": {
            "evidence": len(state.get("evidence") or []),
            "citations": len(state.get("citations") or []),
            "claims": len(state.get("claims") or []),
            "verified": len(state.get("verified_claims") or []),
            "events": events,
            "artifacts": len(artifacts),
        },
        "artifacts": artifacts,
        "timing": {"created_at": run.get("created_at"),
                   "updated_at": run.get("updated_at")},
        "env": (extra or {}).get("env") or {},
    }


def write_manifest(db: Any, runs: Any, tenant_id: str, run_id: str,
                   extra: dict[str, Any] | None = None,
                   out_dir: Path | None = None) -> dict:
    """组装 + 落盘 + 登记成产物。返回清单本身（失败时带 error 字段，不抛）。"""
    try:
        manifest = build_manifest(db, tenant_id, run_id, extra)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        if out_dir is None:
            from .llm import artifacts_dir
            out_dir = artifacts_dir() / run_id
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / MANIFEST_NAME
        text = json.dumps(manifest, ensure_ascii=False, indent=2)
        target.write_text(text, encoding="utf-8")
        if runs is not None:
            runs.register_artifact(tenant_id, run_id, MANIFEST_NAME, str(target),
                                   len(text.encode("utf-8")))
        return {"ok": True, "path": str(target), "manifest": manifest}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "manifest": manifest}


__all__ = ["MANIFEST_NAME", "build_manifest", "write_manifest"]
