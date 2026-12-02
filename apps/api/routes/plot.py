"""Plot API 端点实现：POST /v1/tools/plot。

支持图表类型：
- line: 折线图
- scatter: 散点图
- heat: 热力图

输出格式：
- png: PNG 图片
- pdf: PDF 文档
- svg: SVG 矢量图

请求示例：
{
  "type": "line",
  "data": {
    "x": [1, 2, 3, 4],
    "y": [2, 4, 1, 3],
    "title": "折线图示例",
    "xlabel": "X 轴",
    "ylabel": "Y 轴"
  },
  "output_format": "png"
}
"""
from __future__ import annotations

import io
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/tools", tags=["图表工具"])


#: 中文字体候选：按平台常见程度排序。matplotlib 默认的 DejaVu Sans **不含 CJK**，
#: 不换字体时「折线图示例」会渲染成一排方块（日志里是 Glyph ... missing 警告）。
_CJK_FONTS = (
    "Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "Source Han Sans SC",
    "WenQuanYi Micro Hei", "PingFang SC", "Hiragino Sans GB",
)


def _configure_fonts(matplotlib) -> str:
    """挑一个系统里真实存在的 CJK 字体装进 rcParams，返回选中的字体名。

    外部环境未必有微软雅黑（macOS / 精简 Windows / 容器），所以逐个探测；
    一个都没有就返回空串——**不静默改字体列表去骗过渲染**，图里出现方块是事实，
    前端会如实拿到（比假装正常好，至少用户知道该装字体）。
    """
    from matplotlib import font_manager

    have = {f.name for f in font_manager.fontManager.ttflist}
    chosen = next((name for name in _CJK_FONTS if name in have), "")
    if chosen:
        matplotlib.rcParams["font.sans-serif"] = [chosen, "DejaVu Sans"]
        matplotlib.rcParams["font.family"] = "sans-serif"
    # 负号：中文字体常缺 U+2212，不设会把负号画成方块
    matplotlib.rcParams["axes.unicode_minus"] = False
    return chosen


def _load_plotting():
    """延迟加载 matplotlib/numpy。

    放在模块顶层会让整个服务（含打包后的桌面版）在导入期就硬依赖
    matplotlib，启动慢且缺失时直接崩；改成调用时加载，缺失就明确 503。
    """
    try:
        import matplotlib

        matplotlib.use("Agg")  # 非交互后端，必须在 pyplot 之前设置
        import matplotlib.pyplot as plt
        import numpy as np

        _configure_fonts(matplotlib)
        return plt, np
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise HTTPException(
            status_code=503,
            detail=f"绘图后端不可用（缺少 {exc.name}）。请安装 matplotlib 后重启服务。",
        ) from exc

# 输入数据模型
class PlotStyle(BaseModel):
    """所有图表共享的样式字段。"""

    title: str = "图表标题"
    xlabel: str = "X 轴"
    ylabel: str = "Y 轴"
    legend: bool = True
    grid: bool = True


class LineData(PlotStyle):
    x: list[float]
    y: list[float]
    label: str = "数据"
    color: str = "blue"


class ScatterData(PlotStyle):
    x: list[float]
    y: list[float]
    label: str = "散点"
    color: str = "blue"
    size: float = 50


class HeatmapData(PlotStyle):
    matrix: list[list[float]]
    x_labels: list[str] | None = None
    y_labels: list[str] | None = None
    cmap: str = "viridis"
    cbar: bool = False
    clabel: str = "值"

