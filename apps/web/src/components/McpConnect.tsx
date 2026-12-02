import React, { useEffect, useState } from 'react';
import { api } from '../api/client';

/**
 * 外部能力接入面板：MCP 三路 + A2A。
 *
 * 1) 一键接入：选预置 MCP 模板（已核验包名），只填一两个关键参数；
 * 2) 粘贴配置：把 Claude Desktop / Cursor 的 mcpServers 配置整段粘进来，批量导入；
 * 3) A2A Agent：填对方地址，读 AgentCard 列出技能，勾选即接入；
 * 4) 自定义：自己写命令或填 URL，适合内部服务。
 *
 * 方向别混：MCP 是「用它的工具」，A2A 是「把目标委派给它」。
 * 都要 admin：stdio 会真的启动本地子进程，A2A 会把目标文本发给远端。
 */

interface PresetParam {
  name: string;
  label: string;
  kind?: string;
  required?: boolean;
  placeholder?: string;
  help?: string;
}

interface Preset {
  id: string;
  name: string;
  description: string;
  transport: string;
  params: PresetParam[];
  tools_hint?: string[];
  risk_level?: string;
}

type Tab = 'preset' | 'paste' | 'a2a' | 'custom';

interface Tool {
  name: string;
  description?: string;
  input_schema?: any;
}

const DIR_LABELS: Record<string, string> = {
  desktop: '桌面',
  documents: '文档',
  downloads: '下载',
  home: '用户目录',
};

