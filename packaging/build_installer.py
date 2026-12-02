"""一键打 Windows 安装包（Inno Setup 6）。

用法：
    python packaging/build_installer.py
    python packaging/build_installer.py --iscc "D:\\Inno Setup 6\\ISCC.exe"

做的事：找 ISCC → 编译 packaging/installer.iss → 校验产物 → 打印大小。

为什么单独一个脚本而不是塞进 build_exe.py：
`build_exe.py` 只负责「产物目录」，安装包是分发形态，二者可以独立重打
（比如只改了 .iss 里的文案，不必重新 PyInstaller 一遍）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ISS = ROOT / "packaging" / "installer.iss"
PAYLOAD = ROOT / "dist" / "SciAgent"
DIST = ROOT / "dist"

#: 常见安装位置；也支持 INNO_ISCC 环境变量覆盖（CI 里用得上）
CANDIDATES = (
    r"D:\Inno Setup 6\ISCC.exe",
    r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    r"C:\Program Files\Inno Setup 6\ISCC.exe",
    r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe",
)


def find_iscc(explicit: str | None = None) -> str:
    if explicit:
        if not Path(explicit).is_file():
            raise SystemExit(f"指定的 ISCC 不存在：{explicit}")
        return explicit
    env = (os.getenv("INNO_ISCC") or "").strip()
    if env and Path(env).is_file():
        return env
    for path in CANDIDATES:
        if Path(path).is_file():
            return path
    which = shutil.which("ISCC") or shutil.which("iscc")
    if which:
        return which
    raise SystemExit(
        "找不到 Inno Setup 的 ISCC.exe。装一个 Inno Setup 6，"
        "或用 --iscc 指定路径，或设置环境变量 INNO_ISCC。"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iscc", default=None, help="ISCC.exe 路径")
    args = ap.parse_args()

    if not PAYLOAD.is_dir():
        raise SystemExit(f"找不到待打包的目录：{PAYLOAD}（先跑 packaging/build_exe.py）")
    exe = PAYLOAD / "SciAgent.exe"
    if not exe.is_file():
        raise SystemExit(f"产物目录里没有启动器：{exe}")

    iscc = find_iscc(args.iscc)
    print(f"[installer] ISCC: {iscc}")
    print(f"[installer] 载荷: {PAYLOAD} ({_size_mb(PAYLOAD):.1f} MB)")

    proc = subprocess.run(
        [iscc, "/Qp", str(ISS)],
        cwd=str(ROOT),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        # Inno 的报错都在 stdout 里，原样贴出来才好定位是哪一行 .iss 写错了
        print(out[-3000:])
        raise SystemExit(f"编译失败，退出码 {proc.returncode}")

    built = sorted(DIST.glob("SciAgent-Setup-*.exe"), key=lambda p: p.stat().st_mtime)
    if not built:
        print(out[-2000:])
        raise SystemExit("编译返回成功，但 dist 下没有 Setup-*.exe —— 不当作成功")
    setup = built[-1]
    print(f"[installer] 完成：{setup}")
    print(f"[installer] 体积：{setup.stat().st_size / 1024 / 1024:.1f} MB")
    return 0


def _size_mb(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return total / 1024 / 1024


if __name__ == "__main__":
    sys.exit(main())
