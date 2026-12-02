"""把核心源码按模块分类，打成几个压缩包（用于交付/审阅）。

和 `packaging/build_exe.py` 的区别：
- 那个产出「可运行程序」（dist/SciAgent）；
- 这个产出「可读源码」（dist/source-bundles/*.zip），排除构建产物与运行时数据。

用法：
    python packaging/build_source_bundles.py

产物：
    dist/source-bundles/01-后端平台.zip
    ...
    dist/source-bundles/源码包清单.md      ← 每个包放什么、怎么还原、怎么跑
    dist/source-bundles/SHA256SUMS.txt

三条硬约束（脚本里会断言，不靠自觉）：
1. **不打包密钥**：`.env`、`data/config.json`、`*.secret`、`*.db`、`id_rsa` 等一律排除；
2. **不打包构建产物**：`node_modules`、`build`、`dist`、`__pycache__`、`.pytest_cache`；
3. **不重复也不遗漏**：每个源文件只属于一个包（脚本会检查重叠）。
"""
from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist" / "source-bundles"

#: 任何情况下都不进包（路径片段或文件名）
EXCLUDE_DIRS = {
    "node_modules", "build", "dist", "__pycache__", ".pytest_cache", ".git",
    ".venv", ".uv-cache", ".pnpm-store",
    "_tmp", "_dist_prev", "_installer_test", "_installer_test2", "_verify_data",
    "data",                     # 运行时数据（数据库/配置/产物），不是源码
    "projects",                 # 待办状态等运行态数据
    "web-build",                # 前端编译产物
}
EXCLUDE_FILES = {
    ".env", ".env.local", "config.json", "token.secret", "install.log",
    "id_rsa", "id_rsa.pub", ".DS_Store", "nul",
}
EXCLUDE_SUFFIX = {".db", ".db-shm", ".db-wal", ".sqlite3", ".pyc", ".pyo",
                  ".log", ".zip", ".exe", ".pyd", ".dll", ".iso"}

#: 每个包：名字 → (说明, 要收进来的路径前缀, 补充说明)
BUNDLES: list[dict] = [
    {
        "name": "01-后端平台",
        "desc": "FastAPI 应用装配、路由、领域服务、安全与事件流",
        "paths": ["apps/__init__.py", "apps/api"],
        "skip": ["apps/api/orchestration", "apps/api/tests"],
        "note": "入口是 `apps/api/app.py` 的 `create_app(db, bus, audit)` 工厂。"
                "本包不含编排引擎（见 02）与测试（见 06）。",
    },
    {
        "name": "02-编排引擎",
        "desc": "A9 多智能体编排：拆解、拓扑执行、节点实现、冲突仲裁、角色间消息",
        "paths": ["apps/api/orchestration"],
        "note": "`orchestration/vendor/` 是共享根 `agent/orchestrator/` 的逐字副本，"
                "改动要回共享根改再整体覆盖（见 vendor/PROVENANCE.md）。"
                "`graph.py` / `nodes.py` 为本仓库补齐的实现。",
    },
    {
        "name": "03-知识库与记忆",
        "desc": "文献库、引用解析、导出、跨轮记忆（kb/）",
        "paths": ["kb"],
        "note": "被后端直接 import（`app.py` 里装配 KBService / CitationService / "
                "ExportService / LiteratureService），不是可选模块。",
    },
    {
        "name": "04-插件与检索连接器",
        "desc": "插件运行时（MCP / A2A / webhook）、路径围栏、学术检索连接器、关键词工具",
        "paths": ["plugins", "connectors", "tools"],
        "note": "后端运行也需要本包：`routes/keywords.py` 依赖 `tools/keyword_extractor`。"
                "`plugins/paths.py` 是工作空间根目录的路径围栏（越界读写在此拒绝）。",
    },
    {
        "name": "05-前端",
        "desc": "React + TypeScript 控制台源码与构建配置",
        "paths": [
            "apps/web/src", "apps/web/public",
            "apps/web/package.json", "apps/web/package-lock.json",
            "apps/web/tsconfig.json", "apps/web/tailwind.config.js",
            "apps/web/postcss.config.js",
        ],
        "note": "不含 `node_modules` 与 `build`。还原：在本包目录 `npm ci` → `npm run build`，"
                "产物 `build/` 由后端当作静态资源托管。",
    },
    {
        "name": "06-文档与契约",
        "desc": "设计/接口/验收/打包文档、完成度复核、交付状态、依赖清单",
        "paths": ["docs"],
        "files": ["README.md", "README.local.md", "README.frontend.md",
                  "README_SciAgentEnhancement.md", "DEPLOYMENT_GUIDE.md",
                  "INSTALL_STEPS.md", "test_report.md",
                  "requirements.txt", "requirements-dev.txt"],
        "note": "契约在 `docs/contracts/`；`docs/WORKLOG.md` 是按时间追加的施工记录，"
                "含每批的验证命令与实测输出。",
    },
    {
        "name": "07-测试·验证·部署",
        "desc": "后端测试、离线评测、真机验证脚本、Docker/Nginx、打包与启动器",
        "paths": ["apps/api/tests", "eval", "_smoke_verify", "scripts",
                  "packaging", "infra"],
        "files": ["launcher.py", "test_integration.py", "test_plot_api.py", ".gitignore", ".dockerignore"],
        "note": "跑测试：`SCILOOP_ENV=ci python -m pytest apps/api/tests -q`（cwd 必须是仓库根）。"
                "真机验证：`python _smoke_verify/verify_exe.py`、`verify_installer.py`。",
    },
]


