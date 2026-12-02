"""SciAgent 桌面应用入口（原生窗口，非浏览器）。

形态：PyInstaller 打包后双击 → 后台线程跑 FastAPI → WebView2 原生窗口载入控制台。
不依赖 Chrome/Edge 浏览器外壳：用的是系统自带的 WebView2 运行时（Win10/11 预装）。
窗口关闭即停止服务并退出进程。

命令行（调试用）：
    SciAgent.exe                 # 原生窗口
    SciAgent.exe --browser       # 退回默认浏览器（排查 WebView2 问题时用）
    SciAgent.exe --port 9000 --data-dir D:\\SciAgentData
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import logging
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

APP_NAME = "SciAgent"
WINDOW_TITLE = "SciAgent · 科研多智能体协同平台"
DEFAULT_PORT = 8000
WINDOW_SIZE = (1480, 960)
MIN_WINDOW = (1024, 700)


# ---------------------------------------------------------------- 运行目录
class JsBridge:
    """暴露给前端的少量原生能力：**只有「选一个目录」这一件事**。

    为什么不做一个能列目录的 HTTP 接口：那等于把本机目录树变成可枚举的 API，
    攻击面比「用户点一下系统对话框」大得多。这里只返回用户亲手选中的那一个路径，
    取消/异常一律返回空串，前端退回手填。

    pywebview 注入的桥只在原生窗口里存在；浏览器模式下前端拿不到，
    会提示「请手动填写绝对路径」——不假装能用。
    """

    def choose_folder(self, initial: str = "") -> str:
        try:
            import webview

            windows = getattr(webview, "windows", []) or []
            if not windows:
                return ""
            picked = windows[0].create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=str(initial or ""),
                allow_multiple=False,
            )
        except TypeError:
            # 老版本 pywebview 不认 directory=，退一步不给初始目录
            try:
                picked = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG)
            except Exception:
                return ""
        except Exception:
            return ""
        if not picked:
            return ""
        if isinstance(picked, (list, tuple)):
            return str(picked[0]) if picked else ""
        return str(picked)


def default_data_dir() -> Path:
    base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
    if base:
        return Path(base) / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def ensure_secret(data_dir: Path) -> str:
    """令牌密钥持久化：重启后旧 token 仍有效，避免每次重登。"""
    path = data_dir / "token.secret"
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_urlsafe(48)
    path.write_text(value, encoding="utf-8")
    return value


def build_stamp() -> str:
    """前端构建产物的内容指纹。

    桌面端用 WebView2(private_mode=False) 保留 localStorage，浏览器会把
    index.html 也一起缓存住。EXE 升级后若 URL 不变，窗口仍加载旧页面，
    表现为「打包了新界面但看起来没改」。给入口 URL 带上构建指纹即可让
    每次升级都命中新的缓存键，同时保留用户数据目录。
    """
    roots = [Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))]
    roots.append(Path(__file__).resolve().parent)
    for root in roots:
        for rel in ("apps/web/build/index.html", "web/build/index.html"):
            candidate = root / rel
            if candidate.is_file():
                try:
                    return hashlib.sha256(candidate.read_bytes()).hexdigest()[:12]
                except OSError:
                    pass
    # 找不到产物时退化为按天变化的戳，仍好过完全不加
    return time.strftime("%Y%m%d")


def pick_port(preferred: int) -> int:
    for candidate in range(preferred, preferred + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise SystemExit(f"找不到可用端口（从 {preferred} 起试了 40 个）")


def read_ui_port(data_dir: Path) -> int | None:
    """上次成功监听的端口。

    WebView2 的 localStorage 按「scheme://host:port」隔离：端口每次随机变，
    用户登录态、当前会话就跟着丢，表现为「刚登录又提示凭证失效」。
    把端口落盘并在下次启动时优先复用，origin 才稳定。
    """
    try:
        value = int((data_dir / "ui.port").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return value if 1024 <= value <= 65535 else None


def write_ui_port(data_dir: Path, port: int) -> None:
    try:
        (data_dir / "ui.port").write_text(str(port), encoding="utf-8")
    except OSError:
        pass  # 端口复用只是体验优化，写不进去不影响启动


def _load_dotenv_file() -> None:
    """启动最早期加载 .env，把模型/API 密钥注入 os.environ（仅补全缺失项）。

    桌面端打包后没有 shell 帮我们 source .env，若不在启动时手动加载，
    SHUSHENG_API_KEY / SCILOOP_LLM_* 读不到，编排器会静默回落到离线模式
    （read/write 抽不到论断、review 只能出模板正文）。

    查找顺序（先命中先停）：EXE 同目录 → PyInstaller _MEIPASS → launcher 所在目录 → 当前目录。
    已存在的环境变量不被覆盖（显式 export 优先）。
    """
    candidates: list[Path] = []
    try:
        candidates.append(Path(sys.executable).resolve().parent / ".env")
    except Exception:
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / ".env")
    try:
        candidates.append(Path(__file__).resolve().parent / ".env")
    except Exception:
        pass
    candidates.append(Path.cwd() / ".env")

    seen: set[Path] = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("export "):
                        line = line[len("export "):].strip()
                    if "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                        value = value[1:-1]
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError:
            continue


def configure_env(data_dir: Path, host: str = "127.0.0.1") -> None:
    # 令牌密钥必须区分「进程环境显式注入」与「.env 文件里的默认值」：
    # 之前 .env 里写了 SCILOOP_TOKEN_SECRET=dev-only-...，而 _load_dotenv_file 只补缺失项，
    # 于是下面这行 setdefault 永远命中不了持久化密钥，服务端改用公开常量验签。
    # 后果：① 换版本/换 .env 后，用户浏览器里用旧密钥签发的 token 全部 401，
    # UI 卡在「加载失败：登录凭证无效或已过期」而无法自愈；② 公开常量可被伪造 token。
    # 规则：进程环境显式给了就用它；否则一律用数据目录里持久化的 token.secret。
    external_secret = os.environ.get("SCILOOP_TOKEN_SECRET", "").strip()
    _load_dotenv_file()  # 必须在设置默认 env 之前，让 .env 里的模型配置生效
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = (data_dir / "sciagent.db").as_posix()
    os.environ.setdefault("SCILOOP_ENV", "dev")
    # 让后端把 config.json 也放在同一个数据目录（模型/API 配置）
    os.environ.setdefault("SCILOOP_DATA_DIR", str(data_dir))
    os.environ.setdefault("SCILOOP_DB_DSN", f"sqlite:///{db_path}")
    os.environ["SCILOOP_TOKEN_SECRET"] = external_secret or ensure_secret(data_dir)
    # 开发登录（免密）只在**环回地址**上开：桌面版是单人本地应用，
    # 一旦有人用 --host 0.0.0.0 分享出去，免密登录就等于把数据目录对外开放。
    # 显式设了 SCILOOP_ALLOW_DEV_LOGIN 的（自建部署）尊重用户的选择，不覆盖。
    if _is_loopback(host):
        os.environ.setdefault("SCILOOP_ALLOW_DEV_LOGIN", "1")
    else:
        os.environ.pop("SCILOOP_ALLOW_DEV_LOGIN", None)
    # 桌面端默认用 A9 编排引擎：真实拆解 / 派发 / 节点执行 / 产物。
    # 演示执行器仅作为兜底（SCILOOP_ORCHESTRATOR=0 时才接管）。
    os.environ.setdefault("SCILOOP_ORCHESTRATOR", "1")
    os.environ.setdefault("SCILOOP_DEMO_EXECUTOR", "1")
    os.environ.setdefault("SCILOOP_STREAM_MAXLEN", "5000")


def _is_loopback(host: str) -> bool:
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "localhost", "::1", "127.0.0.x")


# ---------------------------------------------------------------- 输出 / 报错
def setup_console() -> None:
    """窗口模式下 sys.std* 为 None：先兜成 devnull，否则 print/logging 会二次崩溃。"""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    if os.name == "nt":
        try:
            os.system("chcp 65001 >nul")
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def setup_logging(data_dir: Path) -> logging.Logger:
    """窗口模式没有控制台，日志必须落文件，便于用户反馈问题。"""
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("sciagent")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.FileHandler(log_dir / "app.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    return logger


def fatal(message: str) -> None:
    """无控制台时用系统弹窗告知，避免"双击没反应"。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, message, f"{APP_NAME} 启动失败", 0x10)
    except Exception:
        print(message, file=sys.stderr)


