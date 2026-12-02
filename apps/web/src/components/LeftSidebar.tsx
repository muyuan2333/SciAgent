import React, { useCallback, useState } from 'react';
import { api, DEFAULT_WORKSPACE_ID, Workspace } from '../api/client';
import { FileUploadWidget } from './FileUploadWidget';
import { NavPanel, PanelKey, formatSize } from './NavPanel';
import { WorkspaceSwitcher } from './WorkspaceSwitcher';

interface RunMeta {
  id: string;
  goal: string;
  created_at: string;
  status: string;
  workspace_id?: string;
}

/** 后端状态码 → 中文短标签；未知状态原样显示，不猜测。 */
function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    queued: '排队中', running: '运行中', waiting_hitl: '等待裁决',
    completed: '已完成', failed: '已失败', cancelled: '已取消',
    canceled: '已取消', rejected: '已驳回', blocked: '已阻塞', done: '已完成',
  };
  return labels[status] ?? status;
}

interface LeftSidebarProps {
  session: any | null;
  runs: RunMeta[];
  activeRunId: string | null;
  onRunSelected: (id: string) => void;
  onRunCreated: (run: RunMeta) => void;
  onNewTask: () => void;
  onOpenSettings: () => void;
  workspaces: Workspace[];
  currentWorkspaceId: string;
  onSelectWorkspace: (workspaceId: string) => void;
  onRefreshWorkspaces: () => void;
}

type UploadState =
  | { kind: 'idle' }
  | { kind: 'uploading'; message: string }
  | { kind: 'ok'; message: string }
  | { kind: 'error'; message: string };

const NAV_ITEMS: Array<{
  key: Exclude<PanelKey, null>;
  label: string;
  iconColor: string;
  path: string;
}> = [
  {
    key: 'plugins',
    label: '插件市场',
    iconColor: 'text-purple-600',
    path: 'M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2h0v2l2 2h9l2-2zm0 2l2-2h-9l2 2zm2 4h0m0 4h0m-4-4v4',
  },
  {
    key: 'library',
    label: '资料库',
    iconColor: 'text-green-600',
    path: 'M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253',
  },
  {
    key: 'tools',
    label: '科研工具',
    iconColor: 'text-orange-600',
    path: 'M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2',
  },
  {
    key: 'projects',
    label: '工作空间',
    iconColor: 'text-indigo-600',
    path: 'M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2h0v2l2 2h9l2-2zm0 2l2-2h-9l2 2zm2 4h0m0 4h0m-4-4v4',
  },
];

