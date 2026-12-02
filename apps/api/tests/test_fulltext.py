"""全文抓取测试。

三条红线：
1. **SSRF**：内网/环回/保留地址一律拒绝（这条要是破了，等于给了一个内网探测器）；
2. **失败降级**：非 PDF、超大、解析不了都返回 ok=False 并给原因，不返回空串冒充成功；
3. **配额**：每 run 只抓 N 篇，抓不到不能把一次 run 拖垮。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.fulltext import (candidate_pdf_urls, fetch_fulltext,  # noqa: E402
                                            _host_allowed)
from apps.api.orchestration.nodes import _attach_fulltext, _page_of_quote  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402


def min_pdf(text: str) -> bytes:
    """最小可解析 PDF（带正确 xref，pypdf 能抽出文字）。"""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    objs = [
        "<</Type/Catalog/Pages 2 0 R>>",
        "<</Type/Pages/Kids[3 0 R]/Count 1>>",
        "<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        "/Resources<</Font<</F1 5 0 R>>>>>>",
        f"<</Length {len(content)}>>\nstream\n{content}\nendstream",
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref_at = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<</Size {len(objs) + 1}/Root 1 0 R>>\n"
            f"startxref\n{xref_at}\n%%EOF\n").encode()
    return bytes(out)


def multi_pdf(pages: list[str]) -> bytes:
    """多页最小 PDF，用来验证「引文定位到第几页」。

    页码信息是这一版新加的：单页 PDF 验证不了，必须真有多页。
    """
    n = len(pages)
    font_obj = 3 + 2 * n
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs: list[str] = [
        "<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Kids[{kids}]/Count {n}>>",
    ]
    for i, text in enumerate(pages):
        content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objs.append(f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
                    f"/Contents {4 + 2 * i} 0 R"
                    f"/Resources<</Font<</F1 {font_obj} 0 R>>>>>>")
        objs.append(f"<</Length {len(content)}>>\nstream\n{content}\nendstream")
    objs.append("<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref_at = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<</Size {len(objs) + 1}/Root 1 0 R>>\n"
            f"startxref\n{xref_at}\n%%EOF\n").encode()
    return bytes(out)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits: dict[str, int] = {}

    def log_message(self, *a):
        pass

    def do_GET(self):                       # noqa: N802
        path = (self.path or "/").split("?")[0]
        Handler.hits[path] = Handler.hits.get(path, 0) + 1
        if path == "/paper.pdf":
            self._send(200, min_pdf("Fulltext sample 2024 sample size 120"), "application/pdf")
        elif path == "/landing":
            self._send(200, b"<html><body>subscribe to read</body></html>", "text/html")
        elif path == "/empty.pdf":
            self._send(200, b"%PDF-1.4\n%%EOF\n", "application/pdf")
        elif path == "/two.pdf":
            self._send(200, multi_pdf([
                "PAGE ONE opening remarks about coating methods",
                "PAGE TWO uncoated 1000 hours efficiency dropped below 8 percent",
            ]), "application/pdf")
        elif path == "/big.pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", "999999999")
            self.end_headers()
            try:
                self.wfile.write(b"%PDF-1.4\n")
            except Exception:
                pass
        else:
            self._send(404, b"nope", "text/plain")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SsrfTest(unittest.TestCase):
    def test_private_ranges_rejected(self):
        for url in ("http://127.0.0.1/a.pdf", "http://10.1.2.3/a.pdf",
                    "http://172.16.0.1/a.pdf", "http://192.168.1.1/a.pdf",
                    "http://169.254.169.254/latest/meta-data",
                    "http://localhost/a.pdf", "file:///etc/passwd",
                    "ftp://example.com/a.pdf"):
            ok, _ = _host_allowed(url)
            self.assertFalse(ok, url)

    def test_public_hosts_allowed(self):
        for url in ("https://arxiv.org/pdf/2401.00001", "https://www.nature.com/a.pdf"):
            ok, why = _host_allowed(url)
            self.assertTrue(ok, f"{url}: {why}")

    def test_loopback_needs_explicit_opt_in(self):
        self.assertFalse(_host_allowed("http://127.0.0.1/a.pdf")[0])
        self.assertTrue(_host_allowed("http://127.0.0.1/a.pdf", allow_loopback=True)[0])


class CandidateTest(unittest.TestCase):
    def test_arxiv_pdf_url(self):
        self.assertEqual(candidate_pdf_urls({"url": "https://arxiv.org/pdf/2401.00001v1"}),
                         ["https://arxiv.org/pdf/2401.00001v1"])

    def test_prefers_explicit_pdf_field(self):
        urls = candidate_pdf_urls({"pdf_url": "https://x.org/a.pdf",
                                    "url": "https://x.org/abs"})
        self.assertEqual(urls[0], "https://x.org/a.pdf")

    def test_doi_alone_is_not_a_candidate(self):
        """doi.org 几乎总落到订阅页，为它白付超时不划算——宁可不抓。"""
        self.assertEqual(candidate_pdf_urls({"doi": "10.1/abc"}), [])

    def test_dedup(self):
        urls = candidate_pdf_urls({"pdf_url": "https://x.org/a.pdf",
                                    "url": "https://x.org/a.pdf"})
        self.assertEqual(len(urls), 1)

    def test_html_url_not_candidate(self):
        self.assertEqual(candidate_pdf_urls({"url": "https://x.org/abs/123"}), [])


class FetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cache = Path(self.tmp.name) / "cache"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def get(self, path: str, **kw):
        return fetch_fulltext(self.base + path, self.cache, allow_loopback=True, timeout=10, **kw)

    def test_extracts_real_text(self):
        out = self.get("/paper.pdf")
        self.assertTrue(out["ok"], out)
        self.assertIn("Fulltext sample 2024", out["text"])
        self.assertFalse(out["cached"])

    def test_cache_avoids_second_download(self):
        first = self.get("/paper.pdf")
        self.assertTrue(first["ok"])
        hits_before = Handler.hits.get("/paper.pdf", 0)
        second = self.get("/paper.pdf")
        self.assertTrue(second["ok"])
        self.assertTrue(second["cached"])
        self.assertEqual(Handler.hits.get("/paper.pdf", 0), hits_before, "缓存命中却仍发了请求")

    def test_html_page_degrades_with_reason(self):
        out = self.get("/landing")
        self.assertFalse(out["ok"])
        self.assertIn("PDF", out["error"])

    def test_empty_pdf_reports_no_text(self):
        out = self.get("/empty.pdf")
        self.assertFalse(out["ok"])
        self.assertTrue(out.get("error"))

    def test_oversize_rejected_by_content_length(self):
        out = self.get("/big.pdf")
        self.assertFalse(out["ok"])
        self.assertIn("过大", out["error"])

    def test_missing_returns_error(self):
        out = self.get("/nope.pdf")
        self.assertFalse(out["ok"])
        self.assertIn("下载失败", out["error"])

    def test_ssrf_blocked_without_opt_in(self):
        out = fetch_fulltext(self.base + "/paper.pdf", self.cache, timeout=5)
        self.assertFalse(out["ok"])
        self.assertIn("内网", out["error"])

    def test_max_chars_truncates(self):
        out = self.get("/paper.pdf", max_chars=10)
        self.assertTrue(out["ok"])
        self.assertLessEqual(len(out["text"]), 10)


class PageLocationTest(unittest.TestCase):
    """引文页码：能定位就标，定不了就返回 None——不猜。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cache = os.path.join(self.tmp.name, "cache")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_two_pages_get_spans(self):
        out = fetch_fulltext(self.base + "/two.pdf", self.cache,
                             allow_loopback=True, timeout=5)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["pages"]), 2)
        self.assertEqual([p[0] for p in out["pages"]], [1, 2])

    def test_quote_locates_to_second_page(self):
        out = fetch_fulltext(self.base + "/two.pdf", self.cache,
                             allow_loopback=True, timeout=5)
        text, pages = out["text"], out["pages"]
        self.assertEqual(_page_of_quote(text, pages, "efficiency dropped below 8 percent"), 2)
        self.assertEqual(_page_of_quote(text, pages, "opening remarks"), 1)

    def test_quote_not_present_returns_none(self):
        out = fetch_fulltext(self.base + "/two.pdf", self.cache,
                             allow_loopback=True, timeout=5)
        self.assertIsNone(_page_of_quote(out["text"], out["pages"], "受试者共 1280 名"))

    def test_no_pages_returns_none(self):
        # 摘要级依据没有页码，硬标页码等于编
        self.assertIsNone(_page_of_quote("some source text", [], "some source"))

    def test_cached_hit_keeps_pages(self):
        first = fetch_fulltext(self.base + "/two.pdf", self.cache,
                               allow_loopback=True, timeout=5)
        self.assertFalse(first["cached"])
        second = fetch_fulltext(self.base + "/two.pdf", self.cache,
                                allow_loopback=True, timeout=5)
        self.assertTrue(second["cached"])
        self.assertEqual(len(second["pages"]), 2)

    def test_old_cache_without_pages_file_still_works(self):
        """老缓存只有 .txt（没有旁挂页码）：正文照用，页码为空，不报错。"""
        first = fetch_fulltext(self.base + "/two.pdf", self.cache,
                              allow_loopback=True, timeout=5)
        self.assertTrue(first["ok"])
        side = Path(self.cache) / (__import__("hashlib").sha1(
            (self.base + "/two.pdf").encode()).hexdigest() + ".pages.json")
        side.unlink()
        again = fetch_fulltext(self.base + "/two.pdf", self.cache,
                               allow_loopback=True, timeout=5)
        self.assertTrue(again["ok"])
        self.assertTrue(again["cached"])
        self.assertEqual(again["pages"], [])


class AttachTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        os.environ["SCILOOP_PDF_ALLOW_LOOPBACK"] = "1"     # 测试用本地服务器
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "ft.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.ctx = RunContext(run_id="run_ft", tenant_id="t-ft", goal="g", db=self.db,
                              bus=self.bus)
        self.ctx.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_ft", et, node, payload, tenant_id="t-ft", event_key=key)

    def tearDown(self) -> None:
        os.environ.pop("SCILOOP_PDF_MAX_PER_RUN", None)
        os.environ.pop("SCILOOP_PDF_FULLTEXT", None)
        os.environ.pop("SCILOOP_PDF_ALLOW_LOOPBACK", None)
        self.db.close()
        self.tmp.cleanup()

    def items(self, n: int) -> list[dict]:
        return [{"title": f"P{i}", "pdf_url": f"{self.base}/paper.pdf"} for i in range(n)]

    def test_disabled_switch(self):
        os.environ["SCILOOP_PDF_FULLTEXT"] = "off"
        texts, pages, stats = _attach_fulltext(self.ctx, self.items(2))
        self.assertEqual(texts, {})
        self.assertFalse(stats["enabled"])

    def test_quota_limits_fetches(self):
        os.environ["SCILOOP_PDF_MAX_PER_RUN"] = "1"
        texts, pages, stats = _attach_fulltext(self.ctx, self.items(3))
        self.assertEqual(len(texts), 1)
        self.assertEqual(stats["fetched"], 1)

    def test_no_pdf_url_skipped_silently(self):
        texts, pages, stats = _attach_fulltext(self.ctx, [{"title": "no-url"}])
        self.assertEqual(texts, {})
        self.assertEqual(stats["attempted"], 0)

    def test_failure_recorded_not_raised(self):
        items = [{"title": "x", "pdf_url": f"{self.base}/landing"}]
        texts, pages, stats = _attach_fulltext(self.ctx, items)
        self.assertEqual(texts, {})
        self.assertEqual(len(stats["failures"]), 1)
        self.assertIn("PDF", stats["failures"][0]["error"])


if __name__ == "__main__":
    unittest.main()
