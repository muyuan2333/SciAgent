"""远程沙箱客户端：接**已有的云端沙箱**，不在本进程里执行用户代码。

为什么只做客户端
----------------
在服务进程里 `exec` 用户代码等于把平台变成一个提权入口（能读 env、能读密钥、
能打内网）。真沙箱要么是独立容器，要么是云端服务；这里只负责**发请求 + 如实上报**，
没有配置就明说「未配置」，绝不假装有过执行能力。

对接契约（`POST {base}/execute`）
--------------------------------
请求::

    Authorization: Bearer <SCILOOP_SANDBOX_TOKEN>
    {"code": "...", "language": "python", "timeout": 30}

响应（200）::

    {"stdout": "...", "stderr": "...", "exit_code": 0, "duration_ms": 123}

宽容解析：也接受 `{"output": ...}`、`{"result": {"stdout": ...}}`、
`{"error": "..."}` 这类常见写法——对接别人的服务，别指望字段名一致。
**拿不到 stdout/exit_code 就当失败**，不返回空结果冒充跑成功。

探测：`GET {base}/health`（或 `/healthz`），任一 200 即视为可达。

配置（全部来自环境变量，不落库、不回传给前端）
---------------------------------------------
| 变量 | 说明 |
|---|---|
| `SCILOOP_SANDBOX_URL` | 沙箱服务基址，如 `https://sandbox.example.com/api` |
| `SCILOOP_SANDBOX_TOKEN` | Bearer token（只写进请求头，不进日志/错误串） |
| `SCILOOP_SANDBOX_TIMEOUT` | 单次执行超时秒数，默认 30，上限 300 |
| `SCILOOP_SANDBOX_MAX_OUTPUT` | stdout/stderr 各截断多少字符，默认 20000 |
| `SCILOOP_SANDBOX_ALLOW_LOOPBACK` | `1` 时允许环回/内网地址（**仅测试**；线上开等于自建内网探测器） |
"""
from __future__ import annotations

import ipaddress
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 300
DEFAULT_MAX_OUTPUT = 20_000
MAX_CODE_CHARS = 20_000


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def base_url() -> str:
    return _env("SCILOOP_SANDBOX_URL")


def _token() -> str:
    return _env("SCILOOP_SANDBOX_TOKEN")


def allow_loopback() -> bool:
    return _env("SCILOOP_SANDBOX_ALLOW_LOOPBACK", "0").lower() in ("1", "true", "yes", "on")


def timeout_seconds(value: Any = None) -> int:
    try:
        n = int(value) if value is not None else int(_env("SCILOOP_SANDBOX_TIMEOUT",
                                                        str(DEFAULT_TIMEOUT)))
    except (TypeError, ValueError):
        n = DEFAULT_TIMEOUT
    return max(1, min(MAX_TIMEOUT, n))


def _max_output() -> int:
    try:
        return max(200, int(_env("SCILOOP_SANDBOX_MAX_OUTPUT", str(DEFAULT_MAX_OUTPUT))))
    except ValueError:
        return DEFAULT_MAX_OUTPUT


