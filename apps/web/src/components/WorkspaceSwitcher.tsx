import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api, DEFAULT_WORKSPACE_ID, Workspace } from '../api/client';

interface WorkspaceSwitcherProps {
  workspaces: Workspace[];
  currentId: string;
  onSelect: (workspaceId: string) => void;
  /** 空间集合变化（新建/删除/改名）后由上层重新拉取列表 */
  onRefresh: () => void;
  /** 当前空间被删除时回落到默认空间 */
  onFallback: () => void;
  compact?: boolean;
}

/** 工作空间切换器：切换后 run / 文件 / 记忆都只看该空间。
 *  默认空间（id 为空串）是虚拟空间——可切换、可作归属，但不可改名/删除。 */
/**
 * 调起系统「选择文件夹」对话框。
 *
 * 走的是 pywebview 注入的原生桥（`window.pywebview.api.choose_folder`），
 * **不是**让后端把本机目录树做成接口——后者攻击面大得多。
 * 浏览器模式/桥不可用时返回空串，由调用方提示「手动填写」，不假装能用。
 */
async function pickFolder(): Promise<{ dir: string; reason: string }> {
  const bridge = (window as any).pywebview?.api;
  if (!bridge || typeof bridge.choose_folder !== 'function') {
    return {
      dir: '',
      reason: '当前不是桌面窗口（浏览器模式），无法调起系统文件夹选择；请手动填写绝对路径。',
    };
  }
  try {
    const picked = await bridge.choose_folder();
    if (!picked) return { dir: '', reason: '' };   // 用户取消：不算错误
    return { dir: String(picked), reason: '' };
  } catch (e: any) {
    return { dir: '', reason: `目录选择失败：${e?.message ?? e}` };
  }
}

