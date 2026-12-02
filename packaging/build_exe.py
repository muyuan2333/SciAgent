"""一键构建 Windows 桌面应用（目录版）。

流程：图标 → 校验前端产物 → PyInstaller → 冒烟验证 exe 能起服务。

用法：
    python packaging/build_exe.py
    python packaging/build_exe.py --onefile     # 额外再打一个单文件版
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packaging"
DIST = ROOT / "dist"
BUILD = ROOT / "build"
WEB_BUILD = ROOT / "apps" / "web" / "build"


def build_env() -> dict[str, str]:
    """把临时目录固定到项目所在盘。

    C 盘被占满时 PyInstaller / npm 会因无法写 TEMP 而静默失败；统一改到
    ROOT 所在盘的 _tmp，避免"构建看似成功、产物其实是上一次的"。
    """
    env = os.environ.copy()
    tmp = ROOT / "_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = str(tmp)
    env["PYINSTALLER_CONFIG_DIR"] = str(tmp / "pyinstaller")
    env["npm_config_cache"] = str(tmp / "npm-cache")
    # 打包时 PyInstaller 会起隔离子进程 import 各种包；一旦碰到 numpy/sklearn，
    # OpenBLAS 会按 CPU 核数开满线程抢内存，机器稍紧就报
    # 「Memory allocation still failed after 10 retries」并把子进程搞死。
    # 构建期单线程足够（这里只收集依赖、不做数值计算），限住线程数最省事。
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS"):
        env[key] = "1"
    return env


def run(cmd: list[str], **kw) -> int:
    print("$", " ".join(cmd), flush=True)
    kw.setdefault("env", build_env())
    return subprocess.call(cmd, cwd=str(ROOT), **kw)


def step_icon() -> None:
    ico = PKG / "sciagent.ico"
    if not ico.is_file():
        run([sys.executable, str(PKG / "make_icon.py")])
    else:
        print(f"[icon] 复用 {ico.name}")


def step_check_web() -> None:
    index = WEB_BUILD / "index.html"
    if not index.is_file():
        raise SystemExit(
            "缺少前端产物：先执行\n"
            "  cd apps/web && npm install --legacy-peer-deps && npm run build"
        )
    size = sum(f.stat().st_size for f in WEB_BUILD.rglob("*") if f.is_file())
    print(f"[web] 前端产物 {len(list(WEB_BUILD.rglob('*')))} 项，{size / 1024:.0f} KB")


def step_clean() -> None:
    """先自己清掉旧产物。

    交给 PyInstaller 去删会在"批量删除守卫"下失败（一次 1000+ 文件），
    这里显式清理，并在失败时退化成改名备份而不是中断构建。
    """
    for target in (DIST / "SciAgent", BUILD / "SciAgent"):
        if not target.exists():
            continue
        try:
            shutil.rmtree(target)
            print(f"[clean] 已删除 {target.relative_to(ROOT)}")
        except BaseException:  # 包SystemExit：批量删除守卫会以 SystemExit 中止进程
            backup = target.with_name(f"{target.name}.bak")
            try:
                if backup.exists():
                    shutil.rmtree(backup)
                target.rename(backup)
                print(f"[clean] 删除受阻，已改名备份为 {backup.relative_to(ROOT)}")
                print("[clean] 提示：产物目录较大时，可手动删除 dist/ 后重跑本脚本")
            except BaseException as exc:
                raise SystemExit(
                    f"无法清理 {target}：{exc}\n"
                    f"请手动删除该目录后重试：rmdir /s /q \"{target}\""
                )


def step_build(onefile: bool) -> None:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        str(PKG / "SciAgent.spec"),
    ]
    code = run(cmd)
    if code != 0:
        raise SystemExit(f"PyInstaller 失败，退出码 {code}")

    if onefile:
        print("[onefile] 追加单文件构建…")
        # 必须与 SciAgent.spec 的 datas/hiddenimports 保持一致：
        # roster.yaml 缺了会让 A9 编排器「无可用 worker」阻塞整条 DAG；
        # webview/clr_loader/pythonnet 是原生窗口的 .NET 依赖，静态分析抓不到。
        roster = ROOT / "apps" / "api" / "orchestration" / "vendor" / "roster.yaml"
        cmd = [
            sys.executable, "-m", "PyInstaller",
            "--noconfirm", "--clean", "--onefile",
            "--name", "SciAgent-onefile",
            "--icon", str(PKG / "sciagent.ico"),
            "--add-data", "apps/web/build;apps/web/build",
            "--collect-submodules", "uvicorn",
            "--collect-submodules", "apps",
            "--collect-submodules", "plugins",
            "--collect-submodules", "kb",
            "--collect-submodules", "tools",
            "--collect-submodules", "connectors",
            "--hidden-import", "anyio._backends._asyncio",
            "--hidden-import", "h11",
            "--hidden-import", "websockets",
            "--hidden-import", "webview.platforms.edgechromium",
            "--hidden-import", "webview.platforms.winforms",
            "--exclude-module", "tkinter",
            "--exclude-module", "matplotlib",
        ]
        if roster.is_file():
            cmd += [
                "--add-data",
                f"{roster};apps/api/orchestration/vendor",
            ]
        else:
            print(f"[onefile] ⚠ 缺少 {roster}，单文件版将缺 A9 roster")
        for pkg in ("webview", "clr_loader", "pythonnet"):
            cmd += ["--collect-all", pkg]
        cmd.append(str(ROOT / "launcher.py"))
        code = run(cmd)
        if code != 0:
            print("⚠ 单文件版构建失败（目录版仍可用）")


def smoke_test(port: int = 8931) -> bool:
    exe = DIST / "SciAgent" / "SciAgent.exe"
    if exe.is_file() is False:
        print(f"[smoke] 未找到 {exe}")
        return False

    data_dir = DIST / "_smoke_data"
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)

    print(f"[smoke] 启动 {exe.name} --headless --port {port}")
    proc = subprocess.Popen(
        [str(exe), "--headless", "--port", str(port), "--data-dir", str(data_dir)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=build_env(),
    )

    ok = False
    deadline = time.time() + 90
    url = f"http://127.0.0.1:{port}"
    while time.time() < deadline:
        if proc.poll() is not None:
            print("[smoke] 进程提前退出，日志：")
            log_file = data_dir / "logs" / "app.log"
            if log_file.is_file():
                print("\n".join(log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]))
            return False
        try:
            with urllib.request.urlopen(f"{url}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    ok = True
                    break
        except Exception:
            time.sleep(0.6)

    if ok:
        try:
            import re
            with urllib.request.urlopen(f"{url}/", timeout=3) as resp:
                body = resp.read(16000).decode("utf-8", "replace")
                cache_ctl = resp.headers.get("Cache-Control", "")
            has_ui = "<div id=\"root\">" in body
            no_store = "no-store" in cache_ctl
            # 解析 index.html 引用的 JS/CSS，逐个请求，避免"HTML 在、静态资源没打进包"的假通过
            assets = re.findall(r'(?:src|href)="(/(?:static|media)/[^"]+)"', body)
            missing = []
            for asset in assets:
                try:
                    with urllib.request.urlopen(f"{url}{asset}", timeout=3) as ar:
                        if ar.status != 200:
                            missing.append(f"{asset} → {ar.status}")
                except Exception as aexc:
                    missing.append(f"{asset} → {aexc}")
            print(f"[smoke] / → 200, 前端根节点={'有' if has_ui else '无'}")
            print(f"[smoke] Cache-Control → {cache_ctl or '(缺失)'} / no-store={'OK' if no_store else 'FAIL'}")
            print(f"[smoke] 静态资源 {len(assets)} 个, 缺失 {len(missing)} 个")
            for m in missing:
                print(f"[smoke]   ✗ {m}")
            print(f"[smoke] /healthz → 200")
            if not (has_ui and no_store and assets and not missing):
                ok = False
        except Exception as exc:
            print(f"[smoke] 前端检查失败：{exc}")
            ok = False

    try:
        proc.terminate()
        proc.wait(timeout=15)
    except Exception:
        proc.kill()
    shutil.rmtree(data_dir, ignore_errors=True)
    return ok


def report() -> None:
    target = DIST / "SciAgent"
    if not target.is_dir():
        return
    total = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
    exe = target / "SciAgent.exe"
    print("-" * 56)
    print(f"目录版：{target}")
    print(f"  启动器：{exe.relative_to(ROOT)}（{exe.stat().st_size / 1024:.0f} KB）")
    print(f"  总体积：{total / 1024 / 1024:.1f} MB")
    single = DIST / "SciAgent-onefile.exe"
    if single.is_file():
        print(f"单文件：{single.relative_to(ROOT)}（{single.stat().st_size / 1024 / 1024:.1f} MB）")
    print("-" * 56)


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 SciAgent 桌面应用")
    ap.add_argument("--onefile", action="store_true", help="额外构建单文件版")
    ap.add_argument("--skip-smoke", action="store_true", help="跳过冒烟验证")
    args = ap.parse_args()

    step_icon()
    step_check_web()
    step_clean()
    step_build(args.onefile)

    ok = True
    if not args.skip_smoke:
        ok = smoke_test()
        if not ok:
            print("冒烟验证未通过")
    report()
    if ok:
        print("构建完成：双击 dist\\SciAgent\\SciAgent.exe 即可运行")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
