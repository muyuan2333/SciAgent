"""Markdown → PDF（本机零新增依赖：markdown 解析 + Edge headless 打印）。

为什么要走浏览器打印而不是 reportlab：
中文排版、表格边框、代码块底色、分页控制这些 CSS 能直接表达，用 reportlab 得手画。
机器上已经有 Edge（Windows 10/11 自带），`--print-to-pdf` 输出的是标准 PDF。

用法：
    python packaging/build_pdf.py docs/技术文档.md
    python packaging/build_pdf.py docs/技术文档.md --out dist/技术文档.pdf

产物默认放在源文件同目录、同名 .pdf。
转换完会用 pypdf 校验：页数 > 0、能抽出文字、且确实含中文（防止字体没生效变方块）。
"""
from __future__ import annotations

import argparse
import html
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

CSS = """
@page { size: A4; margin: 16mm 14mm 16mm 14mm; }
* { box-sizing: border-box; }
body {
  font-family: "Microsoft YaHei", "微软雅黑", "Segoe UI", "Noto Sans CJK SC", sans-serif;
  font-size: 10.5pt; line-height: 1.65; color: #1e293b; margin: 0;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}
h1 { font-size: 20pt; margin: 0 0 4pt; color: #0f172a; letter-spacing: .5pt; }
h2 {
  font-size: 14pt; margin: 18pt 0 6pt; padding-bottom: 3pt; color: #0f172a;
  border-bottom: 1.2pt solid #cbd5e1; page-break-after: avoid;
}
h3 { font-size: 11.5pt; margin: 12pt 0 4pt; color: #1e40af; page-break-after: avoid; }
h4 { font-size: 10.5pt; margin: 10pt 0 3pt; color: #334155; page-break-after: avoid; }
p { margin: 0 0 6pt; text-align: justify; }
ul, ol { margin: 0 0 6pt; padding-left: 18pt; }
li { margin: 0 0 2.5pt; }
code {
  font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
  font-size: 9pt; background: #f1f5f9; padding: .5pt 3pt; border-radius: 2pt;
  color: #0f766e; word-break: break-all;
}
pre {
  background: #f8fafc; border: .6pt solid #e2e8f0; border-left: 2.5pt solid #94a3b8;
  border-radius: 3pt; padding: 6pt 8pt; margin: 6pt 0; overflow: hidden;
  page-break-inside: avoid;
}
pre code { background: none; padding: 0; color: #1e293b; font-size: 8.6pt; line-height: 1.45; }
table {
  border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; font-size: 9.2pt;
  page-break-inside: avoid;
}
th, td { border: .6pt solid #cbd5e1; padding: 3pt 5pt; text-align: left; vertical-align: top; }
th { background: #f1f5f9; font-weight: 600; color: #0f172a; }
tbody tr:nth-child(even) td { background: #fbfdff; }
blockquote {
  margin: 6pt 0; padding: 4pt 8pt; border-left: 2.5pt solid #93c5fd;
  background: #f0f9ff; color: #334155;
}
blockquote p { margin: 0; }
hr { border: none; border-top: .6pt solid #e2e8f0; margin: 12pt 0; }
strong { color: #0f172a; }
a { color: #1d4ed8; text-decoration: none; }
/* 目录不打印；首页标题后不要立刻分页 */
h2 + p, h2 + table, h2 + ul { page-break-before: avoid; }
"""

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
{body}
</body>
</html>
"""


def find_edge() -> str:
    for p in EDGE_CANDIDATES:
        if Path(p).is_file():
            return p
    raise SystemExit("找不到 Microsoft Edge，无法打印 PDF")


def md_to_html(md_text: str, title: str) -> str:
    import markdown

    body = markdown.markdown(
        md_text,
        extensions=["tables", "fenced_code", "sane_lists", "attr_list", "toc"],
        output_format="html5",
    )
    return HTML_TEMPLATE.format(title=html.escape(title), css=CSS, body=body)


def print_pdf(edge: str, html_path: Path, pdf_path: Path) -> None:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    # 独立 profile：机器上可能已经开着 Edge，共用 profile 会拿不到退出码
    with tempfile.TemporaryDirectory(prefix="pdf_profile_") as profile:
        cmd = [
            edge,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={profile}",
            "--no-pdf-header-footer",
            "--virtual-time-budget=8000",
            f"--print-to-pdf={pdf_path}",
            html_path.resolve().as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
    if not pdf_path.is_file() or pdf_path.stat().st_size < 5000:
        print((proc.stdout or "") + (proc.stderr or ""))
        raise SystemExit(f"Edge 没有产出 PDF：{pdf_path}")


def verify(pdf_path: Path) -> tuple[int, int]:
    """返回 (页数, 抽取到的中文字符数)。用真实解析而不是只看文件大小。"""
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    pages = len(reader.pages)
    text = "".join((p.extract_text() or "") for p in reader.pages[:5])
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    if pages <= 0:
        raise SystemExit("PDF 页数为 0")
    if cjk < 50:
        raise SystemExit(f"PDF 里几乎抽不到中文（{cjk} 字），字体可能没生效")
    return pages, cjk


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source", help="Markdown 文件")
    ap.add_argument("--out", default=None, help="输出 PDF 路径（默认同名 .pdf）")
    args = ap.parse_args()

    src = Path(args.source)
    if not src.is_file():
        src = ROOT / args.source
    if not src.is_file():
        raise SystemExit(f"找不到源文件：{args.source}")

    out = Path(args.out) if args.out else src.with_suffix(".pdf")
    if not out.is_absolute():
        out = ROOT / out

    md_text = src.read_text(encoding="utf-8")
    title = next((ln.lstrip("# ").strip() for ln in md_text.splitlines()
                  if ln.startswith("# ")), src.stem)
    html_doc = md_to_html(md_text, title)

    edge = find_edge()
    with tempfile.TemporaryDirectory(prefix="pdf_html_") as tmp:
        html_path = Path(tmp) / "doc.html"
        html_path.write_text(html_doc, encoding="utf-8")
        print(f"[pdf] {src.name} → {out.name}（Edge {Path(edge).parent.name}）")
        print_pdf(edge, html_path, out)

    pages, cjk = verify(out)
    size = out.stat().st_size / 1024
    print(f"[pdf] 完成：{pages} 页 / {size:.0f} KB / 前 5 页抽出中文 {cjk} 字")
    return 0


if __name__ == "__main__":
    sys.exit(main())