def _host_allowed(url: str) -> tuple[bool, str]:
    """只放行 http(s) 且非内网/环回（除非显式允许）。

    与全文抓取同一个理由：一旦允许任意地址，平台就成了「内网可达性探测器」。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return False, "地址无法解析"
    if parts.scheme not in ("http", "https"):
        return False, "只支持 http/https"
    host = (parts.hostname or "").strip()
    if not host:
        return False, "地址缺少主机名"
    if _env("SCILOOP_SANDBOX_ALLOW_LOOPBACK", "0").lower() in ("1", "true", "yes", "on"):
        return True, ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True, ""                      # 域名交给 DNS，运行时再判
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved:
        return False, "拒绝内网/环回地址（测试可设 SCILOOP_SANDBOX_ALLOW_LOOPBACK=1）"
    return True, ""


def _scrub(text: str, token: str) -> str:
    """错误串里不许出现 token——异常文本里带上它是很常见的事故。"""
    if token and token in text:
        text = text.replace(token, "***")
    return text[:400]


def status() -> dict[str, Any]:
    """配置与可达性。`configured=false` 时**不发任何请求**，直接如实返回。"""
    url = base_url()
    if not url:
        return {
            "configured": False,
            "reachable": False,
            "mode": "remote",
            "detail": "未配置 SCILOOP_SANDBOX_URL，代码执行能力不可用",
            "contract": {"execute": "POST {base}/execute", "health": "GET {base}/health"},
        }
    ok, why = _host_allowed(url)
    if not ok:
        return {"configured": True, "reachable": False, "mode": "remote",
                "detail": why, "url_host": urllib.parse.urlsplit(url).hostname or ""}

    probe = _probe(url)
    return {
        "configured": True,
        "reachable": bool(probe.get("ok")),
        "mode": "remote",
        "url_host": urllib.parse.urlsplit(url).hostname or "",
        "protocol": urllib.parse.urlsplit(url).scheme,
        "has_token": bool(_token()),
        "detail": probe.get("detail", ""),
        "contract": {"execute": "POST {base}/execute", "health": "GET {base}/health"},
    }


def _probe(url: str) -> dict[str, Any]:
    token = _token()
    errors: list[str] = []
    for path in ("/health", "/healthz", ""):
        target = url.rstrip("/") + path
        req = urllib.request.Request(target, method="GET")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=min(5, timeout_seconds())) as resp:
                if 200 <= int(resp.status) < 300:
                    return {"ok": True, "detail": f"探测 {path or '/'} 返回 {resp.status}"}
                errors.append(f"{path or '/'} -> {resp.status}")
        except Exception as exc:
            errors.append(f"{path or '/'} -> {type(exc).__name__}")
    return {"ok": False, "detail": "探测失败：" + "；".join(errors)}


def _pick(data: dict[str, Any], *keys: str) -> Any:
    """按多个候选键取第一个非 None 值（对接别人的服务，字段名别写死）。"""
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    return None


def _text_of(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:limit]
    try:
        return json.dumps(value, ensure_ascii=False)[:limit]
    except Exception:
        return str(value)[:limit]


def execute(code: str, language: str = "python", timeout: Any = None) -> dict[str, Any]:
    """在远程沙箱跑一段代码。

    返回统一形状：

    - 成功：`{"ok": True, "stdout", "stderr", "exit_code", "duration_ms"}`
    - 未配置 / 地址被拒 / 网络失败 / 响应不可解析：`{"ok": False, "error", "detail"}`
      —— **不返回空的 stdout 冒充成功**。
    """
    if not str(code or "").strip():
        return {"ok": False, "error": "BAD_REQUEST", "detail": "code 为空"}
    if len(code) > MAX_CODE_CHARS:
        return {"ok": False, "error": "BAD_REQUEST",
                "detail": f"code 过长（上限 {MAX_CODE_CHARS} 字符）"}
    url = base_url()
    if not url:
        return {"ok": False, "error": "NOT_CONFIGURED",
                "detail": "未配置 SCILOOP_SANDBOX_URL"}
    ok, why = _host_allowed(url)
    if not ok:
        return {"ok": False, "error": "URL_REJECTED", "detail": why}

    token = _token()
    secs = timeout_seconds(timeout)
    payload = json.dumps({"code": str(code), "language": str(language or "python"),
                          "timeout": secs}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/execute", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    try:
        with urllib.request.urlopen(req, timeout=secs + 5) as resp:
            raw = resp.read(4 * 1024 * 1024)
            http_status = int(resp.status)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(4000)
        except Exception:
            pass
        detail = _scrub(body.decode("utf-8", "replace") or str(exc), token)
        return {"ok": False, "error": "SANDBOX_HTTP_ERROR",
                "status": int(exc.code), "detail": detail}
    except Exception as exc:
        return {"ok": False, "error": "SANDBOX_UNREACHABLE",
                "detail": _scrub(f"{type(exc).__name__}: {exc}", token)}

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"ok": False, "error": "SANDBOX_BAD_RESPONSE",
                "detail": "响应不是 JSON", "status": http_status}
    if not isinstance(data, dict):
        return {"ok": False, "error": "SANDBOX_BAD_RESPONSE", "detail": "响应不是对象"}

    inner = data.get("result") if isinstance(data.get("result"), dict) else data
    stdout = _pick(inner, "stdout", "output", "std_out")
    stderr = _pick(inner, "stderr", "error", "err")
    exit_code = _pick(inner, "exit_code", "exitCode", "code", "returncode")
    duration = _pick(inner, "duration_ms", "durationMs", "elapsed_ms")

    # 明确失败：服务端报了 error 且没给 exit_code
    if data.get("error") and exit_code is None and stdout is None:
        return {"ok": False, "error": "SANDBOX_EXEC_ERROR",
                "detail": _scrub(_text_of(data.get("error"), 400), token)}
    if stdout is None and exit_code is None:
        # 拿不到任何执行痕迹：不返回空串冒充「跑完了但没输出」
        return {"ok": False, "error": "SANDBOX_BAD_RESPONSE",
                "detail": "响应里既没有 stdout 也没有 exit_code"}

    try:
        code_int = int(exit_code) if exit_code is not None else 0
    except (TypeError, ValueError):
        code_int = 0
    limit = _max_output()
    return {
        "ok": code_int == 0,
        "stdout": _text_of(stdout, limit),
        "stderr": _text_of(stderr, limit),
        "exit_code": code_int,
        "duration_ms": duration if isinstance(duration, int) else None,
        "language": str(language or "python"),
        **({} if code_int == 0 else {"error": "NONZERO_EXIT"}),
    }


__all__ = ["status", "execute", "base_url", "timeout_seconds", "MAX_CODE_CHARS"]
