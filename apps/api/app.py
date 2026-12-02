"""FastAPI 应用装配：错误处理、trace、CORS 白名单、健康检查、指标、路由挂载。

契约：§2.6 运维接口（/healthz、/metrics）、§0 统一错误体、§0.1 错误码表。
启动：SCILOOP_ENV=dev|ci|test uvicorn apps.api.app:create_app --factory
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .audit import AuditLog
from .config import settings
from .db import build_database
from .errors import ApiError, api_error_handler, unhandled_error_handler
from .events import EventBus, build_redis
from .routes import academic as academic_routes
from .routes import a2a as a2a_routes
from .routes import agents as agents_routes
from .routes import auth as auth_routes
from .routes import citations as citations_routes
from .routes import exports as exports_routes
from .routes import jobs as jobs_routes
from .routes import longrun as longrun_routes
from .routes import kb as kb_routes
from .routes import literature as literature_routes
from .routes import memory as memory_routes
from .routes import plugins as plugins_routes
from .routes import plot as plot_routes
from .routes import keywords as keywords_routes
from .routes import sandbox as sandbox_routes
from .openapi import register as register_openapi
from .routes import runs as runs_routes
from .routes import skills as skills_routes
from .routes import settings as settings_routes
from .routes import tasks as tasks_routes
from .routes import workspaces as workspaces_routes
from .routes import files as files_routes
from .services.jobs import JobService
from .services.runs import RunService
from .services.tasks import TaskService
from .services.academic_search import search_all
from .services.demo_executor import DemoExecutor, demo_enabled
from .orchestration import OrchestratorExecutor, orchestrator_enabled
from .services.llm import LLMClient
from .services.file_service import FileService
from plugins import PluginRuntime
from kb.service.citation import CitationService
from kb.service.export import ExportService
from kb.service.kb import KBService
from kb.service.literature import LiteratureService
from kb.memory.store import MemoryService

API_VERSION = "1.1"


def _hitl_gate_for(audit: AuditLog, db: Any = None) -> Callable[..., bool]:
    """HITL 门：high 风险必须持**有效授权单**，否则拒绝（fail-closed）。

    授权单流程：``POST /v1/plugins/{id}/hitl-request`` 申请 → 管理员
    ``POST /v1/plugins/hitl/{request_id}/decide`` 裁决 → 调用时带 ``hitl_request_id``。

    校验五项并**一次性消费**：租户、插件、工具、参数指纹、有效期。
    参数指纹是关键——否则「批准写 /tmp/a」的授权能被拿去写任意路径。
    消费用条件 UPDATE（``AND status='approved'``）保证并发下不会双花。
    """
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def _expired(value: Any) -> bool:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")) < \
                datetime.now(timezone.utc)
        except Exception:
            return True                      # 解析不了就按过期处理

    def _deny(tenant_id: str, request_id: str, why: str, **extra: Any) -> bool:
        audit.record_internal_error(
            uuid.uuid4().hex[:16], "hitl.gate",
            f"plugin_hitl 授权校验失败：{why} request={request_id or '-'} "
            f"{json.dumps(extra, ensure_ascii=False) if extra else ''}")
        return False

    def _gate(plugin_id: str, tool_name: str, risk: str, **ctx: Any) -> bool:
        if risk != "high":
            return True
        tenant_id = str(ctx.get("tenant_id") or "")
        request_id = str(ctx.get("request_id") or "")
        author = str(ctx.get("author") or "system")
        params_hash = str(ctx.get("params_hash") or "")
        if db is None or not (tenant_id and request_id and params_hash):
            return _deny(tenant_id, request_id, "缺少租户/授权单/参数指纹")

        rows = db.query(
            "SELECT * FROM plugin_hitl_grants WHERE tenant_id=? AND request_id=?",
            (tenant_id, request_id))
        if not rows:
            return _deny(tenant_id, request_id, "授权单不存在")
        grant = dict(rows[0])
        if str(grant.get("status")) != "approved":
            return _deny(tenant_id, request_id, f"授权单状态为 {grant.get('status')}")
        if str(grant.get("plugin_id")) != plugin_id:
            return _deny(tenant_id, request_id, "授权单属于其它插件",
                         want=grant.get("plugin_id"), got=plugin_id)
        if str(grant.get("tool_name")) != tool_name:
            return _deny(tenant_id, request_id, "授权单属于其它工具",
                         want=grant.get("tool_name"), got=tool_name)
        if str(grant.get("params_hash")) != params_hash:
            return _deny(tenant_id, request_id, "参数与授权时不一致")
        if _expired(grant.get("expires_at")):
            try:
                db.execute("UPDATE plugin_hitl_grants SET status='expired' "
                           "WHERE tenant_id=? AND request_id=? AND status='approved'",
                           (tenant_id, request_id))
            except Exception:
                pass
            return _deny(tenant_id, request_id, "授权单已过期")

        # 一次性消费：条件 UPDATE 是这里唯一的并发屏障
        try:
            used = db.execute(
                "UPDATE plugin_hitl_grants SET status='consumed', consumed_at=? "
                "WHERE tenant_id=? AND request_id=? AND status='approved'",
                (_now(), tenant_id, request_id))
        except Exception:
            return _deny(tenant_id, request_id, "消费授权单时数据库异常")
        if not used:
            return _deny(tenant_id, request_id, "授权单已被其它调用消费")

        audit.record(tenant_id, "plugin.hitl.consume", author, "plugin_hitl",
                     request_id, after={"plugin_id": plugin_id, "tool_name": tool_name})
        return True

    return _gate


def longrun_enabled(env: str) -> bool:
    """长任务开关：显式优先；否则仅 dev 默认开。

    ci/test 默认关——它们不该为了验证「8 小时任务」而多线程常驻。
    """
    raw = os.getenv("SCILOOP_LONGRUN")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return env.strip().lower() == "dev"


def _register_metrics(app: FastAPI) -> None:
    app.state.metrics = {"http_requests_total": 0, "http_errors_total": 0}


def _runtime_root() -> Path:
    """打包（PyInstaller）后资源在 _MEIPASS；源码运行时回到仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parents[2]