export function WorkspaceSwitcher({
  workspaces,
  currentId,
  onSelect,
  onRefresh,
  onFallback,
  compact = false,
}: WorkspaceSwitcherProps) {
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState('');
  // 绑定的根目录：留空=不限制；填了则 agent 只能在该目录内读写
  const [rootDir, setRootDir] = useState('');
  // 已有空间改绑定目录：editingRoot 存正在编辑的 workspace_id
  const [editingRoot, setEditingRoot] = useState<string | null>(null);
  const [rootDraft, setRootDraft] = useState('');
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const boxRef = useRef<HTMLDivElement | null>(null);

  const current = workspaces.find((w) => w.workspace_id === currentId);
  const currentName = current?.name ?? '默认空间';

  useEffect(() => {
    if (!open) return;
    const onDocClick = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) {
        setOpen(false);
        setCreating(false);
        setError('');
      }
    };
    document.addEventListener('mousedown', onDocClick);
    return () => document.removeEventListener('mousedown', onDocClick);
  }, [open]);

  const create = useCallback(async () => {
    const clean = name.trim();
    if (!clean) return;
    setBusy('create');
    setError('');
    try {
      const ws = await api.createWorkspace(clean, '', rootDir.trim());
      setName('');
      setRootDir('');
      setCreating(false);
      onRefresh();
      onSelect(ws.workspace_id);
      setOpen(false);
    } catch (err: any) {
      setError(err?.message ?? '创建失败');
    } finally {
      setBusy('');
    }
  }, [name, rootDir, onRefresh, onSelect]);

  const saveRoot = useCallback(
    async (ws: Workspace, value: string) => {
      setBusy(ws.workspace_id);
      setError('');
      try {
        await api.updateWorkspace(ws.workspace_id, { root_dir: value.trim() });
        setEditingRoot(null);
        setRootDraft('');
        onRefresh();
      } catch (err: any) {
        // 后端会校验「目录必须存在」，这里如实显示原因，不吞掉
        setError(err?.message ?? '保存绑定目录失败');
      } finally {
        setBusy('');
      }
    },
    [onRefresh]
  );

  const remove = useCallback(
    async (ws: Workspace) => {
      const occupied = ws.runs + ws.files;
      const hint = occupied
        ? `「${ws.name}」里还有 ${ws.runs} 个运行、${ws.files} 个文件。\n删除后这些数据会迁回默认空间，不会被删掉。继续？`
        : `确认删除工作空间「${ws.name}」？`;
      if (!window.confirm(hint)) return;
      setBusy(ws.workspace_id);
      setError('');
      try {
        await api.deleteWorkspace(ws.workspace_id, occupied > 0);
        if (ws.workspace_id === currentId) onFallback();
        onRefresh();
      } catch (err: any) {
        setError(err?.message ?? '删除失败');
      } finally {
        setBusy('');
      }
    },
    [currentId, onFallback, onRefresh]
  );

  return (
    <div className="relative" ref={boxRef} data-testid="workspace-switcher">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={`flex w-full items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white text-left hover:border-blue-300 hover:bg-blue-50/40 ${
          compact ? 'px-2 py-1.5' : 'px-3 py-2'
        }`}
        title="切换工作空间：run、文件、记忆都按空间隔离"
      >
        <span className="flex min-w-0 items-center gap-1.5">
          <svg className="h-3.5 w-3.5 shrink-0 text-indigo-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
              d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z" />
          </svg>
          <span className="truncate text-xs font-medium text-slate-800">{currentName}</span>
          {currentId === DEFAULT_WORKSPACE_ID && (
            <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] text-slate-500">默认</span>
          )}
        </span>
        <svg className={`h-3 w-3 shrink-0 text-slate-400 transition ${open ? 'rotate-180' : ''}`}
          fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
        </svg>
      </button>

      {open && (
        <div className="absolute left-0 top-full z-30 mt-1 w-full min-w-[240px] rounded-lg border border-slate-200 bg-white p-1.5 shadow-lg">
          <div className="max-h-64 space-y-0.5 overflow-auto">
            {workspaces.map((w) => {
              const active = w.workspace_id === currentId;
              const isDefault = w.workspace_id === DEFAULT_WORKSPACE_ID;
              return (
                <div key={w.workspace_id || 'default'} className="rounded-md">
                  <div
                    className={`group flex items-center gap-1 rounded-md px-2 py-1.5 ${
                      active ? 'bg-blue-50' : 'hover:bg-slate-50'
                    }`}
                  >
                  <button
                    type="button"
                    onClick={() => {
                      onSelect(w.workspace_id);
                      setOpen(false);
                    }}
                    className="min-w-0 flex-1 text-left"
                  >
                    <div className="flex items-center gap-1.5">
                      <span className={`truncate text-xs ${active ? 'font-medium text-blue-800' : 'text-slate-700'}`}>
                        {w.name}
                      </span>
                      {isDefault && (
                        <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] text-slate-500">默认</span>
                      )}
                    </div>
                    <p className="truncate text-[10px] text-slate-400">
                      {w.runs} 个运行 · {w.files} 个文件
                      {w.archived ? ' · 已归档' : ''}
                    </p>
                    {w.root_dir ? (
                      <p
                        className="truncate text-[10px] text-emerald-600"
                        title={`agent 的读写只能落在这个目录内：${w.root_dir}`}
                      >
                        仅限：{w.root_dir}
                      </p>
                    ) : (
                      !isDefault && (
                        <p className="text-[10px] text-amber-600" title="未绑定目录：agent 可以读写任意路径">
                          未限制目录
                        </p>
                      )
                    )}
                  </button>
                  {!isDefault && (
                    <button
                      type="button"
                      onClick={() => {
                        setEditingRoot(editingRoot === w.workspace_id ? null : w.workspace_id);
                        setRootDraft(w.root_dir || '');
                        setError('');
                      }}
                      className="shrink-0 rounded px-1 text-[10px] text-slate-400 opacity-0 hover:bg-slate-100 hover:text-slate-600 group-hover:opacity-100"
                      title="设置/清除 agent 的工作目录"
                    >
                      目录
                    </button>
                  )}
                  {!isDefault && (
                    <button
                      type="button"
                      disabled={busy === w.workspace_id}
                      onClick={() => remove(w)}
                      className="shrink-0 rounded px-1 text-[10px] text-slate-400 opacity-0 hover:bg-red-50 hover:text-red-600 group-hover:opacity-100"
                      title="删除工作空间（数据迁回默认空间）"
                    >
                      删除
                    </button>
                  )}
                  </div>

                  {editingRoot === w.workspace_id && (
                    <div className="mx-1 mb-1 space-y-1 rounded bg-slate-50 p-1.5">
                      <input
                        autoFocus
                        value={rootDraft}
                        maxLength={400}
                        onChange={(e) => setRootDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') saveRoot(w, rootDraft);
                          if (e.key === 'Escape') setEditingRoot(null);
                        }}
                        placeholder="绝对路径，如 D://lab//perovskite"
                        className="w-full rounded border border-slate-300 px-1.5 py-0.5 text-[10px] outline-none focus:border-blue-400"
                        data-testid="workspace-root-edit-input"
                      />
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          onClick={async () => {
                            const { dir, reason } = await pickFolder();
                            if (dir) setRootDraft(dir);
                            if (reason) setError(reason);
                          }}
                          className="rounded border border-slate-300 px-1.5 py-0.5 text-[10px] text-slate-600 hover:bg-slate-100"
                        >
                          浏览…
                        </button>
                        <button
                          type="button"
                          disabled={busy === w.workspace_id}
                          onClick={() => saveRoot(w, rootDraft)}
                          className="rounded bg-blue-600 px-1.5 py-0.5 text-[10px] text-white disabled:opacity-50"
                        >
                          {busy === w.workspace_id ? '保存中…' : '保存'}
                        </button>
                        <button
                          type="button"
                          onClick={() => saveRoot(w, '')}
                          className="rounded px-1.5 py-0.5 text-[10px] text-slate-500 hover:bg-slate-100"
                          title="清除绑定：agent 恢复可读写任意路径"
                        >
                          清除绑定
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingRoot(null)}
                          className="rounded px-1.5 py-0.5 text-[10px] text-slate-400 hover:bg-slate-100"
                        >
                          取消
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="mt-1 border-t border-slate-100 pt-1.5">
            {creating ? (
              <div className="space-y-1 px-1">
                <input
                  autoFocus
                  value={name}
                  maxLength={60}
                  onChange={(e) => setName(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') create();
                    if (e.key === 'Escape') {
                      setCreating(false);
                      setError('');
                    }
                  }}
                  placeholder="例如：钙钛矿湿度稳定性"
                  className="w-full rounded-md border border-slate-200 px-2 py-1 text-xs outline-none focus:border-blue-400"
                  data-testid="workspace-name-input"
                />
                <div className="flex items-center gap-1">
                  <input
                    value={rootDir}
                    maxLength={400}
                    onChange={(e) => setRootDir(e.target.value)}
                    placeholder="绑定目录（可选，如 D:////lab////perovskite）"
                    title="填了之后，agent 的读写只能落在这个目录及其子目录内；留空表示不限制"
                    className="min-w-0 flex-1 rounded-md border border-slate-200 px-2 py-1 text-xs outline-none focus:border-blue-400"
                    data-testid="workspace-root-input"
                  />
                  <button
                    type="button"
                    onClick={async () => {
                      const { dir, reason } = await pickFolder();
                      if (dir) setRootDir(dir);
                      if (reason) setError(reason);
                    }}
                    className="shrink-0 rounded-md border border-slate-200 px-1.5 py-1 text-[11px] text-slate-600 hover:bg-slate-100"
                    title="从系统文件夹对话框选择"
                    data-testid="workspace-root-browse"
                  >
                    浏览…
                  </button>
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={create}
                    disabled={busy === 'create' || !name.trim()}
                    className="rounded-md bg-blue-600 px-2 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                  >
                    {busy === 'create' ? '创建中…' : '创建'}
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setCreating(false);
                      setError('');
                    }}
                    className="rounded-md px-2 py-1 text-[11px] text-slate-500 hover:bg-slate-100"
                  >
                    取消
                  </button>
                </div>
              </div>
            ) : (
              <button
                type="button"
                onClick={() => setCreating(true)}
                className="w-full rounded-md px-2 py-1.5 text-left text-[11px] text-blue-700 hover:bg-blue-50"
                data-testid="workspace-new"
              >
                <span className="block text-[10px] text-slate-400">
                  {creating ? '可为空间绑定一个目录，agent 只能在其中读写' : '新建工作空间'}
                </span>
              </button>
            )}
            {error && <p className="mt-1 px-1 text-[10px] text-red-600">{error}</p>}
          </div>
        </div>
      )}
    </div>
  );
}