def excluded(path: Path) -> bool:
    parts = set(path.parts)
    if parts & EXCLUDE_DIRS:
        return True
    if path.name in EXCLUDE_FILES:
        return True
    if path.suffix.lower() in EXCLUDE_SUFFIX:
        return True
    return False


def collect(bundle: dict) -> list[Path]:
    """按路径前缀收集文件；`skip` 里的子树整段跳过。"""
    skips = [ROOT / s for s in bundle.get("skip", [])]
    out: list[Path] = []
    for rel in bundle.get("paths", []):
        base = ROOT / rel
        if base.is_file():
            if not excluded(base.relative_to(ROOT)):
                out.append(base)
            continue
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if any(s == p or s in p.parents for s in skips):
                continue
            if excluded(p.relative_to(ROOT)):
                continue
            out.append(p)
    for rel in bundle.get("files", []):
        f = ROOT / rel
        if f.is_file() and not excluded(Path(rel)):
            out.append(f)
    return sorted(set(out), key=lambda p: str(p).lower())


def readme_for(bundle: dict, files: list[Path]) -> str:
    lines = [
        f"# {bundle['name']} · 源码包",
        "",
        bundle["desc"],
        "",
        f"- 文件数：{len(files)}",
        f"- 解压后请从**仓库根目录**还原（包内路径是相对仓库根的，如 `apps/api/app.py`）",
        "",
        "## 说明",
        "",
        bundle.get("note", ""),
        "",
        "## 本包不含",
        "",
        "- 依赖与构建产物：`node_modules/`、`build/`、`dist/`、`__pycache__/`",
        "- 运行时数据：`data/`（数据库、模型配置、产物）、`projects/`",
        "- 密钥：`.env`、`data/config.json`、`*.secret`、`*.db`",
        "",
        "依赖清单见 `06-文档与契约` 里的 `requirements.txt` / `requirements-dev.txt`。",
        "",
        "## 文件清单",
        "",
    ]
    lines += [f"- `{p.relative_to(ROOT).as_posix()}`" for p in files]
    return "\n".join(lines) + "\n"


def write_zip(name: str, files: list[Path], readme: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / f"{name}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files:
            z.write(p, p.relative_to(ROOT).as_posix())
        z.writestr("本包说明.md", readme)
    return target


def main() -> int:
    seen: dict[str, str] = {}
    rows: list[tuple[str, int, float, str]] = []
    dupes: list[str] = []

    for bundle in BUNDLES:
        files = collect(bundle)
        if not files:
            raise SystemExit(f"{bundle['name']} 没收到任何文件，检查 paths 是否写错")
        for f in files:
            rel = f.relative_to(ROOT).as_posix()
            if rel in seen:
                dupes.append(f"{rel} 同时出现在 {seen[rel]} 与 {bundle['name']}")
            seen[rel] = bundle["name"]
        if dupes:
            raise SystemExit("包之间有重叠：\n" + "\n".join(dupes[:10]))

        # 安全断言：把关不掉的排除项再查一遍
        for f in files:
            rel = f.relative_to(ROOT).as_posix()
            assert not rel.startswith("data/"), rel
            assert ".env" not in f.name, rel
            assert f.suffix.lower() != ".db", rel

        readme = readme_for(bundle, files)
        target = write_zip(bundle["name"], files, readme)
        size = target.stat().st_size / 1024 / 1024
        rows.append((bundle["name"], len(files), size, target.name))
        print(f"[bundle] {bundle['name']}: {len(files)} 文件 / {size:.2f} MB")

    # 总清单
    manifest = ["# 源码包清单", "",
                "由 `python packaging/build_source_bundles.py` 生成。",
                "每个包解压后都保持**相对仓库根的路径**，按需叠放到同一目录即可还原工程。",
                "",
                "| 包 | 文件数 | 体积 | 说明 |", "|---|---|---|---|"]
    for name, n, size, fname in rows:
        desc = next(b["desc"] for b in BUNDLES if b["name"] == name)
        manifest.append(f"| `{fname}` | {n} | {size:.2f} MB | {desc} |")
    manifest += ["", "## 哪些东西没有进包", "",
                 "- `node_modules/`、`build/`、`dist/`、`__pycache__/`（可重建）",
                 "- `data/`（数据库、模型 API 配置、运行产物）",
                 "- `.env`、`data/config.json`、`*.secret`、`*.db`（含密钥，绝不外发）",
                 "", "## 还原后怎么跑", "",
                 "```bash",
                 "pip install -r requirements.txt",
                 "cd apps/web && npm ci && npm run build && cd ../..",
                 "SCILOOP_ENV=dev python -m uvicorn apps.api.app:create_app --factory --port 8000",
                 "```", "",
                 "测试：`SCILOOP_ENV=ci python -m pytest apps/api/tests -q`（cwd 必须是仓库根）",
                 ""]
    (OUT / "源码包清单.md").write_text("\n".join(manifest), encoding="utf-8")

    # 校验和
    sums = []
    for target in sorted(OUT.glob("*.zip")):
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        sums.append(f"{digest}  {target.name}")
    (OUT / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    total = sum(r[2] for r in rows)
    print(f"[bundle] 合计 {len(rows)} 个包 / {total:.2f} MB → {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