export function LeftSidebar(props: LeftSidebarProps) {
  const { runs, activeRunId, onRunSelected, onNewTask, onOpenSettings,
    workspaces, currentWorkspaceId, onSelectWorkspace, onRefreshWorkspaces } = props;
  // session / onRunCreated 由 App 透传并保留在 props 契约中，左侧栏本身不需要使用。

  const [activePanel, setActivePanel] = useState<PanelKey>(null);
  const [showAllRuns, setShowAllRuns] = useState(false);
  const [uploadState, setUploadState] = useState<UploadState>({ kind: 'idle' });

  const handleFileSelect = useCallback(async (file: File) => {
    const sizeText = formatSize(file.size);
    setUploadState({ kind: 'uploading', message: `正在上传 ${file.name}（${sizeText}）…` });
    try {
      const res = await api.uploadFile(file, currentWorkspaceId);
      const name = String(res?.filename ?? file.name);
      const uploadedSize = res?.size != null ? formatSize(res.size) : sizeText;
      setUploadState({ kind: 'ok', message: `已上传：${name}（${uploadedSize}）` });
    } catch (e: any) {
      // 接口不可用 / 上传失败：仍明确展示选中文件的名称与大小，不留空函数
      setUploadState({
        kind: 'error',
        message: `上传失败：${e?.message ?? '未知错误'}。已选中文件 ${file.name}（${sizeText}），可稍后重试。`,
      });
    }
  }, [currentWorkspaceId]);

  // 供导航面板里的「上传文献 / 上传文件」快捷入口触发隐藏的 file input。
  const handleRequestUpload = useCallback(() => {
    const input = document
      .getElementById('sciagent-upload-widget')
      ?.querySelector<HTMLInputElement>('input[type="file"]');
    input?.click();
  }, []);

  const visibleRuns = showAllRuns ? runs : runs.slice(0, 5);

  return (
    <aside className="flex flex-col h-[calc(100vh-60px)] border-r border-slate-200 bg-white">
      {/* 顶部导航 */}
      <div className="p-4">
        <div className="flex items-center gap-3 mb-6">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-gradient-to-br from-blue-600 to-cyan-500 text-base font-bold text-white shadow-sm">
            AI
          </div>
          <div>
            <h1 className="text-base font-semibold leading-tight">SciAgent</h1>
            <p className="text-[11px] text-slate-500">科研智能体平台</p>
          </div>
        </div>

        {/* 工作空间切换：run / 文件 / 记忆都按空间隔离 */}
        <div className="mb-4">
          <p className="mb-1 px-0.5 text-[10px] font-medium uppercase tracking-wider text-slate-400">
            工作空间
          </p>
          <WorkspaceSwitcher
            compact
            workspaces={workspaces}
            currentId={currentWorkspaceId}
            onSelect={onSelectWorkspace}
            onRefresh={onRefreshWorkspaces}
            onFallback={() => onSelectWorkspace(DEFAULT_WORKSPACE_ID)}
          />
        </div>

        {/* 主要导航按钮 */}
        <div className="space-y-2">
          <button
            onClick={onNewTask}
            className="w-full flex items-center gap-3 px-3 py-2.5 text-left rounded-lg bg-blue-50 text-blue-700 transition hover:bg-blue-100"
          >
            <svg className="h-5 w-5 text-blue-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 4v16m8-8H4" />
            </svg>
            <span className="text-sm font-medium">新建任务</span>
          </button>

          {NAV_ITEMS.map((item) => {
            const active = activePanel === item.key;
            return (
              <button
                key={item.key}
                onClick={() => setActivePanel((cur) => (cur === item.key ? null : item.key))}
                className={`w-full flex items-center gap-3 px-3 py-2.5 text-left rounded-lg transition ${
                  active
                    ? 'bg-blue-50 text-blue-700 ring-1 ring-blue-200'
                    : 'text-slate-700 hover:bg-slate-50'
                }`}
              >
                <svg
                  className={`h-5 w-5 ${active ? 'text-blue-600' : item.iconColor}`}
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d={item.path} />
                </svg>
                <span className="text-sm font-medium">{item.label}</span>
                {active && <span className="ml-auto text-[10px] text-blue-500">已展开</span>}
              </button>
            );
          })}

          <button
            onClick={onOpenSettings}
            className="w-full flex items-center gap-3 px-3 py-2.5 text-left rounded-lg text-slate-700 hover:bg-slate-50 transition"
          >
            <svg className="h-5 w-5 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z" />
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
            </svg>
            <span className="text-sm font-medium">模型配置</span>
          </button>
        </div>

        {/* 上传区域：去掉 disabled，接上真实上传接口 */}
        <div className="mt-6">
          <div id="sciagent-upload-widget">
            <FileUploadWidget onFileSelect={handleFileSelect} />
          </div>
          {uploadState.kind !== 'idle' && (
            <p
              className={`mt-2 break-words text-[11px] leading-relaxed ${
                uploadState.kind === 'error'
                  ? 'text-red-600'
                  : uploadState.kind === 'ok'
                  ? 'text-emerald-700'
                  : 'text-slate-500'
              }`}
            >
              {uploadState.kind === 'uploading' && (
                <span className="mr-1.5 inline-block h-3 w-3 animate-spin rounded-full border-2 border-slate-300 border-t-blue-500 align-[-2px]" />
              )}
              {uploadState.message}
            </p>
          )}
        </div>
      </div>

      {/* 内容区：导航面板 或 运行记录 */}
      <div className="flex-1 overflow-y-auto px-4">
        {activePanel ? (
          <NavPanel
            panel={activePanel}
            runs={runs}
            activeRunId={activeRunId}
            onClose={() => setActivePanel(null)}
            onRunSelected={onRunSelected}
            onNewTask={onNewTask}
            onOpenSettings={onOpenSettings}
            onRequestUpload={handleRequestUpload}
            workspaces={workspaces}
            currentWorkspaceId={currentWorkspaceId}
            onSelectWorkspace={onSelectWorkspace}
            onRefreshWorkspaces={onRefreshWorkspaces}
          />
        ) : (
          <>
            <div className="flex items-center justify-between mb-3">
              <h2 className="text-xs font-semibold text-slate-500 uppercase tracking-wider">
                过去任务
              </h2>
              <span className="text-xs text-slate-400">{runs.length}</span>
            </div>

            <div className="space-y-2">
              {runs.length === 0 && (
                <p className="text-xs text-slate-400 text-center py-4">暂无运行记录</p>
              )}

              {visibleRuns.map((r) => (
                <button
                  key={r.id}
                  onClick={() => onRunSelected(r.id)}
                  className={`w-full text-left p-3 rounded-lg transition ${
                    activeRunId === r.id ? 'bg-blue-50 border border-blue-200' : 'hover:bg-slate-50 border border-transparent'
                  }`}
                >
                  <div className="mb-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium text-slate-800">{r.goal}</span>
                      <span className="shrink-0 font-mono text-[10px] text-slate-400">
                        {r.id.slice(4, 10)}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 text-[10px] text-slate-400">
                    <span>{statusLabel(r.status)}</span>
                    <span>·</span>
                    <span>{new Date(r.created_at).toLocaleTimeString('zh-CN', { hour12: false })}</span>
                  </div>
                </button>
              ))}
            </div>

            {runs.length > 5 && (
              <button
                className="w-full mt-3 text-xs text-center text-slate-500 hover:text-slate-700 py-2"
                onClick={() => setShowAllRuns((v) => !v)}
              >
                {showAllRuns ? '收起' : `查看全部历史 (${runs.length})`}
              </button>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