_PROJECT_ROOT = _runtime_root()
_WEB_BUILD_CANDIDATES = (
    _PROJECT_ROOT / "apps" / "web" / "build",
    _PROJECT_ROOT / "web" / "build",
)
# 归 API 所有的前缀：绝不能被 SPA 兜底吞掉
_API_PREFIXES = ("v1/", "a2a", ".well-known/", "docs", "redoc", "openapi.json",
                 "healthz", "metrics")

# 前端静态资源必须禁缓存：桌面端用 WebView2(private_mode=False) 持久化缓存，
# 旧版 index.html 会被长期保留，导致 EXE 已更新但窗口仍显示上一版界面。
_FRONTEND_EXACT = frozenset({
    "/", "/index.html", "/manifest.json", "/logo.svg",
    "/favicon.ico", "/service-worker.js", "/asset-manifest.json",
})
_FRONTEND_PREFIXES = ("/static/", "/media/")


_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _is_frontend_asset(path: str) -> bool:
    return path in _FRONTEND_EXACT or path.startswith(_FRONTEND_PREFIXES)


def _find_web_build() -> Path | None:
    for cand in _WEB_BUILD_CANDIDATES:
        if (cand / "index.html").is_file():
            return cand
    return None


def _mount_web(app: FastAPI) -> None:
    """把构建好的前端挂到同源根路径，避免 CORS 与双端口部署。"""
    root = _find_web_build()
    if root is None:
        @app.get("/", include_in_schema=False)
        def _no_build() -> Any:
            return JSONResponse(status_code=503, content={
                "status": "frontend_not_built",
                "hint": "cd apps/web && npm install --legacy-peer-deps && npm run build",
                "api_docs": "/docs",
            })
        return

    static_dir = root / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    media_dir = root / "media"
    if media_dir.is_dir():
        app.mount("/media", StaticFiles(directory=str(media_dir)), name="media")

    index_file = root / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa(full_path: str) -> Any:
        # API 命名空间下的未知路径必须如实 404，不能返回 index.html
        if full_path.startswith(_API_PREFIXES):
            return JSONResponse(status_code=404, content={
                "error": {"code": "NOT_FOUND", "message": "接口不存在"}})
        if full_path:
            candidate = (root / full_path).resolve()
            try:
                candidate.relative_to(root.resolve())
            except ValueError:
                return JSONResponse(status_code=404, content={
                    "error": {"code": "NOT_FOUND", "message": "资源不存在"}})
            if candidate.is_file():
                return FileResponse(candidate, headers=_NO_STORE_HEADERS)
        return FileResponse(index_file, headers=_NO_STORE_HEADERS)



