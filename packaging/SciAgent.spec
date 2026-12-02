# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成目录版桌面应用（dist/SciAgent/SciAgent.exe）。

产物结构：
    dist/SciAgent/
      SciAgent.exe              ← 双击启动（起服务 + 开浏览器）
      _internal/apps/web/build  ← 前端产物（同源托管）
      _internal/...             ← Python 运行时与依赖

重新构建：python packaging/build_exe.py
"""
from PyInstaller.utils.hooks import collect_all, collect_submodules
import os

# spec 里的相对路径是相对 spec 所在目录，必须显式回到仓库根
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
LAUNCHER = os.path.join(ROOT, "launcher.py")

hiddenimports = []
# uvicorn 的 loop/protocol/lifespan 实现是按名字动态取的，必须显式收集
hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("apps")
hiddenimports += collect_submodules("plugins")
hiddenimports += collect_submodules("kb")
hiddenimports += collect_submodules("tools")
hiddenimports += collect_submodules("connectors")
hiddenimports += [
    "anyio._backends._asyncio",
    "h11",
    "websockets",
    "websockets.legacy",
    "sqlite3",
    # 图表工具：backend_agg 由 matplotlib.use("Agg") 动态选择
    "matplotlib.backends.backend_agg",
    # 通用任务通道的可选依赖：都在函数内 try-import，静态分析抓不全。
    # 缺了不会崩（会降级成「未安装」提示），但用户就建不出 docx/xlsx。
    "docx",
    "openpyxl",
    "pypdf",
    "lxml",
    "lxml.etree",
]

datas = [
    (os.path.join(ROOT, "apps", "web", "build"), "apps/web/build"),
    # A9 编排引擎的角色能力声明：registry.load_roster() 按 __file__ 同级目录查找，
    # 缺了这个文件运行时会「无可用 worker」把整条 DAG 阻塞——必须随包发布。
    (os.path.join(ROOT, "apps", "api", "orchestration", "vendor", "roster.yaml"),
     "apps/api/orchestration/vendor"),
]

# 原生窗口：pywebview 的 WebView2 后端依赖它自带的 .NET DLL 与 pythonnet，
# 纯静态分析抓不到，必须整包收集。
for pkg in ("webview", "clr_loader", "pythonnet"):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        hiddenimports += pkg_hidden
    except Exception as exc:  # pragma: no cover - 打包环境缺包时给出提示
        print(f"[spec] 收集 {pkg} 失败：{exc}")

hiddenimports += [
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]

a = Analysis(
    [LAUNCHER],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "apps.api.tests",   # 测试模块只在仓库里跑，不进产物
        "pytest",
        "tkinter",
        "PyQt5",
        "PySide6",
        "IPython",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SciAgent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # 桌面应用形态：不弹黑窗，日志写 %LOCALAPPDATA%\SciAgent\logs
    disable_windowed_traceback=False,
    icon=os.path.join(ROOT, "packaging", "sciagent.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SciAgent",
)