# ---------------------------------------------------------------- 服务线程
def wait_until_ready(url: str, timeout: float = 45.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ConnectionError):
            pass
        time.sleep(0.3)
    return False


def start_server(app, host: str, port: int):
    import uvicorn

    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    return server, thread


def serve_in_browser(base_url: str, server, thread) -> int:
    """无原生窗口时的退路：开默认浏览器，进程随服务存活。"""
    webbrowser.open(base_url)
    try:
        thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        thread.join(timeout=8)
    return 0


# ---------------------------------------------------------------- 主流程
def main() -> int:
    setup_console()
    parser = argparse.ArgumentParser(description="SciAgent 桌面应用")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None, help=f"默认复用上次端口，否则 {DEFAULT_PORT}")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--browser", action="store_true", help="用默认浏览器打开（排查 WebView2 问题）")
    parser.add_argument("--headless", action="store_true", help="只起服务，不建窗口（冒烟测试用）")
    parser.add_argument("--run", default=None, help="启动后直接打开指定 run_id")
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()
    configure_env(data_dir, args.host)
    log = setup_logging(data_dir)

    port = pick_port(args.port or read_ui_port(data_dir) or DEFAULT_PORT)
    write_ui_port(data_dir, port)
    if not _is_loopback(args.host):
        log.warning("绑定在 %s：已关闭免密开发登录，远程访问需要自行签发 token",
                    args.host)
    base_url = f"http://{args.host}:{port}"
    stamp = build_stamp()
    # 缓存穿透：v=<构建指纹> 让升级后的 EXE 必然加载新的 index.html
    query = f"v={stamp}" + (f"&run={args.run}" if args.run else "")
    window_url = f"{base_url}/?{query}"
    log.info("启动 %s，地址 %s，构建指纹 %s，数据目录 %s", APP_NAME, base_url, stamp, data_dir)

    try:
        from apps.api.app import create_app
    except Exception as exc:
        log.exception("依赖加载失败")
        fatal(f"依赖加载异常：{exc}\n\n详情见：{data_dir / 'logs' / 'app.log'}")
        return 1

    try:
        app = create_app()
    except Exception as exc:
        log.exception("应用初始化失败")
        fatal(f"应用初始化失败：{exc}\n\n详情见：{data_dir / 'logs' / 'app.log'}")
        return 1

    server, server_thread = start_server(app, args.host, port)

    if not wait_until_ready(f"{base_url}/healthz"):
        log.error("服务启动超时")
        fatal(f"服务未能按时启动。\n\n请查看日志：{data_dir / 'logs' / 'app.log'}")
        server.should_exit = True
        return 1
    log.info("服务就绪")

    # ---- 打开界面：优先原生窗口 ----
    if args.headless:
        try:
            while not server.should_exit:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        server.should_exit = True
        server_thread.join(timeout=8)
        return 0

    if args.browser:
        return serve_in_browser(window_url, server, server_thread)

    try:
        import webview
    except Exception as exc:
        log.warning("pywebview 不可用，退回浏览器：%s", exc)
        fatal(f"原生窗口组件不可用（{exc}），已改用浏览器打开。")
        return serve_in_browser(window_url, server, server_thread)

    window = webview.create_window(
        WINDOW_TITLE,
        window_url,
        width=WINDOW_SIZE[0],
        height=WINDOW_SIZE[1],
        min_size=MIN_WINDOW,
        background_color="#f1f5f9",
        text_select=True,
        js_api=JsBridge(),
    )

    def on_closed() -> None:
        log.info("窗口关闭，停止服务")
        server.should_exit = True

    window.events.closed += on_closed

    try:
        # private_mode=False：保留 localStorage，否则每次启动都要重新登录、运行列表丢失
        webview.start(gui="edgechromium", private_mode=False, debug=False)
    except Exception as exc:
        log.exception("WebView2 窗口启动失败")
        fatal(f"原生窗口启动失败（{exc}），已改用浏览器打开。")
        return serve_in_browser(window_url, server, server_thread)
    finally:
        server.should_exit = True

    server_thread.join(timeout=8)
    log.info("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
