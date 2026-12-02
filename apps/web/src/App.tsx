import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api, currentSession, Session, DEFAULT_WORKSPACE_ID, Workspace } from './api/client';
import { useRunStream } from './hooks/useRunStream';
import { LeftSidebar } from './components/LeftSidebar';
import { ChatArea } from './components/ChatArea';
import { FileExplorer } from './components/FileExplorer';
import {SettingsDialog} from './components/SettingsDialog';

import './index.css';

interface RunMeta {
  id: string;
  goal: string;
  created_at: string;
  status: string;
  /** 工作空间归属；旧版本 localStorage 里没有这个字段 → 视为默认空间 */
  workspace_id?: string;
}

const WORKSPACE_KEY = 'sciagent.workspace';

function loadWorkspaceId(): string {
  try {
    return localStorage.getItem(WORKSPACE_KEY) ?? DEFAULT_WORKSPACE_ID;
  } catch {
    return DEFAULT_WORKSPACE_ID;
  }
}

function saveWorkspaceId(id: string) {
  try {
    localStorage.setItem(WORKSPACE_KEY, id);
  } catch {
    /* 配额满则忽略：下次仍回落默认空间 */
  }
}

function loadRuns(): RunMeta[] {
  try {
    const raw = localStorage.getItem('sciagent.runs');
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr.slice(0, 30) : [];
  } catch {
    return [];
  }
}

function saveRuns(runs: RunMeta[]) {
  try {
    localStorage.setItem('sciagent.runs', JSON.stringify(runs.slice(0, 30)));
  } catch {
    /* 配额满则忽略 */
  }
}

/** 执行器身份：把后端 healthz 返回的原始 mode 翻译成可读标签。 */
function executorLabel(mode: string): string {
  if (mode === 'a9-orchestrator') return 'A9 编排引擎';
  if (mode === 'demo') return '演示执行器';
  if (!mode || mode === 'none') return '检测中…';
  if (mode === 'unknown') return '未知';
  return mode;
}

/**
 * 可靠聚焦对话输入框：优先稳定 id，其次 <main> 内 textarea；
 * 带几次重试以适配「清空 activeRunId 后输入框异步挂载」的场景。
 * 不再使用 placeholder 文本查询。
 */
function focusComposer(): void {
  let done = false;
  const tryFocus = () => {
    if (done) return;
    const el =
      (document.getElementById('sciagent-chat-input') as HTMLTextAreaElement | null) ||
      document.querySelector<HTMLTextAreaElement>('main textarea');
    if (el) {
      done = true;
      el.focus();
    }
  };
  tryFocus();
  [0, 60, 180, 360].forEach((d) => window.setTimeout(tryFocus, d));
}

/** 模型配置状态：检测失败必须能被看见，不能一直挂在「检测中…」。 */
type LlmStatus = 'checking' | 'ready' | 'unconfigured' | 'error';

function LlmStatusChip({ status, onOpen }: { status: LlmStatus; onOpen: () => void }) {
  const dot =
    status === 'ready'
      ? 'bg-emerald-500'
      : status === 'unconfigured'
      ? 'bg-amber-500'
      : status === 'error'
      ? 'bg-rose-500'
      : 'bg-slate-300 animate-pulse';
  const label =
    status === 'ready'
      ? '已配置'
      : status === 'unconfigured'
      ? '未配置'
      : status === 'error'
      ? '检测失败'
      : '检测中…';
  const hint =
    status === 'error'
      ? '无法读取模型配置（多为登录凭证失效或后端不可达），点击打开设置'
      : '模型配置：点击打开设置';
  return (
    <button
      type="button"
      onClick={onOpen}
      title={hint}
      className="flex items-center gap-1.5 rounded-md px-1.5 py-1 hover:bg-slate-50"
    >
      <span className={`h-2 w-2 rounded-full ${dot}`} />
      <span className="text-slate-400">模型</span>
      <span className={`font-medium ${status === 'error' ? 'text-rose-600' : 'text-slate-700'}`}>{label}</span>
    </button>
  );
}

