"""全文抓取：把「只有摘要」变成「能读正文」。

为什么要做：`read` 节点此前只喂 600 字的摘要，提取出的论断质量受限于摘要信息量——
而摘要几乎从不写失败案例、样本量、局限性，这恰恰是综述最该引用的部分。

三条边界（都写死了，不要放宽）：

1. **有配额**。每 run 最多抓 ``SCILOOP_PDF_MAX_PER_RUN``（默认 3）篇、单篇
   ``SCILOOP_PDF_MAX_BYTES``（默认 12MB）、抽取后截断 ``SCILOOP_PDF_MAX_CHARS``（默认 12000）。
   全文抓取是"锦上添花"，不能让它把一次 run 拖成十分钟。
2. **失败必须降级**。抓不到、解析不了、超时——一律返回 ``ok=False`` 并带上原因，
   调用方退回摘要。绝不因为抓不到就编一段正文。
3. **只抓允许的来源**。走插件运行时那套出网白名单不现实（这里是编排内部），
   所以改为：只接受 http/https、拒绝内网地址段（127./10./172.16-31./192.168./169.254.）、
   拒绝非 PDF 响应。SSRF 的第一道防线就在这儿。

缓存按 URL 的 sha1 存在 artifacts 目录下，同一篇文献重复抓取不会二次下载。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 12 * 1024 * 1024
DEFAULT_MAX_CHARS = 12_000
DEFAULT_TIMEOUT = 20
DEFAULT_PER_RUN = 3

#: 明显是 PDF 的 URL 特征
_PDF_HINTS = (".pdf", "/pdf/", "arxiv.org/pdf", "pdf?s", "type=pdf")


class FetchError(Exception):
    pass


def _host_allowed(url: str, allow_loopback: bool = False) -> tuple[bool, str]:
    """只放行公网 http/https。内网地址一律拒绝——这功能来自网络输入，必须防 SSRF。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return False, "URL 解析失败"
    if parts.scheme not in ("http", "https"):
        return False, f"协议不支持：{parts.scheme}"
    host = parts.hostname or ""
    if not host:
        return False, "缺少主机名"
    if host.lower() in ("localhost", "localhost.localdomain"):
        if allow_loopback:
            return True, ""
        return False, "拒绝本机地址"
    if allow_loopback and host in ("127.0.0.1", "::1"):
        return True, ""                      # 仅测试用；生产必须显式不传
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True, ""                    # 域名，交给 DNS（下载后仍校验内容类型）
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False, f"拒绝内网/保留地址：{ip}"
    return True, ""


def candidate_pdf_urls(item: dict[str, Any]) -> list[str]:
    """从 evidence 里挑出可能给 PDF 的地址。宁可多试几个，也别漏掉 preprint。"""
    out: list[str] = []
    for key in ("pdf_url", "pdf", "fulltext_url", "oa_url"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
    url = str(item.get("url") or "").strip()
    if url and any(hint in url.lower() for hint in _PDF_HINTS):
        out.append(url)
    # 刻意**不**用 doi.org 兜底：它几乎总是 302 到订阅落地页，拿不到 PDF，
    # 却会为每篇文献白付一个 HTTP 超时。宁可少抓，也不让 run 被拖慢。
    # 去重保序
    seen: set[str] = set()
    picked: list[str] = []
    for u in out:
        if u not in seen:
            seen.add(u)
            picked.append(u)
    return picked


def _cache_path(cache_dir: Path, url: str) -> Path:
    return Path(cache_dir) / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ".txt")


def _pages_path(cache: Path) -> Path:
    """页码旁挂文件：正文缓存还是纯文本，页码单独存 JSON。

    这样老缓存（只有 .txt）依然能命中，只是拿不到页码——比把正文格式改成
    JSON 再让老缓存全部失效要好。
    """
    return cache.with_suffix(".pages.json")