export function McpConnect({ onRegistered }: { onRegistered?: () => void }) {
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<Tab>('preset');
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  // 预置
  const [presets, setPresets] = useState<Preset[]>([]);
  const [dirs, setDirs] = useState<Record<string, string>>({});
  const [activePreset, setActivePreset] = useState<Preset | null>(null);
  const [presetValues, setPresetValues] = useState<Record<string, string>>({});
  const [installing, setInstalling] = useState(false);

  // 粘贴
  const [pasteText, setPasteText] = useState('');

  // 自定义
  const [mode, setMode] = useState<'stdio' | 'http'>('stdio');
  const [url, setUrl] = useState('http://127.0.0.1:8080/mcp');
  const [command, setCommand] = useState('npx');
  const [argsText, setArgsText] = useState('-y @modelcontextprotocol/server-filesystem');
  const [probing, setProbing] = useState(false);
  const [probe, setProbe] = useState<{ ok: boolean; server?: any; tools?: Tool[]; error?: string } | null>(null);
  const [picked, setPicked] = useState<string[]>([]);

  // A2A
  const [a2aUrl, setA2aUrl] = useState('');
  const [a2aToken, setA2aToken] = useState('');
  const [a2aProbing, setA2aProbing] = useState(false);
  const [a2aProbe, setA2aProbe] = useState<{
    ok: boolean;
    agent?: { name?: string; description?: string; version?: string; url?: string };
    protocol_version?: string;
    tools?: Tool[];
    error?: string;
  } | null>(null);
  const [a2aPicked, setA2aPicked] = useState<string[]>([]);

  useEffect(() => {
    if (!open || presets.length) return;
    (async () => {
      try {
        const data = await api.getMcpPresets();
        setPresets(data.presets || []);
        setDirs(data.env_dirs || {});
      } catch (e: any) {
        setError(e?.message ?? '读取模板失败');
      }
    })();
  }, [open, presets.length]);

  const reset = (t: Tab) => {
    setTab(t);
    setError(null);
    setMessage(null);
    setActivePreset(null);
    setProbe(null);
    setPicked([]);
    setA2aProbe(null);
    setA2aPicked([]);
  };

  const doA2aProbe = async () => {
    setA2aProbing(true);
    setError(null);
    setMessage(null);
    setA2aProbe(null);
    try {
      const res = await api.probeA2A({ url: a2aUrl.trim(), bearer: a2aToken.trim() || undefined });
      setA2aProbe(res);
      if (!res.ok) setError(res.error || '连不上这个 Agent');
      else setA2aPicked((res.tools || []).map((t) => t.name));
    } catch (e: any) {
      setError(e?.message ?? '探测失败');
    } finally {
      setA2aProbing(false);
    }
  };

  const doA2aConnect = async () => {
    if (!a2aProbe?.ok || a2aPicked.length === 0) return;
    setA2aProbing(true);
    setError(null);
    setMessage(null);
    try {
      const res = await api.connectA2A({
        url: a2aUrl.trim(),
        bearer: a2aToken.trim() || undefined,
        skills: a2aPicked,
      });
      setMessage(`已接入「${res.agent?.name || res.name}」：${res.tools.length} 个技能可委派`);
      setA2aProbe(null);
      onRegistered?.();
    } catch (e: any) {
      setError(e?.message ?? '接入失败');
    } finally {
      setA2aProbing(false);
    }
  };

  const installPreset = async () => {
    if (!activePreset) return;
    setInstalling(true);
    setError(null);
    setMessage(null);
    try {
      const res = await api.installMcpPreset(activePreset.id, presetValues);
      setMessage(`已接入「${activePreset.name}」：${res.tools.length} 个工具可用`);
      setActivePreset(null);
      onRegistered?.();
    } catch (e: any) {
      setError(e?.message ?? '接入失败');
    } finally {
      setInstalling(false);
    }
  };

  const doImport = async () => {
    if (!pasteText.trim()) return;
    setInstalling(true);
    setError(null);
    setMessage(null);
    try {
      const res = await api.importMcpConfig(pasteText);
      const failed = res.results.filter((r) => !r.ok);
      if (res.registered > 0) {
        setMessage(`导入完成：成功 ${res.registered}/${res.total}` +
          (failed.length ? `；失败 ${failed.map((f) => f.name).join('、')}` : ''));
        onRegistered?.();
      } else {
        setError(`全部失败：${failed.map((f) => `${f.name}（${f.error}）`).join('；')}`);
      }
    } catch (e: any) {
      setError(e?.message ?? '导入失败');
    } finally {
      setInstalling(false);
    }
  };

  const parseArgs = () => argsText.trim().split(/\s+/).filter(Boolean);

  const doProbe = async () => {
    setProbing(true);
    setError(null);
    setMessage(null);
    setProbe(null);
    try {
      const target = mode === 'http'
        ? { url: url.trim() }
        : { command: command.trim(), args: parseArgs() };
      const res = await api.probeMcp(target);
      setProbe(res);
      if (!res.ok) setError(res.error || '连接失败');
      else setPicked((res.tools || []).map((t) => t.name));
    } catch (e: any) {
      setError(e?.message ?? '探测失败');
    } finally {
      setProbing(false);
    }
  };

  const doRegister = async () => {
    if (!probe?.ok) return;
    setError(null);
    try {
      const name = probe.server?.name || 'mcp-server';
      await api.registerPlugin({
        plugin_id: `mcp.${name}`.replace(/[^a-zA-Z0-9_.-]/g, '-').slice(0, 64),
        name: `MCP · ${name}`,
        version: probe.server?.version || '1.0.0',
        author: 'mcp',
        entry: {
          type: 'mcp',
          ...(mode === 'http'
            ? { url: url.trim() }
            : { command: command.trim(), args: parseArgs() }),
          tools: picked,
          tool_meta: (probe.tools || [])
            .filter((t) => picked.includes(t.name))
            .map((t) => ({
              name: t.name,
              description: t.description || '',
              input_schema: t.input_schema || {},
            })),
          timeout: 180,
        },
        permissions: [],
        data_policy: { outbound: 'none' },
        risk_level: 'medium',
        rate_limit: { rps: 5, daily: 500 },
      });
      setMessage(`已接入：${name}（${picked.length} 个工具）`);
      onRegistered?.();
    } catch (e: any) {
      setError(e?.message ?? '注册失败');
    }
  };

  if (!open) {
    return (
      <button
        onClick={() => setOpen(true)}
        className="w-full rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-2 text-[12px] font-medium text-indigo-700 hover:bg-indigo-100"
      >
        + 接入 MCP / A2A
      </button>
    );
  }

  return (
    <div className="space-y-2 rounded-lg border border-indigo-200 bg-indigo-50/40 p-2.5">
      <div className="flex items-center justify-between">
        <span className="text-[12px] font-medium text-indigo-800">接入外部能力</span>
        <button onClick={() => setOpen(false)} className="text-[11px] text-slate-400 hover:text-slate-600">
          收起
        </button>
      </div>

      <div className="flex items-center gap-1">
        {([
          ['preset', '一键接入'],
          ['paste', '粘贴配置'],
          ['a2a', 'A2A Agent'],
          ['custom', '自定义'],
        ] as Array<[Tab, string]>).map(([k, label]) => (
          <button
            key={k}
            onClick={() => reset(k)}
            className={`rounded px-2 py-0.5 text-[10px] ${
              tab === k ? 'bg-indigo-600 text-white' : 'bg-white text-slate-600 ring-1 ring-slate-200'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {error && <p className="rounded bg-red-50 p-1.5 text-[10px] text-red-700">{error}</p>}
      {message && <p className="rounded bg-emerald-50 p-1.5 text-[10px] text-emerald-700">{message}</p>}

      {/* ---------------- 一键接入 ---------------- */}
      {tab === 'preset' && !activePreset && (
        <div className="space-y-1.5">
          {presets.length === 0 && <p className="text-[10px] text-slate-400">正在读取模板…</p>}
          {presets.map((p) => (
            <button
              key={p.id}
              onClick={() => {
                setActivePreset(p);
                const init: Record<string, string> = {};
                for (const prm of p.params || []) init[prm.name] = '';
                setPresetValues(init);
                setError(null);
              }}
              className="w-full rounded-lg border border-slate-200 bg-white p-2 text-left hover:border-indigo-300"
            >
              <div className="flex items-center justify-between">
                <span className="text-[12px] font-medium text-slate-800">{p.name}</span>
                <span className="text-[9px] text-slate-400">{p.transport}</span>
              </div>
              <p className="mt-0.5 text-[10px] leading-relaxed text-slate-500">{p.description}</p>
              {(p.tools_hint || []).length > 0 && (
                <p className="mt-1 truncate font-mono text-[9px] text-slate-400">
                  {(p.tools_hint || []).slice(0, 4).join(' · ')}
                </p>
              )}
            </button>
          ))}
        </div>
      )}

      {tab === 'preset' && activePreset && (
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-medium text-slate-700">{activePreset.name}</span>
            <button onClick={() => setActivePreset(null)} className="text-[10px] text-slate-400 hover:text-slate-600">
              返回
            </button>
          </div>
          {(activePreset.params || []).length === 0 && (
            <p className="text-[10px] text-slate-500">这个模板不需要参数，直接接入即可。</p>
          )}
          {(activePreset.params || []).map((prm) => (
            <label key={prm.name} className="block">
              <span className="mb-0.5 block text-[10px] text-slate-600">
                {prm.label}
                {prm.required !== false && <span className="ml-0.5 text-red-500">*</span>}
              </span>
              <input
                value={presetValues[prm.name] ?? ''}
                onChange={(e) => setPresetValues((v) => ({ ...v, [prm.name]: e.target.value }))}
                placeholder={prm.placeholder || ''}
                className="w-full rounded border border-slate-300 px-2 py-1 font-mono text-[11px]"
              />
              {prm.kind === 'directory' && Object.keys(dirs).length > 0 && (
                <div className="mt-1 flex flex-wrap gap-1">
                  {Object.entries(dirs).map(([k, v]) => (
                    <button
                      key={k}
                      onClick={() => setPresetValues((s) => ({ ...s, [prm.name]: v }))}
                      className="rounded bg-white px-1.5 py-0.5 text-[9px] text-slate-600 ring-1 ring-slate-200 hover:ring-indigo-300"
                      title={v}
                    >
                      {DIR_LABELS[k] || k}
                    </button>
                  ))}
                </div>
              )}
              {prm.help && <span className="mt-0.5 block text-[9px] text-slate-400">{prm.help}</span>}
            </label>
          ))}
          <button
            onClick={installPreset}
            disabled={installing}
            className="w-full rounded bg-indigo-600 px-2 py-1 text-[11px] font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
          >
            {installing ? '探测并接入中…（首次会下载依赖）' : '接入'}
          </button>
        </div>
      )}

      {/* ---------------- 粘贴配置 ---------------- */}
      {tab === 'paste' && (
        <div className="space-y-1.5">
          <p className="text-[10px] leading-relaxed text-slate-500">
            把 Claude Desktop / Cursor 里的 <code className="rounded bg-white px-1">mcpServers</code> 配置整段粘进来，
            会逐个探测并注册。
          </p>
          <textarea
            value={pasteText}
            onChange={(e) => setPasteText(e.target.value)}
            rows={6}
            placeholder={'{\n  "mcpServers": {\n    "filesystem": {\n      "command": "npx",\n      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:\\\\work"]\n    }\n  }\n}'}
            className="w-full resize-none rounded border border-slate-300 px-2 py-1 font-mono text-[10px]"
          />
          <button
            onClick={doImport}
            disabled={installing || !pasteText.trim()}
            className="w-full rounded bg-slate-900 px-2 py-1 text-[11px] font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            {installing ? '导入中…' : '解析并导入'}
          </button>
        </div>
      )}

      {/* ---------------- A2A Agent ---------------- */}
      {tab === 'a2a' && (
        <div className="space-y-2">
          <p className="text-[10px] leading-relaxed text-slate-500">
            填对方 Agent 的地址，系统会读它的 <code className="rounded bg-white px-1">AgentCard</code>
            （<span className="font-mono">/.well-known/agent-card.json</span>）列出可委派的技能。
            与 MCP 的区别：MCP 是「用它的工具」，A2A 是「把目标整个交给它」。
          </p>
          <label className="block">
            <span className="mb-0.5 block text-[10px] text-slate-500">Agent 地址</span>
            <input
              value={a2aUrl}
              onChange={(e) => setA2aUrl(e.target.value)}
              className="w-full rounded border border-slate-300 px-2 py-1 font-mono text-[11px]"
              placeholder="https://other-agent.example.com"
            />
          </label>
          <label className="block">
            <span className="mb-0.5 block text-[10px] text-slate-500">
              访问令牌（可选，对方要求认证时填）
            </span>
            <input
              value={a2aToken}
              onChange={(e) => setA2aToken(e.target.value)}
              type="password"
              className="w-full rounded border border-slate-300 px-2 py-1 font-mono text-[11px]"
              placeholder="Bearer token"
            />
          </label>
          <button
            onClick={doA2aProbe}
            disabled={a2aProbing || !a2aUrl.trim()}
            className="w-full rounded bg-indigo-600 px-2 py-1 text-[11px] font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
          >
            {a2aProbing ? '读取 AgentCard 中…' : '探测技能'}
          </button>

          {a2aProbe?.ok && (
            <div className="space-y-1.5">
              <p className="text-[11px] text-slate-600">
                {a2aProbe.agent?.name} {a2aProbe.agent?.version ? `v${a2aProbe.agent.version}` : ''}
                {' · '}
                <span className="font-mono text-[10px] text-slate-400">
                  A2A {a2aProbe.protocol_version}
                </span>
                {' · '}{a2aProbe.tools?.length ?? 0} 个技能
              </p>
              {a2aProbe.agent?.description && (
                <p className="text-[10px] leading-relaxed text-slate-400">
                  {a2aProbe.agent.description}
                </p>
              )}
              <div className="max-h-40 space-y-0.5 overflow-y-auto rounded border border-slate-200 bg-white p-1.5">
                {(a2aProbe.tools || []).map((t) => (
                  <label key={t.name} className="flex items-start gap-1.5 text-[11px] text-slate-600">
                    <input
                      type="checkbox"
                      checked={a2aPicked.includes(t.name)}
                      onChange={(e) => setA2aPicked((p) =>
                        e.target.checked ? [...p, t.name] : p.filter((x) => x !== t.name))}
                      className="mt-0.5"
                    />
                    <span>
                      <span className="font-mono">{t.name}</span>
                      {t.description ? <span className="text-slate-400"> — {t.description}</span> : null}
                    </span>
                  </label>
                ))}
              </div>
              <button
                onClick={doA2aConnect}
                disabled={a2aPicked.length === 0 || a2aProbing}
                className="w-full rounded bg-slate-900 px-2 py-1 text-[11px] font-medium text-white hover:bg-slate-800 disabled:opacity-50"
              >
                接入这 {a2aPicked.length} 个技能
              </button>
            </div>
          )}
        </div>
      )}

      {/* ---------------- 自定义 ---------------- */}
      {tab === 'custom' && (
        <div className="space-y-2">
          <div className="flex items-center gap-1">
            {(['stdio', 'http'] as const).map((m) => (
              <button
                key={m}
                onClick={() => setMode(m)}
                className={`rounded px-2 py-0.5 text-[10px] ${
                  mode === m ? 'bg-indigo-600 text-white' : 'bg-white text-slate-600 ring-1 ring-slate-200'
                }`}
              >
                {m === 'stdio' ? '本地进程（stdio）' : '远程服务（HTTP）'}
              </button>
            ))}
          </div>

          {mode === 'stdio' ? (
            <>
              <label className="block">
                <span className="mb-0.5 block text-[10px] text-slate-500">启动命令（仅支持 node / npx / python / uvx 等）</span>
                <input
                  value={command}
                  onChange={(e) => setCommand(e.target.value)}
                  className="w-full rounded border border-slate-300 px-2 py-1 text-[12px]"
                  placeholder="npx"
                />
              </label>
              <label className="block">
                <span className="mb-0.5 block text-[10px] text-slate-500">参数（空格分隔）</span>
                <input
                  value={argsText}
                  onChange={(e) => setArgsText(e.target.value)}
                  className="w-full rounded border border-slate-300 px-2 py-1 font-mono text-[11px]"
                  placeholder="-y @modelcontextprotocol/server-filesystem D:\\workspace"
                />
              </label>
            </>
          ) : (
            <label className="block">
              <span className="mb-0.5 block text-[10px] text-slate-500">MCP 服务地址（streamable HTTP）</span>
              <input
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                className="w-full rounded border border-slate-300 px-2 py-1 font-mono text-[11px]"
                placeholder="https://your-server/mcp"
              />
            </label>
          )}

          <div className="flex items-center gap-2">
            <button
              onClick={doProbe}
              disabled={probing || (mode === 'stdio' ? !command.trim() : !url.trim())}
              className="rounded bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {probing ? '连接中…' : '探测工具'}
            </button>
            <span className="text-[10px] text-slate-400">会启动本地进程，约 5–30 秒</span>
          </div>

          {probe?.ok && (
            <div className="space-y-1.5">
              <p className="text-[11px] text-slate-600">
                {probe.server?.name} v{probe.server?.version} · {probe.tools?.length ?? 0} 个工具
              </p>
              <div className="max-h-40 space-y-0.5 overflow-y-auto rounded border border-slate-200 bg-white p-1.5">
                {(probe.tools || []).map((t) => (
                  <label key={t.name} className="flex items-start gap-1.5 text-[11px] text-slate-600">
                    <input
                      type="checkbox"
                      checked={picked.includes(t.name)}
                      onChange={(e) => setPicked((p) =>
                        e.target.checked ? [...p, t.name] : p.filter((x) => x !== t.name))}
                      className="mt-0.5"
                    />
                    <span>
                      <span className="font-mono">{t.name}</span>
                      {t.description ? <span className="text-slate-400"> — {t.description}</span> : null}
                    </span>
                  </label>
                ))}
              </div>
              <button
                onClick={doRegister}
                disabled={picked.length === 0}
                className="w-full rounded bg-slate-900 px-2 py-1 text-[11px] font-medium text-white hover:bg-slate-800 disabled:opacity-50"
              >
                注册这 {picked.length} 个工具
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
