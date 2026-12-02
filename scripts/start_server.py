"""SciAgent 本地一键启动（后端 API + 前端静态资源，同源单端口）。

用法：
    python scripts/start_server.py            # 默认 http://127.0.0.1:8000
    python scripts/start_server.py --port 9000 --no-reload

说明：
- 用 dev 环境跑 SQLite，不需要 Postgres/Redis；
- 同时开启「开发登录」与「演示执行器」，便于开箱即用；
- 前端产物由 FastAPI 直接托管，因此不存在跨域问题。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 加载 .env 文件
DOTENV_PATH = Path(__file__).parent.parent / ".env"
if DOTENV_PATH.is_file():
    try:
        import dotenv
        dotenv.load_dotenv(str(DOTENV_PATH), override=True)
    except ImportError:
        # 没有 python-dotenv 时采用简易方式
        with DOTENV_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key and value:
                        os.environ.setdefault(key, value)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def configure_env(args: argparse.Namespace) -> None:
    os.environ.setdefault("SCILOOP_ENV", "dev")
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # 强制使用本地 SQLite 数据库
    os.environ["SCILOOP_DATA_DIR"] = str(data_dir)
    os.environ["SCILOOP_DB_DSN"] = f"sqlite:///{(data_dir / 'local.db').as_posix()}"
    os.environ.setdefault("SCILOOP_TOKEN_SECRET", "local-dev-secret-change-me")
    os.environ.setdefault("SCILOOP_ALLOW_DEV_LOGIN", "1")

    if args.orchestrator:
        # A9 编排器模式：使用真实 LLM 拆解和派发
        os.environ.setdefault("SCILOOP_DEMO_EXECUTOR", "0")
        os.environ.setdefault("SCILOOP_ORCHESTRATOR", "1")
        print("→ A9 编排器模式已启用")
    else:
        # 演示执行器模式（默认）
        os.environ.setdefault("SCILOOP_DEMO_EXECUTOR", "1")
        os.environ.setdefault("SCILOOP_ORCHESTRATOR", "0")
        print("→ 演示执行器模式已启用（无需配置 LLM）")


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 SciAgent 本地服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-reload", action="store_true", help="关闭热重载")
    parser.add_argument("--orchestrator", action="store_true", help="启用 A9 编排器模式（使用真实 LLM 拆解和派发）")
    args = parser.parse_args()

    configure_env(args)

    try:
        import uvicorn
    except ImportError:
        print("缺少依赖：pip install -r requirements.txt", file=sys.stderr)
        return 1

    build = ROOT / "apps" / "web" / "build" / "index.html"
    if not build.is_file():
        print("⚠ 未检测到前端构建产物，/  将返回 503 提示。")
        print("  构建命令：cd apps/web && npm install --legacy-peer-deps && npm run build")

    print(f"→ SciAgent 启动中：http://{args.host}:{args.port}")
    print(f"→ API 文档：http://{args.host}:{args.port}/docs")
    uvicorn.run(
        "apps.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=not args.no_reload,
        reload_dirs=[str(ROOT / "apps" / "api")],
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