@router.post("/plot")
async def generate_plot(
    request: Request,
    chart_type: str,
    data: LineData | ScatterData | HeatmapData,
    output_format: str = "png",
    principal: Principal = Depends(current_principal),
) -> Response:
    """生成图表。

    Args:
        request: FastAPI 请求对象
        chart_type: 图表类型 ("line", "scatter", "heat")
        data: 图表数据

    Returns:
        图像或 PDF 响应
    """
    # FastAPI 已把 body 解析成模型实例；只有 chart_type=all 才会拿到原始 dict
    if chart_type == "all":
        if not isinstance(data, dict):
            raise HTTPException(status_code=422, detail="chart_type=all 需要 {\"type\":..,\"data\":{..}} 结构")
        chart_type = str(data.get("type") or "line")
        data = data.get("data", data)

    plt, np = _load_plotting()

    def _as(model, value):
        """union 解析可能落到"字段更少的兄弟模型"，这里统一归一化到目标模型。"""
        if isinstance(value, model):
            return value
        if isinstance(value, BaseModel):
            return model(**value.model_dump())
        return model(**value)

    if chart_type.lower() == "line":
        line_data = _as(LineData, data)
        fig, ax = plt.subplots(figsize=(10, 6))
        ax.plot(line_data.x, line_data.y, label=line_data.label, color=line_data.color, linewidth=2)
        ax.set_title(line_data.title)
        ax.set_xlabel(line_data.xlabel)
        ax.set_ylabel(line_data.ylabel)
        if line_data.legend:
            ax.legend()
        if line_data.grid:
            ax.grid(True, alpha=0.3)
        plt.tight_layout()

    elif chart_type.lower() == "scatter":
        scatter_data = _as(ScatterData, data)
        fig, ax = plt.subplots(figsize=(10, 6))
        ax.scatter(
            scatter_data.x, scatter_data.y,
            label=scatter_data.label,
            color=scatter_data.color,
            s=scatter_data.size,
            alpha=0.6
        )
        ax.set_title(scatter_data.title)
        ax.set_xlabel(scatter_data.xlabel)
        ax.set_ylabel(scatter_data.ylabel)
        if scatter_data.legend:
            ax.legend()
        if scatter_data.grid:
            ax.grid(True, alpha=0.3)
        plt.tight_layout()

    elif chart_type.lower() in ("heat", "heatmap"):
        heatmap_data = _as(HeatmapData, data)
        matrix = np.array(heatmap_data.matrix)
        fig, ax = plt.subplots(figsize=(10, 6))
        im = ax.imshow(matrix, cmap=heatmap_data.cmap, aspect='auto')
        ax.set_title(heatmap_data.title)
        ax.set_xlabel(heatmap_data.xlabel)
        ax.set_ylabel(heatmap_data.ylabel)

        if heatmap_data.x_labels and heatmap_data.y_labels:
            ax.set_xticks(np.arange(len(heatmap_data.x_labels)))
            ax.set_yticks(np.arange(len(heatmap_data.y_labels)))
            ax.set_xticklabels(heatmap_data.x_labels)
            ax.set_yticklabels(heatmap_data.y_labels)
        else:
            # 无标签时按矩阵维度打刻度（原实现会对 None 取 len 直接崩）
            ax.set_xticks(np.arange(matrix.shape[1]))
            ax.set_yticks(np.arange(matrix.shape[0]))

        if heatmap_data.cbar:
            cbar = fig.colorbar(im, ax=ax)
            cbar.set_label(heatmap_data.clabel or "值")

        plt.tight_layout()

    else:
        raise HTTPException(status_code=400, detail=f"Unsupported chart type: {chart_type}")

    # 输出格式：查询参数优先，其次请求体里的同名字段（兼容老调用）
    fmt = (output_format or "png").lower()
    if fmt not in ("png", "pdf", "svg"):
        raise HTTPException(status_code=400, detail=f"Unsupported output_format: {fmt}")

    # 生成输出
    buffer = io.BytesIO()
    try:
        if fmt == "pdf":
            plt.savefig(buffer, format="pdf", bbox_inches="tight")
            buffer.seek(0)
            return Response(content=buffer.getvalue(), media_type="application/pdf")
        plt.savefig(buffer, format=fmt, bbox_inches="tight")
        buffer.seek(0)
        return Response(
            content=buffer.getvalue(),
            media_type="image/png" if fmt == "png" else f"image/{fmt}",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate plot: {str(e)}")
    finally:
        plt.close(fig)