def create_app(db: Any = None, bus: EventBus | None = None, audit: AuditLog | None = None) -> FastAPI:
    @asynccontextmanager
    async def _lifespan(application: FastAPI):
        yield
        executor = getattr(application.state, "demo_executor", None)
        if executor is not None:
            executor.stop()
        # MCP 是子进程，退出必须收掉，否则会留孤儿进程
        plugins_rt = getattr(application.state, "plugins", None)
        if plugins_rt is not None and hasattr(plugins_rt, "close_mcp"):
            try:
                plugins_rt.close_mcp()
            except Exception:
                pass
        # 长任务是独立线程，退出前必须发停止信号，否则进程挂着不退
        longrun_rt = getattr(application.state, "longrun", None)
        if longrun_rt is not None and hasattr(longrun_rt, "shutdown"):
            try:
                longrun_rt.shutdown()
            except Exception:
                pass

    app = FastAPI(
        title="SciLoop Platform API",
        version=API_VERSION,
        description="A3 平台后端：运行时 API / 任务服务 / 作业队列 / KB / 文献 / 引用 / 导出 / 记忆 / 插件",
        lifespan=_lifespan,
    )

    database = db if db is not None else build_database()
    from .schema import initialize_all
    initialize_all(database)
    event_bus = bus if bus is not None else EventBus(database, redis_client=build_redis())
    audit_log = audit if audit is not None else AuditLog(database, bus=event_bus)

    app.state.db = database
    app.state.bus = event_bus
    app.state.audit = audit_log
    app.state.runs = RunService(database, event_bus, audit_log)
    app.state.tasks = TaskService(database, event_bus, audit_log)
    app.state.jobs = JobService(database, event_bus, audit_log)
    app.state.kb = KBService(database)
    app.state.literature = LiteratureService(database)
    app.state.citation = CitationService(database)
    jobs_for_export = JobService(database, event_bus, audit_log)

    def _enqueue_export(kind: str, params: dict) -> str:
        return jobs_for_export.submit("system", kind, params)["job_id"]

    app.state.export = ExportService(database, submit_job=_enqueue_export)
    app.state.memory = MemoryService(database, audit=audit_log.record)
    app.state.plugins = PluginRuntime(
        database, emit=event_bus.append, hitl_gate=_hitl_gate_for(audit_log, database))
    # A2A 服务端：让外部 Agent 发现并调用本平台（与 MCP 方向相反，别混）
    from .a2a import A2AService
    app.state.a2a = A2AService(database, event_bus, app.state.runs)

    # 多轮追问：复用 run 的证据池，不重新检索
    from .services.followup import FollowupService
    app.state.followups = FollowupService(
        database, event_bus, app.state.runs,
        llm_factory=lambda: LLMClient.from_settings())

    # 长任务：独立线程 + 心跳 + 可取消。dev 默认开，ci/test 默认关（测试不陪睡）
    app.state.longrun = None
    app.state.longrun_mode = "off"
    if longrun_enabled(settings.env):
        from .longrun.worker import LongRunWorker
        app.state.longrun = LongRunWorker(database, event_bus, audit_log)
        app.state.longrun_mode = "on"
    app.state.file_service = FileService(database, audit_log, settings)
    _register_metrics(app)

    # 执行器：A9 编排引擎优先（真实拆解/派发/节点执行），演示执行器退为兜底
    app.state.demo_executor = None
    app.state.executor_mode = "none"
    if orchestrator_enabled(settings.env):
        executor = OrchestratorExecutor(
            database, event_bus, app.state.runs, settings.env,
            llm_factory=lambda: LLMClient.from_settings(),
            search_fn=lambda q, n=5: search_all(q, limit=n),
            file_service=app.state.file_service,
            plugins=app.state.plugins,
            memory=app.state.memory)
        executor.start()
        app.state.demo_executor = executor      # 同一属性名，lifespan 里统一 stop()
        app.state.executor_mode = "a9-orchestrator"
    elif demo_enabled(settings.env):
        # 每次取最新配置：用户在界面里填完 key 后无需重启即可生效
        executor = DemoExecutor(
            database, event_bus, app.state.runs, settings.env,
            llm_factory=lambda: LLMClient.from_settings(),
            search_fn=lambda q, n=5: search_all(q, limit=n))
        executor.start()
        app.state.demo_executor = executor
        app.state.executor_mode = "demo"

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),  # 白名单，禁止 "*"
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "Last-Event-ID"],
    )

    @app.middleware("http")
    async def trace_and_count(request: Request, call_next):
        request.state.trace_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:16]
        started = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - started
        app.state.metrics["http_requests_total"] += 1
        if response.status_code >= 400:
            app.state.metrics["http_errors_total"] += 1
        response.headers["X-Request-Id"] = request.state.trace_id
        response.headers["X-Elapsed-Ms"] = f"{elapsed * 1000:.1f}"
        # WebView2/浏览器不得缓存前端资源：否则桌面 EXE 升级后窗口仍加载
        # 缓存里的旧 index.html（引用已被删除的旧 hash JS），界面看起来没变化。
        if _is_frontend_asset(request.url.path):
            for key, value in _NO_STORE_HEADERS.items():
                response.headers[key] = value
        return response

    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)

    app.include_router(a2a_routes.router)
    app.include_router(agents_routes.router)
    app.include_router(auth_routes.router)
    app.include_router(settings_routes.router)
    app.include_router(workspaces_routes.router)
    app.include_router(files_routes.router)
    app.include_router(academic_routes.router)
    app.include_router(runs_routes.router)
    app.include_router(tasks_routes.router)
    app.include_router(jobs_routes.router)
    app.include_router(longrun_routes.router)
    app.include_router(kb_routes.router)
    app.include_router(literature_routes.router)
    app.include_router(citations_routes.router)
    app.include_router(exports_routes.router)
    app.include_router(memory_routes.router)
    app.include_router(plugins_routes.router)
    app.include_router(skills_routes.router)
    app.include_router(plot_routes.router)
    app.include_router(keywords_routes.router)
    app.include_router(sandbox_routes.router)
    register_openapi(app)

    @app.get("/healthz", tags=["ops"])
    def healthz():
        checks: dict[str, Any] = {}
        ok = True
        try:
            database.query("SELECT 1")
            checks["db"] = {"ok": True, "backend": settings.backend}
        except Exception as exc:  # pragma: no cover - 故障路径
            ok = False
            checks["db"] = {"ok": False, "error": type(exc).__name__}
        checks["event_bus"] = {"ok": True, "backend": "redis" if event_bus.redis else "db"}
        checks["publish_failures"] = event_bus.publish_failures
        checks["executor"] = {"mode": getattr(app.state, "executor_mode", "none")}
        checks["longrun"] = {"mode": getattr(app.state, "longrun_mode", "off")}
        checks["version"] = API_VERSION
        return JSONResponse(status_code=200 if ok else 503,
                            content={"status": "ok" if ok else "fail", "checks": checks})

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    def metrics():
        m = app.state.metrics
        lines = [
            "# HELP sciloop_http_requests_total Total HTTP requests",
            "# TYPE sciloop_http_requests_total counter",
            f"sciloop_http_requests_total {m['http_requests_total']}",
            "# HELP sciloop_http_errors_total HTTP responses with status >= 400",
            "# TYPE sciloop_http_errors_total counter",
            f"sciloop_http_errors_total {m['http_errors_total']}",
            "# HELP sciloop_sse_publish_failures_total Redis Stream publish failures",
            "# TYPE sciloop_sse_publish_failures_total counter",
            f"sciloop_sse_publish_failures_total {event_bus.publish_failures}",
        ]
        try:
            depth = database.scalar("SELECT COUNT(*) FROM run_events") or 0
            lines += ["# HELP sciloop_run_events_rows Authoritative event log rows",
                      "# TYPE sciloop_run_events_rows gauge",
                      f"sciloop_run_events_rows {depth}"]
            lines += ["# HELP sciloop_event_bytes Estimated event log bytes",
                      "# TYPE sciloop_event_bytes gauge",
                      f"sciloop_event_bytes {event_bus.estimated_bytes()}"]
        except Exception:  # pragma: no cover
            pass
        return "\n".join(lines) + "\n"

    _mount_web(app)
    return app
