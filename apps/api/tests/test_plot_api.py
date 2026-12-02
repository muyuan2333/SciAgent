"""图表接口回归测试：POST /v1/tools/plot。

回归的三类历史缺陷（打包成 exe 时暴露，源码环境同样存在）：
1. `LineData(**data)` 对已解析的模型实例展开 → TypeError；
2. 样式字段（title/xlabel/ylabel/legend/grid）只定义在 TaskPlotData 上，
   子模型没有继承 → AttributeError；
3. `request.box.get("output_format")` —— Starlette Request 没有 .box；
   热力图无标签分支还会 `len(None)` 崩。

跑法：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_plot_api.py -q
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

os.environ.setdefault("SCILOOP_ENV", "ci")
os.environ.setdefault("SCILOOP_DEMO_EXECUTOR", "0")

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR = {"Authorization": f"Bearer {issue_token('tenant-plot', 'u-plot', ['user', 'operator'])}"}


class PlotApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = create_app()
        cls.client = TestClient(cls.app)

    def _plot(self, chart_type: str, body: dict, fmt: str = "png"):
        return self.client.post(
            f"/v1/tools/plot?chart_type={chart_type}&output_format={fmt}",
            json=body,
            headers=HDR,
        )

    # ---------- 正常路径 ----------
    def test_line_png(self) -> None:
        r = self._plot("line", {"x": [1, 2, 3, 4], "y": [2, 4, 1, 3], "title": "证据强度"})
        self.assertEqual(r.status_code, 200, r.text[:200])
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertTrue(r.content.startswith(b"\x89PNG"))

    def test_line_applies_style_fields(self) -> None:
        """样式字段必须能生效（历史 bug：子模型没有这些字段）。"""
        r = self._plot(
            "line",
            {
                "x": [1, 2],
                "y": [1, 2],
                "title": "带样式",
                "xlabel": "横轴",
                "ylabel": "纵轴",
                "legend": False,
                "grid": False,
            },
        )
        self.assertEqual(r.status_code, 200, r.text[:200])

    def test_scatter_png(self) -> None:
        r = self._plot("scatter", {"x": [1, 2, 3], "y": [3, 1, 2], "size": 80})
        self.assertEqual(r.status_code, 200, r.text[:200])
        self.assertTrue(r.content.startswith(b"\x89PNG"))

    def test_heatmap_with_labels_and_colorbar(self) -> None:
        r = self._plot(
            "heat",
            {
                "matrix": [[1, 2], [3, 4]],
                "x_labels": ["a", "b"],
                "y_labels": ["c", "d"],
                "cbar": True,
            },
        )
        self.assertEqual(r.status_code, 200, r.text[:200])

    def test_heatmap_without_labels(self) -> None:
        """历史 bug：无标签分支对 None 取 len 直接崩。"""
        r = self._plot("heat", {"matrix": [[1, 2, 3], [4, 5, 6]]})
        self.assertEqual(r.status_code, 200, r.text[:200])

    def test_alternate_formats(self) -> None:
        pdf = self._plot("line", {"x": [1, 2], "y": [1, 2]}, fmt="pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.headers["content-type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        svg = self._plot("line", {"x": [1, 2], "y": [1, 2]}, fmt="svg")
        self.assertEqual(svg.status_code, 200)
        self.assertIn(b"<svg", svg.content[:200])

    def test_alias_heatmap(self) -> None:
        r = self._plot("heatmap", {"matrix": [[1, 2], [3, 4]]})
        self.assertEqual(r.status_code, 200)

    # ---------- 错误路径 ----------
    def test_unknown_chart_type(self) -> None:
        r = self._plot("bogus", {"x": [1], "y": [1]})
        self.assertEqual(r.status_code, 400)

    def test_unknown_output_format(self) -> None:
        r = self._plot("line", {"x": [1], "y": [1]}, fmt="bmp")
        self.assertEqual(r.status_code, 400)

    def test_missing_required_fields(self) -> None:
        r = self._plot("line", {"x": [1]})
        self.assertEqual(r.status_code, 422)

    def test_requires_auth(self) -> None:
        r = self.client.post(
            "/v1/tools/plot?chart_type=line", json={"x": [1], "y": [1]}
        )
        self.assertEqual(r.status_code, 401)


class ChineseFontTest(unittest.TestCase):
    """中文标题不能渲染成方块。

    matplotlib 默认 DejaVu Sans 不含 CJK：不换字体的图里「折线图示例」会变成一排
    □，而接口照样返回 200 —— 用户只能自己发现。这里锁住字体装配这一步。
    """

    def setUp(self) -> None:
        import matplotlib

        matplotlib.use("Agg")

    def test_unicode_minus_disabled(self):
        import matplotlib

        from apps.api.routes.plot import _configure_fonts

        _configure_fonts(matplotlib)
        self.assertFalse(matplotlib.rcParams["axes.unicode_minus"])

    def test_cjk_font_is_selected_when_available(self):
        import matplotlib

        from apps.api.routes.plot import _CJK_FONTS, _configure_fonts

        chosen = _configure_fonts(matplotlib)
        if not chosen:
            self.skipTest("本机没装任何 CJK 字体，无法验证（其他地方会有方块）")
        self.assertIn(chosen, _CJK_FONTS)
        self.assertIn(chosen, matplotlib.rcParams["font.sans-serif"])

    def test_no_glyph_warning_with_chinese_title(self):
        import io
        import warnings

        import matplotlib

        from apps.api.routes.plot import _configure_fonts

        if not _configure_fonts(matplotlib):
            self.skipTest("本机没装任何 CJK 字体")

        import matplotlib.pyplot as plt

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fig, ax = plt.subplots(figsize=(3, 2))
            ax.set_title("中文标题：脱靶率")
            ax.set_xlabel("样本量（个）")
            fig.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format="png", bbox_inches="tight")
            plt.close(fig)
        glyph = [str(w.message) for w in caught if "missing from font" in str(w.message)]
        self.assertEqual(glyph, [], f"仍有字形缺失：{glyph[:2]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