export default function App() {
  const [session, setSession] = useState<Session | null>(currentSession());
  const [bootError, setBootError] = useState<string | null>(null);
  const [booting, setBooting] = useState(true);

  const [runs, setRuns] = useState<RunMeta[]>(loadRuns());
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  // 追问产出文件后自增，用来让右侧「本轮产物」重新拉取
  const [artTick, setArtTick] = useState(0);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [currentWorkspaceId, setCurrentWorkspaceId] = useState<string>(loadWorkspaceId());
  const [autoScroll, setAutoScroll] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [llmStatus, setLlmStatus] = useState<LlmStatus>('checking');
  const [llmProbe, setLlmProbe] = useState(0);
  const [executorMode, setExecutorMode] = useState<string>('none');

  const stream = useRunStream(session ? activeRunId : null);

  // ---- 会话引导：同源自托管场景直接签发开发令牌 ----
  const bootstrap = useCallback(async () => {
    setBooting(true);
    setBootError(null);
    try {
      const s = await api.ensureSession(true);
      setSession(s);
    } catch (e: any) {
      setBootError(e?.message ?? '登录失败');
    } finally {
      setBooting(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const s = await api.ensureSession();
        if (!cancelled) setSession(s);
      } catch (e: any) {
        if (!cancelled) setBootError(e?.message ?? '登录失败');
      } finally {
        if (!cancelled) setBooting(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    saveRuns(runs);
  }, [runs]);

  // ---- 工作空间：切换后 run / 文件 / 记忆都只看该空间 ----
  const refreshWorkspaces = useCallback(() => {
    api
      .listWorkspaces()
      .then((res) => setWorkspaces(res.items || []))
      .catch(() => {
        /* 拉不到只影响切换器列表，不阻断主流程 */
      });
  }, []);

  useEffect(() => {
    if (!session) return;
    refreshWorkspaces();
  }, [session, refreshWorkspaces]);

  useEffect(() => {
    if (!session) return;
    let cancelled = false;
    api.listRuns(currentWorkspaceId, 200).then((result) => {
      if (cancelled) return;
      const restored = result.items.map((run) => ({
        id: run.run_id,
        goal: run.goal,
        created_at: run.created_at,
        status: run.status,
        workspace_id: run.workspace_id,
      }));
      setRuns((previous) => [
        ...restored,
        ...previous.filter((run) => !restored.some((item) => item.id === run.id)),
      ]);
    }).catch(() => {
      // 已保存的本地列表仍可浏览，连接恢复后重新打开界面即可同步。
    });
    return () => { cancelled = true; };
  }, [session, currentWorkspaceId]);

  const handleSelectWorkspace = useCallback((workspaceId: string) => {
    setCurrentWorkspaceId(workspaceId);
    saveWorkspaceId(workspaceId);
    // 切空间必须清掉当前 run：否则中间区显示的是别的空间的运行，
    // 用户会以为「这个空间里怎么有这个课题的记录」。
    setActiveRunId(null);
  }, []);

  const visibleRuns = useMemo(
    () => runs.filter((r) => (r.workspace_id ?? DEFAULT_WORKSPACE_ID) === currentWorkspaceId),
    [runs, currentWorkspaceId]
  );

  // 模型配置状态：会话就绪后拉一次；配置变更/窗口重新聚焦时重拉。
  // 失败要落成 error 而不是 null——以前 null 会被渲染成「检测中…」永远转下去。
  useEffect(() => {
    if (!session) return;
    let cancelled = false;
    setLlmStatus((prev) => (prev === 'checking' ? prev : 'checking'));
    api
      .getSettings()
      .then((s) => {
        if (!cancelled) setLlmStatus(s.llm.configured ? 'ready' : 'unconfigured');
      })
      .catch(() => {
        if (!cancelled) setLlmStatus('error');
      });
    return () => {
      cancelled = true;
    };
  }, [session, settingsOpen, llmProbe]);

  // 回到窗口时重新探一次：用户可能刚在别处改过配置，或后端刚重启换了凭证
  useEffect(() => {
    const onFocus = () => setLlmProbe((n) => n + 1);
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, []);

  // 执行器身份（A9 编排引擎 / 演示执行器）由后端 /healthz 决定，前端不猜
  useEffect(() => {
    let cancelled = false;
    api
      .health()
      .then((h) => {
        if (!cancelled) setExecutorMode(h.executor_mode);
      })
      .catch(() => {
        if (!cancelled) setExecutorMode('unknown');
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // 深链打开的 run
  useEffect(() => {
    const fromUrl = new URLSearchParams(window.location.search).get('run');
    if (fromUrl) {
      setActiveRunId(fromUrl);
      return;
    }
    const first = runs.find(
      (r) => (r.workspace_id ?? DEFAULT_WORKSPACE_ID) === currentWorkspaceId
    );
    if (!activeRunId && first) setActiveRunId(first.id);
    // 仅在挂载时决定初始选中项
  }, []);

  // 同步运行状态到列表
  useEffect(() => {
    const st = stream.snapshot?.state?.stage as string | undefined;
    const status = stream.finished
      ? stream.events.some((e: any) => e.type === 'run.error')
        ? 'failed'
        : String(
            stream.events.find((e: any) => e.type === 'run.finished')?.payload?.status ?? 'completed'
          )
      : st
      ? 'running'
      : undefined;
    if (!activeRunId || !status) return;
    setRuns((prev) =>
      prev.map((r) => (r.id === activeRunId && r.status !== status ? { ...r, status } : r))
    );
  }, [activeRunId, stream.snapshot, stream.finished, stream.events]);

  const handleRunCreated = useCallback((run: any) => {
    const meta: RunMeta = {
      id: run.id,
      goal: run.goal,
      created_at: run.created_at,
      status: run.status,
      // 创建 run 的组件未必知道空间；落库归属由后端返回，缺省用当前空间
      workspace_id: run.workspace_id ?? currentWorkspaceId,
    };
    setRuns((prev) => [meta, ...prev.filter((r) => r.id !== meta.id)]);
    setActiveRunId(meta.id);
  }, [currentWorkspaceId]);

  const currentRun = useMemo(
    () => runs.find((r) => r.id === activeRunId) ?? null,
    [runs, activeRunId]
  );

  // 取消是协作式的：后端只置标志，执行器在节点边界才会停，所以这里立刻
  // 把列表状态更新成 cancelled（SSE 终态帧随后也会到达，两边一致）。
  const handleCancelRun = useCallback(async (runId: string) => {
    const res = await api.cancelRun(runId, '用户在界面请求停止');
    setRuns((prev) =>
      prev.map((r) => (r.id === runId ? { ...r, status: res.status } : r))
    );
  }, []);

  // 重跑 = 用同一目标创建一个新 run（不复用旧 run_id，产物/事件互不混淆）
  // 归属沿用旧 run 的空间：重跑是那个课题的延续，不该跑进别的空间
  const handleRerun = useCallback(async (run: RunMeta) => {
    const ws = run.workspace_id ?? currentWorkspaceId;
    const created = await api.createRun(run.goal, { workspace_id: ws });
    handleRunCreated({
      id: created.run_id,
      goal: run.goal,
      created_at: created.created_at,
      status: created.status,
      workspace_id: ws,
    });
  }, [handleRunCreated, currentWorkspaceId]);

  // 新建任务：清空当前运行回到空会话，并通过自定义事件 + 稳定选择器聚焦输入框。
  const handleNewTask = useCallback(() => {
    setActiveRunId(null);
    // 解耦主路径：谁拥有输入框谁监听该事件并 focus（见 ChatInterface）。
    window.dispatchEvent(new CustomEvent('sciagent:focus-composer'));
    // 兜底：即使没有监听者，也用稳定 id / <main> textarea 尽力聚焦。
    focusComposer();
  }, []);

  if (booting) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-slate-100">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600"></div>
      </div>
    );
  }

  // 登录失败/拿不到会话时必须给出可见出口，否则只剩一片空白
  if (bootError || !session) {
    return (
      <div className="min-h-screen flex flex-col items-center justify-center gap-3 bg-slate-100 px-6 text-center">
        <p className="text-sm font-medium text-rose-600">
          无法建立登录会话：{bootError ?? '未获取到有效凭证'}
        </p>
        <p className="text-xs text-slate-500">
          请确认后台服务在运行；若后端刚重启过，点「重试」会重新签发凭证。
        </p>
        <button
          onClick={bootstrap}
          className="rounded-md border border-slate-200 bg-white px-4 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
        >
          重试
        </button>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-slate-100 text-slate-900">
      <style>{`
        /* 自定义滚动条 */
        ::-webkit-scrollbar { width: 6px; height: 6px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: #cbd5e1; border-radius: 3px; }
        ::-webkit-scrollbar-thumb:hover { background: #94a3b8; }
      `}</style>

      {/* 顶栏：执行器身份 + 模型配置状态 + 设置入口（高度 60px，与三栏 h-[calc(100vh-60px)] 对齐） */}
      <header className="flex h-[60px] items-center justify-between border-b border-slate-200 bg-white px-4">
        <div className="flex items-center gap-3">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-gradient-to-br from-blue-600 to-cyan-500 text-xs font-bold text-white">
            AI
          </div>
          <span className="text-sm font-semibold text-slate-800">SciAgent</span>
          <span className="hidden sm:inline text-[11px] text-slate-400">科研智能体平台</span>
        </div>
        <div className="flex items-center gap-4 text-xs text-slate-600">
          <span className="flex items-center gap-1.5">
            <span className="text-slate-400">执行器</span>
            <span className="font-medium text-slate-700">{executorLabel(executorMode)}</span>
            <span className="font-mono text-[10px] text-slate-400">({executorMode})</span>
          </span>
          <LlmStatusChip status={llmStatus} onOpen={() => setSettingsOpen(true)} />
          <button
            onClick={() => setSettingsOpen(true)}
            className="rounded-md border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            设置
          </button>
        </div>
      </header>

      <div className="mx-auto max-w-[100vw] px-0 py-0">
        <div className="grid grid-cols-[300px_minmax(0,1fr)_320px] min-h-[calc(100vh-60px)]">
          {/* 左侧边栏 */}
          <LeftSidebar
            session={session}
            runs={visibleRuns}
            activeRunId={activeRunId}
            onRunSelected={setActiveRunId}
            onRunCreated={handleRunCreated}
            onNewTask={handleNewTask}
            onOpenSettings={() => setSettingsOpen(true)}
            workspaces={workspaces}
            currentWorkspaceId={currentWorkspaceId}
            onSelectWorkspace={handleSelectWorkspace}
            onRefreshWorkspaces={refreshWorkspaces}
          />

          {/* 中间对话区域 */}
          <ChatArea
            session={session}
            activeRunId={activeRunId}
            stream={stream}
            autoScroll={autoScroll}
            setAutoScroll={setAutoScroll}
            onRunCreated={handleRunCreated}
            currentRun={currentRun}
            onCancel={handleCancelRun}
            onRerun={handleRerun}
            workspaceId={currentWorkspaceId}
            onArtifactsChanged={() => setArtTick((t) => t + 1)}
          />

          {/* 右侧文件浏览器 */}
          <FileExplorer
            workspaceId={currentWorkspaceId}
            activeRunId={activeRunId}
            runFinished={!!stream.finished}
            refreshToken={artTick}
          />
        </div>
      </div>

      <SettingsDialog
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        onSaved={() => setLlmStatus('ready')}
      />
    </div>
  );
}
