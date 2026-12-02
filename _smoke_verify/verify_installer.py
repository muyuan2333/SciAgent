"""安装包真机验证：静默安装 → 启动装好的程序 → 访问接口 → 静默卸载 → 检查数据没被删。

不读日志、不靠肉眼看进度条，全部走进程与 HTTP：

    python _smoke_verify/verify_installer.py
    python _smoke_verify/verify_installer.py --target F:\\sciagent_it\\app

为什么要验证卸载后数据还在：用户的研究数据在 %LOCALAPPDATA%\\SciAgent，
**卸载不该删数据**——这条如果错了，等于一键删库。
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


def free_port(preferred: int = 8951) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("找不到空闲端口")


def pick_setup() -> Path:
    found = sorted(DIST.glob("SciAgent-Setup-*.exe"), key=lambda p: p.stat().st_mtime)
    if not found:
        raise SystemExit(f"{DIST} 下没有 SciAgent-Setup-*.exe，先跑 packaging/build_installer.py")
    return found[-1]


def run(cmd: list[str], timeout: int = 600) -> int:
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)
    return proc.returncode


def http_ok(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 300, str(resp.status)
    except urllib.error.HTTPError as exc:
        return False, str(exc.code)
    except Exception as exc:
        return False, type(exc).__name__


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", default=None)
    ap.add_argument("--target", default=None, help="安装目录；默认装在临时目录下")
    ap.add_argument("--keep", action="store_true", help="验证完不卸载（排查用）")
    args = ap.parse_args()

    setup = Path(args.setup) if args.setup else pick_setup()
    if not setup.is_file():
        raise SystemExit(f"安装包不存在：{setup}")
    target = Path(args.target) if args.target else Path(
        os.getenv("TEMP") or ".").resolve() / "sciagent_installer_check"
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)

    data_dir = Path(os.getenv("LOCALAPPDATA") or os.path.expanduser("~")) / "SciAgent"
    data_before = data_dir.exists()

    print(f"[installer] 安装包 {setup.name} ({setup.stat().st_size/1024/1024:.1f} MB)")
    print(f"[installer] 目标目录 {target}")

    # 1. 静默安装（不发快捷方式，避免污染桌面）
    code = run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                "/NOICONS", f"/DIR={target}", f"/LOG={target.parent / 'install.log'}"])
    if code != 0:
        print(f"安装失败，退出码 {code}；日志见 {target.parent / 'install.log'}")
        return 1

    exe = target / "SciAgent.exe"
    unins = target / "unins000.exe"
    files = list(target.rglob("*"))
    n_files = sum(1 for f in files if f.is_file())
    assert exe.is_file(), f"安装完没有启动器：{exe}"
    assert unins.is_file(), "安装完没有卸载器 unins000.exe"
    assert n_files > 1000, f"文件数异常：{n_files}"
    print(f"[installer] 安装完成：{n_files} 个文件，含卸载器")

    # 2. 启动装好的程序，确认能真的服务
    port = free_port()
    proc = subprocess.Popen([str(exe), "--headless", "--port", str(port)],
                            cwd=str(target), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    ready = False
    for _ in range(90):
        if proc.poll() is not None:
            break
        ok, _ = http_ok(f"{base}/healthz")
        if ok:
            ready = True
            break
        time.sleep(1)
    if not ready:
        proc.kill()
        print("启动装好的程序后 /healthz 一直不通")
        return 1
    root_ok, root_code = http_ok(f"{base}/")
    print(f"[installer] 启动成功：/healthz 200，/ → {root_code}")
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
    assert root_ok, "首页打不开"

    if args.keep:
        print(f"[installer] --keep：保留安装目录 {target}")
        return 0

    # 3. 静默卸载
    code = run([str(unins), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])
    time.sleep(2)
    leftover = [p for p in target.rglob("*") if p.is_file()] if target.exists() else []
    assert not leftover, f"卸载后仍残留 {len(leftover)} 个文件，例如 {leftover[:3]}"
    print("[installer] 卸载完成，安装目录已清空")

    # 4. 用户数据不能被卸载删掉（这条错了等于一键删库）
    if data_before:
        assert data_dir.exists(), f"卸载把用户数据删了：{data_dir}"
        print(f"[installer] 用户数据保留：{data_dir}")
    else:
        print("[installer] 本机此前没有用户数据目录（跳过保留检查）")

    print("INSTALLER_VERIFY=PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