def _extract_pdf_text(raw: bytes, max_chars: int) -> tuple[str, list[list[int]]]:
    """用 pypdf 抽正文。抽出就抛 FetchError——不返回空串冒充成功。

    返回 `(正文, 页码范围)`；`page_spans` 里每项是 `[页码, 起始字符, 结束字符]`，
    下标对应返回的正文，用来把引文定位到具体页（页码从 1 开始）。
    """
    try:
        import io

        from pypdf import PdfReader
    except Exception as exc:              # 依赖缺失不该让整条 DAG 挂掉
        raise FetchError(f"pypdf 不可用：{type(exc).__name__}") from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        chunks: list[str] = []
        page_spans: list[list[int]] = []
        pos = 0
        for page_no, page in enumerate(reader.pages, 1):
            try:
                text = page.extract_text() or ""
            except Exception:
                continue
            text = re.sub(r"[ \t]+", " ", text).strip()
            if not text:
                continue
            if chunks:                       # 页间用空行分隔，位置要跟着走
                pos += 2
            chunks.append(text)
            page_spans.append([page_no, pos, pos + len(text)])
            pos += len(text)
            if pos >= max_chars:
                break
        joined = "\n\n".join(chunks).strip()
        if not joined:
            raise FetchError("PDF 无可抽取文本（可能是扫描件）")
        if len(joined) > max_chars:
            page_spans = [s for s in page_spans if s[1] < max_chars]
            joined = joined[:max_chars]
        return joined, page_spans
    except FetchError:
        raise
    except Exception as exc:
        raise FetchError(f"PDF 解析失败：{type(exc).__name__}") from exc


def fetch_fulltext(url: str, cache_dir: Path | str,
                   max_bytes: int = DEFAULT_MAX_BYTES,
                   max_chars: int = DEFAULT_MAX_CHARS,
                   timeout: int = DEFAULT_TIMEOUT,
                   allow_loopback: bool = False) -> dict[str, Any]:
    """抓一篇的正文。成功返回 ``{"ok": True, "text", "chars", "pages", "cached", "url"}``。

    `pages` 是页码范围 `[[页码, 起, 止], ...]`；老缓存没有旁挂页码文件时返回 `[]`，
    调用方据此决定「能不能标页码」，而不是猜一个页码。
    """
    allowed, why = _host_allowed(url, allow_loopback=allow_loopback)
    if not allowed:
        return {"ok": False, "error": why, "url": url}

    cache = _cache_path(Path(cache_dir), url)
    if cache.is_file():
        try:
            text = cache.read_text(encoding="utf-8", errors="replace")
            if text.strip():
                pages: list[list[int]] = []
                try:
                    side = _pages_path(cache)
                    if side.is_file():
                        loaded = json.loads(side.read_text(encoding="utf-8"))
                        if isinstance(loaded, list):
                            pages = [[int(x[0]), int(x[1]), int(x[2])]
                                     for x in loaded if isinstance(x, list) and len(x) == 3]
                except Exception:
                    pages = []                  # 页码坏了不影响正文
                return {"ok": True, "text": text, "chars": len(text),
                        "pages": pages, "cached": True, "url": url}
        except Exception:
            pass                                # 缓存坏了就当没有

    req = urllib.request.Request(url, headers={
        "User-Agent": "SciAgent/1.1 (+literature reading)",
        "Accept": "application/pdf,*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                return {"ok": False, "error": f"文件过大（{declared} bytes）", "url": url}
            raw = resp.read(max_bytes + 1)
    except Exception as exc:
        return {"ok": False, "error": f"下载失败：{type(exc).__name__}", "url": url}
    if len(raw) > max_bytes:
        return {"ok": False, "error": f"超过单篇上限 {max_bytes} bytes", "url": url}
    if not raw.startswith(b"%PDF") and "pdf" not in ctype:
        # 多数出版社的 DOI 会 302 到 HTML 落地页，这不是错误，只是拿不到 PDF
        return {"ok": False, "error": "响应不是 PDF（可能需要订阅）", "url": url}

    try:
        text, pages = _extract_pdf_text(raw, max_chars)
    except FetchError as exc:
        return {"ok": False, "error": str(exc), "url": url}

    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(text, encoding="utf-8")
        _pages_path(cache).write_text(json.dumps(pages), encoding="utf-8")
    except Exception:
        pass                                    # 缓存写不了不影响本次结果
    return {"ok": True, "text": text, "chars": len(text), "pages": pages,
            "cached": False, "url": url}


__all__ = ["fetch_fulltext", "candidate_pdf_urls", "FetchError",
           "DEFAULT_MAX_BYTES", "DEFAULT_MAX_CHARS", "DEFAULT_TIMEOUT", "DEFAULT_PER_RUN"]
