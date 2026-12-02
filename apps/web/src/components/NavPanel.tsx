import React, { useEffect, useState } from 'react';
import { api, DEFAULT_WORKSPACE_ID, Workspace } from '../api/client';
import { McpConnect } from './McpConnect';
import { WorkspaceSwitcher } from './WorkspaceSwitcher';

export type PanelKey = 'plugins' | 'library' | 'tools' | 'projects' | null;

export const PANEL_TITLES: Record<Exclude<PanelKey, null>, string> = {
  plugins: '插件市场',
  library: '资料库',
  tools: '科研工具',
  projects: '工作空间',
};

interface RunMeta {
  id: string;
  goal: string;
  created_at: string;
  status: string;
}

interface NavPanelProps {
  panel: Exclude<PanelKey, null>;
  runs: RunMeta[];
  activeRunId: string | null;
  onClose: () => void;
  onRunSelected: (id: string) => void;
  onNewTask: () => void;
  onOpenSettings: () => void;
  onRequestUpload: () => void;
  workspaces: Workspace[];
  currentWorkspaceId: string;
  onSelectWorkspace: (workspaceId: string) => void;
  onRefreshWorkspaces: () => void;
}

export function formatSize(bytes?: number): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function SectionHint({ children }: { children: React.ReactNode }) {
  return (
    <p className="mb-3 rounded-lg bg-slate-50 px-3 py-2 text-[11px] leading-relaxed text-slate-500">
      {children}
    </p>
  );
}

function Shortcut({
  label,
  hint,
  onClick,
}: {
  label: string;
  hint?: string;
  onClick: () => void;
}) {
  return (
    <button
      onClick={onClick}
      className="flex w-full items-center justify-between rounded-lg border border-slate-200 bg-white px-3 py-2 text-left text-xs text-slate-700 transition hover:border-blue-300 hover:bg-blue-50 hover:text-blue-700"
    >
      <span className="font-medium">{label}</span>
      {hint && <span className="text-[10px] text-slate-400">{hint}</span>}
    </button>
  );
}

function ShortcutGroup({ children }: { children: React.ReactNode }) {
  return (
    <div className="space-y-2">
      <p className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">快捷入口</p>
      {children}
    </div>
  );
}

