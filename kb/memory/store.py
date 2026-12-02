"""记忆存储：user / project / thread 三级命名空间 + TTL + 隐私脱敏 + 合规拦截。

=== 与真实 A7 的边界 ===
**字段集来源 `docs/contracts/memory.md` 为 A3 侧工作草案，非 A7 已签契约**；
真实 A7 的 `docs/contracts/retrieval.md` v1.0 是检索契约，未定义 `memory_items`。
本模块按草案列集实现存储 / TTL / 脱敏 / 受限库过滤，待真实 A7 会签后冻结。
本文件仅追加实现所需的主键 id 与索引（schema.py 已列全字段）。

=== 合规红线 5 ===
- 涉及人类受试/田野数据（判定：consent_status != not_required，或 value 里
  出现 subject/interview/field/consent/ethics 相关键）且
  (ethics_approval_id 为空 或 consent_status ∈ {partial, missing})
  -> 强制 restricted=1，调用方不可覆盖（put 无 restricted 入参）。
- restricted=1：get 返回 None、list_namespace 不列出、iter_for_context 不返回，
  任何注入上下文/导出的出口一律过滤。
- 拦截留痕：构造可注入 audit(tenant_id, action, actor, target_type, target_id, reason)；
  受限命中回调 action="memory.restricted_blocked"；未注入则静默过滤不报错。

=== TTL / 查重（A7 S3）===
- expires_at 可空：thread 级默认短 TTL，user / project 级默认 NULL 不过期。
- 同 (tenant,namespace,ns_id,key)：content_hash 相同 -> 幂等返回既有（不更新 updated_at）；
  content_hash 不同 -> ValueError("content conflict")，禁止静默覆盖。
- supersede：旧条改派生 key 并置 status=superseded（留痕），原 key 写入新条。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

NAMESPACES = ("user", "project", "thread")
SENSITIVITY_LEVELS = ("public", "internal", "sensitive")
MEMORY_TYPES = ("preference", "constraint", "rejected", "finding")
STATUSES = ("candidate", "verified", "rejected", "superseded")
CONSENT_STATUSES = ("not_required", "obtained", "partial", "missing", "waived")

# thread 级默认短 TTL（user / project 级默认 NULL 不过期）
DEFAULT_THREAD_TTL_SECONDS = 86400

# 命中即脱敏的敏感键名（保留键名，值替换为 ***REDACTED***）。
# 除原有隐私项外，补充 A7 科研场景项：受试者标识、访谈、地理坐标、姓名类。
# 取舍：不加裸 "name"（通用字段名，误伤大），改用 full_name / real_name /
# person_name / respondent_name / subject_name 等明确「人」的键。
REDACT_KEYS = frozenset(
    {
        # 通用隐私
        "email", "phone", "mobile", "phone_number", "id_card", "id_number",
        "api_key", "secret", "token", "password", "credential", "private_key",
        "ssn", "address", "dob", "birth_date",
        # 受试者 / 伦理 / 田野
        "consent_no", "ethics_approval_no", "subject_name", "subject_id",
        "subject_no", "interviewee", "interviewee_name", "interview_id",
        "respondent", "respondent_id", "respondent_name", "participant_id",
        "participant_name", "patient_id", "patient_name", "internal_id",
        "site_coordinate", "geo_lat", "geo_lon", "latitude", "longitude",
        "gps", "coordinates",
        # 姓名类
        "full_name", "real_name", "person_name",
    }
)

_HUMAN_HINTS = (
    "subject", "interview", "field", "consent", "ethics",
    "participant", "patient", "human", "clinical", "trial",
    "respondent", "田野", "受试", "访谈",
)


# ---------------------------------------------------------------------------
# 时间：统一按 UTC 解析比较，避免 SQL 字符串字典序在不同 ISO 格式下误判
# ---------------------------------------------------------------------------
def _parse_iso(s: Any) -> datetime:
    t = str(s).strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    dt = datetime.fromisoformat(t)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _add_seconds(iso_str: str, seconds: Any) -> str:
    dt = _parse_iso(iso_str) + timedelta(seconds=float(seconds))
    return dt.isoformat(timespec="milliseconds")


def _is_expired(expires_at: Any, now_iso: str) -> bool:
    if expires_at is None or expires_at == "":
        return False
    return _parse_iso(expires_at) <= _parse_iso(now_iso)


# ---------------------------------------------------------------------------
# 规范化 JSON / 内容哈希（A7 S3 查重依据）
# ---------------------------------------------------------------------------
def _canonical_json(value: dict) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _content_hash(value: dict) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 脱敏：递归深拷贝，键名命中 REDACT_KEYS 的值替换为 ***REDACTED***，保留键名
# 规则：多词敏感键（含 _，如 api_key / site_coordinate / subject_name）
#       采用子串命中；单词敏感键采用「按非字母数字切分后的 token 精确命中」，
#       避免把 secretary 之类误判为 secret。写入前 scrub，读取时 redact。
# ---------------------------------------------------------------------------
def _should_redact(key: Any) -> bool:
    kl = str(key).lower().strip()
    parts = set(t for t in re.split(r"[^a-z0-9]+", kl) if t)
    for rk in REDACT_KEYS:
        if "_" in rk:
            if rk in kl:
                return True
        elif rk in parts:
            return True
    return False


def _walk(v: Any) -> Any:
    if isinstance(v, dict):
        out = {}
        for k, val in v.items():
            if _should_redact(k):
                out[k] = "***REDACTED***"
            else:
                out[k] = _walk(val)
        return out
    if isinstance(v, list):
        return [_walk(x) for x in v]
    if isinstance(v, tuple):
        return tuple(_walk(x) for x in v)
    return v


def scrub(value: dict) -> dict:
    """写入前调用：返回深拷贝，敏感键值替换为 ***REDACTED***，不修改入参。"""
    return _walk(value)


def redact(value: dict) -> dict:
    """读取时对 sensitive 项调用：规则同 scrub，返回脱敏后的深拷贝。"""
    return _walk(value)


def _jloads(s: Any, default: Any) -> Any:
    if not isinstance(s, str):
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


# ---------------------------------------------------------------------------
# 合规判定
# ---------------------------------------------------------------------------
def _is_human_related(consent_status: str, value: dict) -> bool:
    """是否涉及人类受试 / 田野数据。"""
    if consent_status != "not_required":
        return True
    blob = " ".join(str(k).lower() for k in value.keys())
    return any(h in blob for h in _HUMAN_HINTS)


def _must_restrict(
    value: dict, ethics_approval_id: str | None, consent_status: str
) -> bool:
    if not _is_human_related(consent_status, value):
        return False
    if not ethics_approval_id or consent_status in ("partial", "missing"):
        return True
    return False


def _decode_mem(row: dict | None) -> dict | None:
    """行解码：value_json 还原为 dict；sensitive 项返回脱敏后的值；
    restricted 转成布尔（put / get / list 返回均带此字段）。"""
    if row is None:
        return None
    out = dict(row)
    val = _jloads(out.get("value_json"), {})
    if out.get("sensitivity") == "sensitive":
        val = redact(val)
    out["value_json"] = val
    out["value"] = val
    out["restricted"] = bool(out.get("restricted"))
    return out


class MemoryService:
    NAMESPACES = NAMESPACES
    SENSITIVITY_LEVELS = SENSITIVITY_LEVELS

    def __init__(self, db=None, audit=None):
        # 构造可注入 db 作为缺省、audit 作为合规拦截留痕回调；
        # 各方法仍按契约首参接收 db
        self._db = db
        self._audit = audit

    def _use(self, db):
        d = db if db is not None else self._db
        if d is None:
            raise RuntimeError("db is required for this operation")
        return d

    def _emit_audit(
        self, tenant_id, action, actor, target_type, target_id, reason
    ) -> None:
        """受限命中留痕。未注入 audit 则静默过滤不报错；回调自身异常不阻断主流程。"""
        if self._audit is None:
            return
        try:
            self._audit(tenant_id, action, actor, target_type, target_id, reason)
        except Exception:
            pass

    # ------------------------------------------------------------------
    @staticmethod
    def _validate(
        namespace, memory_type, status, sensitivity, consent_status, value,
        source_run_id,
    ) -> None:
        if namespace not in NAMESPACES:
            raise ValueError("invalid namespace: " + str(namespace))
        if memory_type not in MEMORY_TYPES:
            raise ValueError("invalid memory_type: " + str(memory_type))
        if status not in STATUSES:
            raise ValueError("invalid status: " + str(status))
        if sensitivity not in SENSITIVITY_LEVELS:
            raise ValueError("invalid sensitivity: " + str(sensitivity))
        if consent_status not in CONSENT_STATUSES:
            raise ValueError("invalid consent_status: " + str(consent_status))
        if not isinstance(value, dict):
            raise ValueError("value must be a dict")
        if not source_run_id:
            raise ValueError("source_run_id is required")

    @staticmethod
    def _compute_expires(now: str, ttl_seconds, namespace: str) -> str | None:
        if ttl_seconds is not None:
            return _add_seconds(now, ttl_seconds)
        if namespace == "thread":
            return _add_seconds(now, DEFAULT_THREAD_TTL_SECONDS)
        return None

    def _write_new(
        self, db, tenant_id, namespace, ns_id, key, scrubbed_value, *,
        memory_type, status, sensitivity, source_run_id, content_hash,
        ethics_approval_id, consent_status, restricted, expires_at, now,
    ) -> int:
        vj = _canonical_json(scrubbed_value)
        rid = db.execute(
            "INSERT INTO memory_items "
            "(tenant_id,namespace,ns_id,key,memory_type,status,value_json,"
            "content_hash,source_run_id,sensitivity,ethics_approval_id,"
            "consent_status,restricted,created_at,updated_at,expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tenant_id, namespace, str(ns_id), str(key), memory_type, status,
                vj, content_hash, source_run_id, sensitivity,
                ethics_approval_id, consent_status, restricted,
                now, now, expires_at,
            ),
        )
        if not isinstance(rid, int) or rid <= 0:
            rid = db.scalar(
                "SELECT MAX(id) FROM memory_items WHERE tenant_id=?", (tenant_id,)
            )
        return int(rid)

    # ------------------------------------------------------------------
    def put(
        self, db, tenant_id, namespace, ns_id, key, value, *,
        memory_type="constraint", status="candidate", sensitivity="internal",
        source_run_id, ttl_seconds=None, ethics_approval_id=None,
        consent_status="not_required", actor="system",
    ) -> dict:
        """写入。同 key 同 hash 幂等返回既有；同 key 不同 hash 抛 content conflict。
        返回值含 restricted 布尔。"""
        db = self._use(db)
        self._validate(
            namespace, memory_type, status, sensitivity, consent_status,
            value, source_run_id,
        )
        scrubbed = scrub(value)
        h = _content_hash(scrubbed)
        restricted = 1 if _must_restrict(value, ethics_approval_id, consent_status) else 0
        now = db.now()

        existing = db.query(
            "SELECT * FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=? AND key=?",
            (tenant_id, namespace, str(ns_id), str(key)),
        )
        if existing:
            old = existing[0]
            if str(old.get("content_hash")) == h:
                # 幂等：不更新 updated_at，返回既有条目
                return _decode_mem(old)
            raise ValueError("content conflict")

        expires_at = self._compute_expires(now, ttl_seconds, namespace)
        with db.transaction():
            rid = self._write_new(
                db, tenant_id, namespace, ns_id, key, scrubbed,
                memory_type=memory_type, status=status, sensitivity=sensitivity,
                source_run_id=source_run_id, content_hash=h,
                ethics_approval_id=ethics_approval_id,
                consent_status=consent_status, restricted=restricted,
                expires_at=expires_at, now=now,
            )
        if restricted:
            self._emit_audit(
                tenant_id, "memory.restricted_blocked", actor, "memory_item",
                str(rid),
                "consent_status=" + str(consent_status) +
                ", ethics_approval_id=" +
                ("empty" if not ethics_approval_id else "set"),
            )
        rows = db.query(
            "SELECT * FROM memory_items WHERE id=? AND tenant_id=?",
            (rid, tenant_id),
        )
        out = _decode_mem(rows[0])
        out["restricted"] = bool(restricted)
        # 写入留痕：记忆落库属合规必审计动作（reason 不含 value）
        self._emit_audit(
            tenant_id, "memory.create", actor, "memory_item", str(rid),
            "namespace=" + str(namespace) + ", key=" + str(key) +
            ", restricted=" + ("1" if restricted else "0"),
        )
        return out

    def get(self, db, tenant_id, namespace, ns_id, key) -> dict | None:
        """restricted=1 返回 None（出口一律过滤，并留痕）。"""
        db = self._use(db)
        rows = db.query(
            "SELECT * FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=? AND key=?",
            (tenant_id, namespace, str(ns_id), str(key)),
        )
        if not rows:
            return None
        row = rows[0]
        if _is_expired(row.get("expires_at"), db.now()):
            db.execute(
                "DELETE FROM memory_items WHERE id=? AND tenant_id=?",
                (row["id"], tenant_id),
            )
            return None
        if int(row.get("restricted") or 0) == 1:
            self._emit_audit(
                tenant_id, "memory.restricted_blocked", "system", "memory_item",
                str(row["id"]), "restricted get blocked",
            )
            return None
        return _decode_mem(row)

    def delete(self, db, tenant_id, namespace, ns_id, key) -> bool:
        db = self._use(db)
        row = db.query(
            "SELECT id FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=? AND key=?",
            (tenant_id, namespace, str(ns_id), str(key)),
        )
        rc = db.execute(
            "DELETE FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=? AND key=?",
            (tenant_id, namespace, str(ns_id), str(key)),
        )
        if rc and row:
            self._emit_audit(
                tenant_id, "memory.delete", "system", "memory_item", str(row[0]["id"]),
                "namespace=" + str(namespace) + ", key=" + str(key),
            )
        return bool(rc)

    def list_namespace(
        self, db, tenant_id, namespace, ns_id, limit=50, memory_type=None
    ) -> list[dict]:
        """默认过滤 restricted / 过期 / superseded；可按 memory_type 过滤。
        sensitive 项只返回 key 与元数据，不返回 value（原隐私要求保留）。"""
        db = self._use(db)
        if namespace not in NAMESPACES:
            raise ValueError("invalid namespace: " + str(namespace))
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = 50
        if lim <= 0:
            lim = 50
        sql = (
            "SELECT * FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=?"
        )
        params: list[Any] = [tenant_id, namespace, str(ns_id)]
        if memory_type is not None:
            sql += " AND memory_type=?"
            params.append(memory_type)
        sql += " ORDER BY id ASC"
        rows = db.query(sql, tuple(params))
        now = db.now()
        out: list[dict] = []
        for row in rows:
            if _is_expired(row.get("expires_at"), now):
                db.execute(
                    "DELETE FROM memory_items WHERE id=? AND tenant_id=?",
                    (row["id"], tenant_id),
                )
                continue
            if int(row.get("restricted") or 0) == 1:
                self._emit_audit(
                    tenant_id, "memory.restricted_blocked", "system",
                    "memory_item", str(row["id"]),
                    "restricted list_namespace blocked",
                )
                continue
            if row.get("status") == "superseded":
                continue
            meta = {
                k: row[k]
                for k in (
                    "id", "tenant_id", "namespace", "ns_id", "key",
                    "memory_type", "status", "content_hash", "source_run_id",
                    "sensitivity", "ethics_approval_id", "consent_status",
                    "restricted", "created_at", "updated_at", "expires_at",
                )
            }
            meta["restricted"] = bool(meta["restricted"])
            if row.get("sensitivity") == "sensitive":
                meta["redacted"] = True
            else:
                val = _jloads(row.get("value_json"), {})
                meta["value"] = val
                meta["value_json"] = val
            out.append(meta)
            if len(out) >= lim:
                break
        return out

    def iter_for_context(
        self, db, tenant_id, namespace=None, ns_id=None,
        memory_type=None, limit=200, project_ns_id=None,
    ) -> list[dict]:
        """注入上下文的唯一出口：只返回 restricted=0、未过期、
        status != superseded 的条目。sensitive 项读取时脱敏。"""
        db = self._use(db)
        sql = "SELECT * FROM memory_items WHERE tenant_id=?"
        params: list[Any] = [tenant_id]
        if namespace is not None:
            sql += " AND namespace=?"
            params.append(namespace)
        if ns_id is not None:
            sql += " AND ns_id=?"
            params.append(str(ns_id))
        if memory_type is not None:
            sql += " AND memory_type=?"
            params.append(memory_type)
        if project_ns_id is not None:
            sql += " AND (namespace<>'project' OR ns_id=?)"
            params.append(str(project_ns_id))
        sql += " ORDER BY id ASC"
        rows = db.query(sql, tuple(params))
        now = db.now()
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = 200
        out: list[dict] = []
        for row in rows:
            if int(row.get("restricted") or 0) == 1:
                self._emit_audit(
                    tenant_id, "memory.restricted_blocked", "system",
                    "memory_item", str(row["id"]),
                    "restricted iter_for_context blocked",
                )
                continue
            if row.get("status") == "superseded":
                continue
            if _is_expired(row.get("expires_at"), now):
                continue
            item = _decode_mem(row)
            if row.get("sensitivity") == "sensitive":
                item["value_json"] = redact(item["value_json"])
                item["value"] = item["value_json"]
            out.append(item)
            if len(out) >= lim:
                break
        return out

    def cleanup_expired(self, db) -> int:
        """只删 expires_at 非空且已过期的行（NULL 的 user/project 级不误删）。"""
        db = self._use(db)
        rows = db.query(
            "SELECT id, expires_at FROM memory_items "
            "WHERE expires_at IS NOT NULL AND expires_at<>''",
            (),
        )
        now = db.now()
        ids = [r["id"] for r in rows if _is_expired(r["expires_at"], now)]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        rc = db.execute(
            "DELETE FROM memory_items WHERE id IN (" + marks + ")", tuple(ids)
        )
        return int(rc) if isinstance(rc, int) else len(ids)

    # ------------------------------------------------------------------
    def supersede(
        self, db, tenant_id, namespace, ns_id, key, value, *,
        memory_type="constraint", status="verified", sensitivity="internal",
        source_run_id, ttl_seconds=None, ethics_approval_id=None,
        consent_status="not_required", actor="system",
    ) -> dict:
        """人工裁决后用：把旧条改名到派生 key 并置 status='superseded'（留痕），
        原 key 写入新条。返回新条（含 restricted / superseded_id / superseded_key）。"""
        db = self._use(db)
        self._validate(
            namespace, memory_type, status, sensitivity, consent_status,
            value, source_run_id,
        )
        old_rows = db.query(
            "SELECT * FROM memory_items "
            "WHERE tenant_id=? AND namespace=? AND ns_id=? AND key=?",
            (tenant_id, namespace, str(ns_id), str(key)),
        )
        if not old_rows:
            raise ValueError("nothing to supersede")
        old = old_rows[0]
        scrubbed = scrub(value)
        h = _content_hash(scrubbed)
        restricted = 1 if _must_restrict(value, ethics_approval_id, consent_status) else 0
        now = db.now()
        archived_key = str(key) + "#superseded#" + str(old["id"])
        expires_at = self._compute_expires(now, ttl_seconds, namespace)
        with db.transaction():
            db.execute(
                "UPDATE memory_items SET key=?, status='superseded', updated_at=? "
                "WHERE id=? AND tenant_id=?",
                (archived_key, now, old["id"], tenant_id),
            )
            rid = self._write_new(
                db, tenant_id, namespace, ns_id, key, scrubbed,
                memory_type=memory_type, status=status, sensitivity=sensitivity,
                source_run_id=source_run_id, content_hash=h,
                ethics_approval_id=ethics_approval_id,
                consent_status=consent_status, restricted=restricted,
                expires_at=expires_at, now=now,
            )
        if restricted:
            self._emit_audit(
                tenant_id, "memory.restricted_blocked", actor, "memory_item",
                str(rid), "restricted supersede result",
            )
        rows = db.query(
            "SELECT * FROM memory_items WHERE id=? AND tenant_id=?",
            (rid, tenant_id),
        )
        out = _decode_mem(rows[0])
        out["restricted"] = bool(restricted)
        out["superseded_id"] = old["id"]
        out["superseded_key"] = archived_key
        return out