/** 资料库：调用 client.ts 里真实存在的 GET /v1/files 列表接口。 */
function LibraryPanel({
  onRequestUpload,
  onNewTask,
}: {
  onRequestUpload: () => void;
  onNewTask: () => void;
}) {
  const [state, setState] = useState<{
    loading: boolean;
    error: string | null;
    files: any[];
    total: number;
  }>({ loading: true, error: null, files: [], total: 0 });
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState((s) => ({ ...s, loading: true, error: null }));
    api
      .listFiles(1, 50)
      .then((r) => {
        if (cancelled) return;
        setState({
          loading: false,
          error: null,
          files: Array.isArray(r?.files) ? r.files : [],
          total: Number(r?.total) || 0,
        });
      })
      .catch((e: any) => {
        if (cancelled) return;
        setState({
          loading: false,
          error: e?.message ?? '加载资料库失败',
          files: [],
          total: 0,
        });
      });
    return () => {
      cancelled = true;
    };
  }, [reloadToken]);

  return (
    <div className="space-y-3">
      <SectionHint>
        资料库汇集当前租户已上传的文献与数据文件，数据来自后端文件列表接口
        <code className="mx-1 font-mono">/v1/files</code>
        。上传后可在对话中作为附件引用。
      </SectionHint>

      <div className="flex gap-2">
        <div className="flex-1">
          <Shortcut label="上传文献" hint="选择文件" onClick={onRequestUpload} />
        </div>
        <button
          onClick={() => setReloadToken((t) => t + 1)}
          className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs text-slate-600 hover:bg-slate-50"
        >
          刷新
        </button>
      </div>

      {state.loading && (
        <div className="flex items-center justify-center gap-2 py-6 text-xs text-slate-400">
          <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-slate-300 border-t-blue-500" />
          正在加载资料库…
        </div>
      )}

      {!state.loading && state.error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2.5 text-xs text-red-700">
          <p className="font-medium">加载失败</p>
          <p className="mt-1 break-words text-red-600">{state.error}</p>
          <button
            onClick={() => setReloadToken((t) => t + 1)}
            className="mt-2 rounded-md bg-white px-2 py-1 text-[11px] font-medium text-red-700 hover:bg-red-100"
          >
            重试
          </button>
        </div>
      )}

      {!state.loading && !state.error && state.files.length === 0 && (
        <div className="py-6 text-center text-xs text-slate-400">
          <p>资料库为空，还没有上传过文件</p>
          <button onClick={onNewTask} className="mt-2 text-blue-600 hover:underline">
            新建研究任务 →
          </button>
        </div>
      )}

      {!state.loading && !state.error && state.files.length > 0 && (
        <div className="space-y-1.5">
          <p className="text-[10px] text-slate-400">共 {state.total || state.files.length} 个文件</p>
          {state.files.map((f: any, idx: number) => (
            <div
              key={String(f?.file_id ?? f?.filename ?? idx)}
              className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2"
            >
              <svg className="h-4 w-4 shrink-0 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M7 21h10a2 2 0 002-2V9.414a1 1 0 00-.293-.707l-5.414-5.414A1 1 0 0012.586 3H7a2 2 0 00-2 2v14a2 2 0 002 2z" />
              </svg>
              <div className="min-w-0 flex-1">
                <p className="truncate text-xs font-medium text-slate-700">
                  {String(f?.filename ?? f?.name ?? '未命名文件')}
                </p>
                <p className="text-[10px] text-slate-400">{formatSize(Number(f?.size))}</p>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/** 已注册 MCP 插件的试调用：选工具、填 JSON 参数、看返回。 */
function McpToolTester({ pluginId }: { pluginId: string }) {
  const [open, setOpen] = useState(false);
  const [tool, setTool] = useState('');
  const [args, setArgs] = useState('{}');
  const [out, setOut] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const run = async () => {
    setBusy(true);
    setOut(null);
    try {
      let params: any = {};
      try {
        params = JSON.parse(args || '{}');
      } catch {
        throw new Error('参数不是合法 JSON');
      }
      const res = await api.invokePlugin(pluginId, tool.trim() || 'read_text_file', params);
      const text = res?.text ?? res?.message ?? JSON.stringify(res, null, 2);
      setOut(String(text).slice(0, 2000));
    } catch (e: any) {
      setOut(`调用失败：${e?.message ?? e}`);
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <button onClick={() => setOpen(true)} className="mt-1 text-[10px] text-indigo-600 hover:underline">
        试调用
      </button>
    );
  }

  return (
    <div className="mt-1.5 space-y-1 rounded bg-slate-50 p-1.5">
      <input
        value={tool}
        onChange={(e) => setTool(e.target.value)}
        placeholder="工具名，如 read_text_file"
        className="w-full rounded border border-slate-300 px-1.5 py-0.5 font-mono text-[10px]"
      />
      <textarea
        value={args}
        onChange={(e) => setArgs(e.target.value)}
        rows={2}
        placeholder='参数 JSON，如 {"path": "D:\\\\work\\\\a.txt"}'
        className="w-full resize-none rounded border border-slate-300 px-1.5 py-0.5 font-mono text-[10px]"
      />
      <div className="flex items-center gap-1.5">
        <button
          onClick={run}
          disabled={busy}
          className="rounded bg-indigo-600 px-2 py-0.5 text-[10px] text-white hover:bg-indigo-700 disabled:opacity-50"
        >
          {busy ? '运行中…' : '运行'}
        </button>
        <button onClick={() => setOpen(false)} className="text-[10px] text-slate-400 hover:text-slate-600">
          收起
        </button>
      </div>
      {out && (
        <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-words rounded bg-white p-1 text-[10px] text-slate-700">
          {out}
        </pre>
      )}
    </div>
  );
}

/** MCP 的 resources / prompts：这两样是**可选能力**，server 没声明就不显示入口。
 *
 * 和「试调用」的区别：工具要自己填参数，资源和提示词是 server 已经备好的，
 * 列出来点一下就能看内容，不需要猜 URI。
 */
function McpResourcePanel({ pluginId }: { pluginId: string }) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [resources, setResources] = useState<
    Array<{ uri: string; name?: string; description?: string }> | null
  >(null);
  const [prompts, setPrompts] = useState<
    Array<{ name: string; description?: string; arguments?: any[] }> | null
  >(null);
  const [note, setNote] = useState<string | null>(null);
  const [body, setBody] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    setLoading(true);
    setNote(null);
    try {
      type ResList = { ok: boolean; supported?: boolean; resources: Array<{ uri: string; name?: string; description?: string }>; message?: string };
      type PromptList = { ok: boolean; supported?: boolean; prompts: Array<{ name: string; description?: string; arguments?: any[] }>; message?: string };
      const [r, p] = await Promise.all([
        api.listMcpResources(pluginId).catch(
          (e: any): ResList => ({ ok: false, supported: false, resources: [], message: e?.message })
        ),
        api.listMcpPrompts(pluginId).catch(
          (e: any): PromptList => ({ ok: false, supported: false, prompts: [], message: e?.message })
        ),
      ]);
      const rs = r.supported ? r.resources ?? [] : [];
      const ps = p.supported ? p.prompts ?? [] : [];
      setResources(rs);
      setPrompts(ps);
      if (!r.supported && !p.supported) {
        setNote(r.message || p.message || '该 server 未声明 resources / prompts 能力');
      }
    } finally {
      setLoading(false);
    }
  };

  const readRes = async (uri: string) => {
    setBusy(true);
    setBody(null);
    try {
      const res = await api.readMcpResource(pluginId, uri);
      setBody(res.ok ? String(res.text ?? '') : `读取失败：${res.message ?? '未知原因'}`);
    } catch (e: any) {
      // 403 时说明当前账号不是 admin，如实说清楚而不是「加载失败」
      setBody(`读取失败：${e?.message ?? e}`);
    } finally {
      setBusy(false);
    }
  };

  const renderPrompt = async (name: string, schema?: any[]) => {
    const args: Record<string, any> = {};
    (schema ?? []).forEach((a: any) => {
      if (a?.name) args[a.name] = a.required ? '（待填）' : '';
    });
    setBusy(true);
    setBody(null);
    try {
      const res = await api.getMcpPrompt(pluginId, name, args);
      setBody(res.ok ? String(res.text ?? '') : `渲染失败：${res.message ?? '未知原因'}`);
    } catch (e: any) {
      setBody(`渲染失败：${e?.message ?? e}`);
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <button
        onClick={() => {
          setOpen(true);
          void load();
        }}
        className="mt-1 ml-2 text-[10px] text-indigo-600 hover:underline"
      >
        资源 / 提示词
      </button>
    );
  }

  return (
    <div className="mt-1.5 space-y-1 rounded bg-slate-50 p-1.5">
      {loading && <div className="text-[10px] text-slate-400">读取能力清单…</div>}
      {note && <div className="text-[10px] text-slate-400">{note}</div>}

      {resources && resources.length > 0 && (
        <div>
          <div className="text-[10px] font-medium text-slate-500">资源 {resources.length}</div>
          <ul className="space-y-0.5">
            {resources.map((r) => (
              <li key={r.uri}>
                <button
                  onClick={() => void readRes(r.uri)}
                  title={r.description || r.uri}
                  className="w-full truncate text-left font-mono text-[10px] text-indigo-600 hover:underline"
                >
                  {r.name || r.uri}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {prompts && prompts.length > 0 && (
        <div>
          <div className="text-[10px] font-medium text-slate-500">提示词 {prompts.length}</div>
          <ul className="space-y-0.5">
            {prompts.map((p) => (
              <li key={p.name}>
                <button
                  onClick={() => void renderPrompt(p.name, p.arguments)}
                  title={p.description || p.name}
                  className="w-full truncate text-left font-mono text-[10px] text-indigo-600 hover:underline"
                >
                  {p.name}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="flex items-center gap-1.5">
        <button onClick={() => void load()} className="text-[10px] text-slate-500 hover:text-slate-700">
          刷新
        </button>
        <button
          onClick={() => {
            setOpen(false);
            setBody(null);
          }}
          className="text-[10px] text-slate-400 hover:text-slate-600"
        >
          收起
        </button>
        {busy && <span className="text-[10px] text-slate-400">读取中…</span>}
      </div>

      {body !== null && (
        <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words rounded bg-white p-1 text-[10px] text-slate-700">
          {body.slice(0, 4000)}
        </pre>
      )}
    </div>
  );
}

/** 插件市场：真实读取 /v1/plugins，并列出内置的三大任务能力（点了就填进输入框）。 */
function PluginsPanel({
  onNewTask,
  onOpenSettings,
}: {
  onNewTask: () => void;
  onOpenSettings: () => void;
}) {
  const [plugins, setPlugins] = useState<any[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const data = await api.listPlugins();
        if (!alive) return;
        const list = Array.isArray(data) ? data : (data?.plugins ?? data?.items ?? []);
        setPlugins(Array.isArray(list) ? list : []);
      } catch (e: any) {
        if (alive) setError(e?.message ?? '读取插件列表失败');
      }
    })();
    return () => { alive = false; };
  }, [tick]);

  return (
    <div className="space-y-3">
      <SectionHint>
        内置能力无需安装，选中分类即可使用；第三方能力通过插件清单注册后出现在下方。
      </SectionHint>

      <div className="space-y-1.5">
        {[
          { name: '文献分析', hint: '检索 → 阅读 → 验证 → 综述', tone: 'text-blue-600' },
          { name: '通用办公', hint: 'Word / Excel / Markdown 直接落盘', tone: 'text-emerald-600' },
          { name: '代码开发', hint: '按需求生成可运行代码文件', tone: 'text-violet-600' },
        ].map((s) => (
          <button
            key={s.name}
            onClick={onNewTask}
            className="flex w-full items-center justify-between rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-left hover:border-blue-300"
          >
            <span className={`text-[12px] font-medium ${s.tone}`}>{s.name}</span>
            <span className="text-[10px] text-slate-400">{s.hint}</span>
          </button>
        ))}
      </div>

      <div className="pt-1 text-[11px] font-medium text-slate-500">已注册插件</div>
      {plugins === null && !error && (
        <p className="text-[11px] text-slate-400">正在读取…</p>
      )}
      {error && (
        <p className="rounded border border-amber-200 bg-amber-50 p-2 text-[11px] text-amber-800">
          读取失败：{error}
        </p>
      )}
      {plugins !== null && plugins.length === 0 && (
        <p className="text-[11px] text-slate-400">
          还没有注册插件。可通过 <code className="rounded bg-slate-100 px-1">POST /v1/plugins/manifests</code>
          {' '}或导入 OpenAPI 注册。
        </p>
      )}
      {plugins !== null && plugins.length > 0 && (
        <ul className="space-y-1.5">
          {plugins.map((p: any, i: number) => (
            <li key={p.id ?? p.plugin_id ?? i} className="rounded border border-slate-200 bg-white px-2.5 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-[12px] font-medium text-slate-700">
                  {p.name ?? p.id ?? p.plugin_id}
                </span>
                <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                  {p.entry_type === 'mcp' ? 'MCP' : (p.risk_level ?? p.version ?? 'v?')}
                </span>
              </div>
              {p.description && (
                <p className="mt-0.5 truncate text-[10px] text-slate-400">{p.description}</p>
              )}
              {p.entry_type === 'mcp' && (
                <div className="flex flex-wrap items-center">
                  <McpToolTester pluginId={p.plugin_id ?? p.id} />
                  <McpResourcePanel pluginId={p.plugin_id ?? p.id} />
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      <McpConnect onRegistered={() => setTick((t) => t + 1)} />

      <ShortcutGroup>
        <Shortcut label="打开模型配置" hint="接入自定义模型" onClick={onOpenSettings} />
        <Shortcut label="新建任务" hint="使用内置能力" onClick={onNewTask} />
      </ShortcutGroup>
    </div>
  );
}

/** 远程沙箱状态：只显示后端**真的探测到**的结果，未配置就直说未配置。
 *
 * 不在这里写「已就绪」之类的漂亮话——没配 URL 时后端根本不会发请求。
 */
function SandboxStatusCard() {
  const [st, setSt] = useState<any>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = async () => {
    setErr(null);
    try {
      setSt(await api.sandboxStatus());
    } catch (e: any) {
      setErr(e?.message ?? '读取沙箱状态失败');
    }
  };

  useEffect(() => { void load(); }, []);

  const tone = st?.reachable
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
    : st?.configured
      ? 'border-amber-200 bg-amber-50 text-amber-700'
      : 'border-slate-200 bg-slate-50 text-slate-600';
  const label = st === null
    ? '检测中…'
    : st.reachable
      ? '云端沙箱可达'
      : st.configured
        ? '已配置但不可达'
        : '未配置沙箱';

  return (
    <div className={`rounded border px-2.5 py-2 text-[10px] ${tone}`}>
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium">代码执行环境 · {label}</span>
        <button onClick={() => void load()} className="shrink-0 underline opacity-70 hover:opacity-100">
          重新检测
        </button>
      </div>
      {st?.url_host && (
        <div className="mt-0.5 truncate opacity-80">目标：{st.url_host}</div>
      )}
      <div className="mt-0.5 opacity-80">
        {st?.detail ||
          '未配置 SCILOOP_SANDBOX_URL 时，compute 节点只在本地统计，不会假装执行过代码。'}
      </div>
      {err && <div className="mt-0.5 text-rose-600">{err}</div>}
    </div>
  );
}

/** 科研工具：后端无「工具集」接口，给出功能说明 + 真实快捷入口。 */
function ToolsPanel({
  onRequestUpload,
  onNewTask,
  onOpenSettings,
}: {
  onRequestUpload: () => void;
  onNewTask: () => void;
  onOpenSettings: () => void;
}) {
  return (
    <div className="space-y-3">
      <SectionHint>
        科研工具集合日常操作的快捷入口。当前版本的工具能力通过「对话 + 资料库 + 运行视图」提供，未单独提供工具集管理接口，故不展示虚假的工具目录。
      </SectionHint>
      <ul className="space-y-1.5 text-[11px] text-slate-600">
        <li className="flex gap-1.5"><span className="text-orange-500">•</span> 文献 / 数据上传（PDF、CSV、代码等）</li>
        <li className="flex gap-1.5"><span className="text-orange-500">•</span> 发起研究任务，由多智能体流程执行</li>
        <li className="flex gap-1.5"><span className="text-orange-500">•</span> 查看事件流 / 思维链 / 运行快照</li>
      </ul>
      <SandboxStatusCard />
      <ShortcutGroup>
        <Shortcut label="上传文件" hint="加入资料库" onClick={onRequestUpload} />
        <Shortcut label="新建研究任务" hint="开始研究" onClick={onNewTask} />
        <Shortcut label="模型配置" hint="配置执行模型" onClick={onOpenSettings} />
      </ShortcutGroup>
    </div>
  );
}

/** 科研项目：展示真实的 runs 列表（本地运行记录，随状态实时更新）。 */
function ProjectsPanel({
  runs,
  activeRunId,
  onRunSelected,
  onNewTask,
  workspaces,
  currentWorkspaceId,
  onSelectWorkspace,
  onRefreshWorkspaces,
}: {
  runs: RunMeta[];
  activeRunId: string | null;
  onRunSelected: (id: string) => void;
  onNewTask: () => void;
  workspaces: Workspace[];
  currentWorkspaceId: string;
  onSelectWorkspace: (workspaceId: string) => void;
  onRefreshWorkspaces: () => void;
}) {
  const current = workspaces.find((w) => w.workspace_id === currentWorkspaceId);
  return (
    <div className="space-y-3">
      <SectionHint>
        工作空间是研究的容器：每个空间有自己的运行、文件与长期记忆，互不干扰。
        切换空间后，下列运行列表与右侧文件面板都只显示该空间的内容。
      </SectionHint>

      <WorkspaceSwitcher
        workspaces={workspaces}
        currentId={currentWorkspaceId}
        onSelect={onSelectWorkspace}
        onRefresh={onRefreshWorkspaces}
        onFallback={() => onSelectWorkspace(DEFAULT_WORKSPACE_ID)}
      />

      <div className="flex items-center justify-between">
        <p className="text-[10px] text-slate-400">
          「{current?.name ?? '默认空间'}」共 {runs.length} 个运行
        </p>
        {current && (
          <p className="text-[10px] text-slate-400">
            {current.files} 个文件
          </p>
        )}
      </div>

      {runs.length === 0 && (
        <div className="py-6 text-center text-xs text-slate-400">
          <p>该空间还没有运行</p>
          <button onClick={onNewTask} className="mt-2 text-blue-600 hover:underline">
            新建研究任务 →
          </button>
        </div>
      )}

      {runs.length > 0 && (
        <div className="space-y-1.5">
          {runs.map((r) => (
            <button
              key={r.id}
              onClick={() => onRunSelected(r.id)}
              className={`w-full rounded-lg border px-3 py-2 text-left transition ${
                activeRunId === r.id
                  ? 'border-blue-200 bg-blue-50'
                  : 'border-slate-200 bg-white hover:border-blue-300 hover:bg-blue-50'
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-xs font-medium text-slate-800">{r.goal}</span>
                <span className="shrink-0 font-mono text-[10px] text-slate-400">{r.id.slice(0, 8)}</span>
              </div>
              <div className="mt-1 flex items-center gap-2 text-[10px] text-slate-400">
                <span>{r.status}</span>
                <span>·</span>
                <span>{new Date(r.created_at).toLocaleString('zh-CN', { hour12: false })}</span>
              </div>
            </button>
          ))}
        </div>
      )}

      <ShortcutGroup>
        <Shortcut label="新建研究任务" hint="创建新的 run" onClick={onNewTask} />
      </ShortcutGroup>
    </div>
  );
}

export function NavPanel(props: NavPanelProps) {
  const {
    panel,
    runs,
    activeRunId,
    onClose,
    onRunSelected,
    onNewTask,
    onOpenSettings,
    onRequestUpload,
    workspaces,
    currentWorkspaceId,
    onSelectWorkspace,
    onRefreshWorkspaces,
  } = props;

  return (
    <div className="py-1">
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-500">
          {PANEL_TITLES[panel]}
        </h2>
        <button
          onClick={onClose}
          className="rounded-md px-2 py-0.5 text-xs text-slate-400 hover:bg-slate-100 hover:text-slate-600"
          aria-label="关闭面板"
        >
          ✕ 关闭
        </button>
      </div>

      {panel === 'library' && (
        <LibraryPanel onRequestUpload={onRequestUpload} onNewTask={onNewTask} />
      )}
      {panel === 'plugins' && (
        <PluginsPanel onNewTask={onNewTask} onOpenSettings={onOpenSettings} />
      )}
      {panel === 'tools' && (
        <ToolsPanel
          onRequestUpload={onRequestUpload}
          onNewTask={onNewTask}
          onOpenSettings={onOpenSettings}
        />
      )}
      {panel === 'projects' && (
        <ProjectsPanel
          runs={runs}
          activeRunId={activeRunId}
          onRunSelected={onRunSelected}
          onNewTask={onNewTask}
          workspaces={workspaces}
          currentWorkspaceId={currentWorkspaceId}
          onSelectWorkspace={onSelectWorkspace}
          onRefreshWorkspaces={onRefreshWorkspaces}
        />
      )}
    </div>
  );
}
