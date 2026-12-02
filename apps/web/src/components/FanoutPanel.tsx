import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api/client';

/**
 * 多 Agent 并行委派面板。
 *
 * 这里并行的是**不同 Agent 之间**的调用：每一路独立、互不共享状态，所以可以真并发。
 * DAG 内部的节点仍是顺序执行（共享 RunContext，并发写会互相覆盖），那是另一件事。
 *
 * 界面上刻意把「总耗时 vs 串行需要的耗时」摆在一起——并行的收益要能被看见，
 * 否则用户没法判断它到底有没有同时在跑。
 */

interface Plugin {
  plugin_id: string;
  name: string;
  entry_type?: string;
  tools?: string[];
  tool_meta?: Array<{ name: string; description?: string }>;
  enabled?: boolean;
}

interface Route {
  id: string;
  pluginId: string;
  tool: string;
  goal: string;
  label: string;
}

interface BranchResult {
  label: string;
  plugin_id: string;
  tool: string;
  ok: boolean;
  state?: string;
  elapsed_ms: number;
  chars: number;
  text: string;
  error?: string;
  message?: string;
  task_id?: string;
}

interface Conflict {
  conflict_id: string;
  claim_key: string;
  kind: 'polarity' | 'numeric';
  summary: string;
  positions: Array<{
    label: string; plugin_id: string; key: string; text: string;
    polarity: number; numbers: number[]; explicit: boolean; confidence: number;
  }>;
  resolution: string;
  hint: string;
}

interface FanoutResult {
  ok: boolean;
  summary: {
    total: number; succeeded: number; failed: number;
    concurrency: number; elapsed_ms: number; serial_baseline_ms: number;
    conflict_count: number; consensus: string;
  };
  results: BranchResult[];
  joined_text: string;
  conflicts: Conflict[];
  consensus: {
    status: 'conflict' | 'aligned' | 'insufficient';
    comparable: number;
    note: string;
  };
}

const MAX_ROUTES = 8;

let seq = 0;
const newRoute = (plugin?: Plugin): Route => ({
  id: `r${++seq}`,
  pluginId: plugin?.plugin_id ?? '',
  tool: plugin?.tools?.[0] ?? 'send',
  goal: '',
  label: '',
});

const fmtMs = (ms: number) => (ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`);

export function FanoutPanel({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [plugins, setPlugins] = useState<Plugin[]>([]);
  const [routes, setRoutes] = useState<Route[]>([newRoute()]);
  const [concurrency, setConcurrency] = useState(4);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<FanoutResult | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const loadPlugins = useCallback(async () => {
    try {
      const data = await api.listPlugins();
      const list: Plugin[] = (data.plugins || data || []).filter(
        (p: Plugin) => p.enabled !== false && (p.tools || []).length > 0
      );
      setPlugins(list);
    } catch (e: any) {
      setError(e?.message ?? '读取已接入能力失败');
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    void loadPlugins();
  }, [open, loadPlugins]);

  const usable = useMemo(() => plugins, [plugins]);

  const addRoute = () => {
    if (routes.length >= MAX_ROUTES) return;
    const used = new Set(routes.map((r) => r.pluginId));
    const next = usable.find((p) => !used.has(p.plugin_id)) ?? usable[0];
    setRoutes((r) => [...r, newRoute(next)]);
  };

  const patch = (id: string, fields: Partial<Route>) =>
    setRoutes((list) => list.map((r) => (r.id === id ? { ...r, ...fields } : r)));

  const remove = (id: string) =>
    setRoutes((list) => (list.length === 1 ? list : list.filter((r) => r.id !== id)));

  const pluginOf = (pluginId: string) => usable.find((p) => p.plugin_id === pluginId);

  const buildTargets = () => {
    const out: Array<{ plugin_id: string; tool: string; params: any; label: string }> = [];
    for (const [i, r] of routes.entries()) {
      if (!r.pluginId) throw new Error(`第 ${i + 1} 路还没选 Agent`);
      if (!r.goal.trim()) throw new Error(`第 ${i + 1} 路没填目标`);
      const p = pluginOf(r.pluginId);
      // A2A 的入口就是「目标文本」；MCP 等其它类型允许直接填 JSON 参数
      let params: any;
      if (p?.entry_type === 'a2a') {
        params = { text: r.goal.trim() };
      } else {
        const raw = r.goal.trim();
        if (raw.startsWith('{')) {
          try {
            params = JSON.parse(raw);
          } catch {
            throw new Error(`第 ${i + 1} 路的参数不是合法 JSON`);
          }
        } else {
          params = { text: raw };
        }
      }
      out.push({
        plugin_id: r.pluginId,
        tool: r.tool || 'send',
        params,
        label: r.label.trim() || `${p?.name || r.pluginId}·${r.tool}`,
      });
    }
    return out;
  };

  const run = async () => {
    setError(null);
    setResult(null);
    let targets: ReturnType<typeof buildTargets>;
    try {
      targets = buildTargets();
    } catch (e: any) {
      setError(e.message);
      return;
    }
    setRunning(true);
    const started = performance.now();
    try {
      const res = await api.fanout(targets, { maxConcurrency: concurrency });
      setResult(res);
      void started;
    } catch (e: any) {
      setError(e?.message ?? '委派失败');
    } finally {
      setRunning(false);
    }
  };

  if (!open) return null;

  const summary = result?.summary;
  const speedup = summary && summary.serial_baseline_ms > 0
    ? Math.max(0, 1 - summary.elapsed_ms / summary.serial_baseline_ms)
    : 0;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4">
      <div className="flex max-h-[88vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl bg-white shadow-xl">
        <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
          <div>
            <h3 className="text-sm font-semibold text-slate-800">并行委派</h3>
            <p className="mt-0.5 text-[11px] text-slate-500">
              同一个目标同时问多个 Agent，各自独立执行，全部结束后汇总
            </p>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-slate-600" aria-label="关闭">
            ✕
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-4 py-3">
          {usable.length === 0 && (
            <p className="rounded bg-amber-50 p-2 text-[11px] text-amber-700">
              还没有已接入的 Agent。先到「接入外部能力」里接入一个 A2A Agent 或 MCP 服务。
            </p>
          )}

          {error && (
            <p className="mb-2 rounded bg-red-50 p-2 text-[11px] text-red-700">{error}</p>
          )}

          <div className="space-y-2">
            {routes.map((r, i) => {
              const p = pluginOf(r.pluginId);
              const tools = p?.tools || [];
              return (
                <div key={r.id} className="rounded-xl border border-slate-200 p-2.5">
                  <div className="flex items-center gap-1.5">
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-500">
                      {i + 1}
                    </span>
                    <select
                      value={r.pluginId}
                      onChange={(e) => {
                        const next = pluginOf(e.target.value);
                        patch(r.id, {
                          pluginId: e.target.value,
                          tool: next?.tools?.[0] ?? 'send',
                        });
                      }}
                      className="min-w-0 flex-1 rounded border border-slate-300 px-1.5 py-1 text-[11px]"
                    >
                      <option value="">选择 Agent…</option>
                      {usable.map((pl) => (
                        <option key={pl.plugin_id} value={pl.plugin_id}>
                          {pl.name}（{pl.entry_type}）
                        </option>
                      ))}
                    </select>
                    <select
                      value={r.tool}
                      onChange={(e) => patch(r.id, { tool: e.target.value })}
                      className="w-32 rounded border border-slate-300 px-1.5 py-1 text-[11px]"
                    >
                      {(tools.length ? tools : ['send']).map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </select>
                    <button
                      onClick={() => remove(r.id)}
                      disabled={routes.length === 1}
                      className="rounded px-1.5 py-1 text-[11px] text-slate-400 hover:text-red-600 disabled:opacity-30"
                      aria-label="删除这一路"
                    >
                      ✕
                    </button>
                  </div>
                  <div className="mt-1.5 flex gap-1.5">
                    <input
                      value={r.label}
                      onChange={(e) => patch(r.id, { label: e.target.value })}
                      placeholder="路标（可选）"
                      className="w-28 rounded border border-slate-300 px-1.5 py-1 text-[11px]"
                    />
                    <input
                      value={r.goal}
                      onChange={(e) => patch(r.id, { goal: e.target.value })}
                      placeholder={
                        p?.entry_type === 'a2a'
                          ? '要交给它的目标，例：CRISPR 脱靶检测的主要方法'
                          : '目标文本，或直接填 JSON 参数 {"key": "value"}'
                      }
                      className="min-w-0 flex-1 rounded border border-slate-300 px-1.5 py-1 text-[11px]"
                    />
                  </div>
                </div>
              );
            })}
          </div>

          <div className="mt-2 flex items-center gap-2">
            <button
              onClick={addRoute}
              disabled={routes.length >= MAX_ROUTES || usable.length === 0}
              className="rounded border border-indigo-200 bg-indigo-50 px-2 py-1 text-[11px] font-medium text-indigo-700 hover:bg-indigo-100 disabled:opacity-40"
            >
              + 再加一路
            </button>
            <label className="flex items-center gap-1 text-[11px] text-slate-500">
              并发
              <select
                value={concurrency}
                onChange={(e) => setConcurrency(Number(e.target.value))}
                className="rounded border border-slate-300 px-1 py-0.5 text-[11px]"
              >
                {[1, 2, 3, 4, 6, 8].map((n) => (
                  <option key={n} value={n}>{n}</option>
                ))}
              </select>
            </label>
            <button
              onClick={run}
              disabled={running || usable.length === 0}
              className="ml-auto rounded bg-slate-900 px-3 py-1.5 text-[11px] font-medium text-white hover:bg-slate-800 disabled:opacity-40"
            >
              {running ? `委派中…（${routes.length} 路）` : `同时派给 ${routes.length} 个 Agent`}
            </button>
          </div>

          {/* ---------------- 结果 ---------------- */}
          {summary && (
            <div className="mt-3 rounded-xl bg-slate-50 p-3">
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[11px]">
                <span className="font-semibold text-slate-800">
                  {summary.total} 路完成：{summary.succeeded} 成功
                  {summary.failed > 0 ? ` · ${summary.failed} 失败` : ''}
                </span>
                <span className="text-slate-500">并发 {summary.concurrency}</span>
                <span className="text-slate-500">总耗时 {fmtMs(summary.elapsed_ms)}</span>
                {summary.serial_baseline_ms > 0 && (
                  <span className="text-slate-400">
                    逐个跑需 {fmtMs(summary.serial_baseline_ms)}
                  </span>
                )}
                {speedup > 0.05 && (
                  <span className="rounded bg-emerald-100 px-1.5 py-0.5 font-medium text-emerald-700">
                    省了 {Math.round(speedup * 100)}%
                  </span>
                )}
              </div>

              {/* 两行对比条：并行的收益要看得见 */}
              {summary.serial_baseline_ms > 0 && (
                <div className="mt-2 space-y-1">
                  <div className="flex items-center gap-1.5">
                    <span className="w-10 text-[10px] text-slate-400">并行</span>
                    <div className="h-1.5 flex-1 overflow-hidden rounded bg-slate-200">
                      <div
                        className="h-full rounded bg-blue-500"
                        style={{ width: `${Math.max(2, (summary.elapsed_ms / summary.serial_baseline_ms) * 100)}%` }}
                      />
                    </div>
                    <span className="w-12 text-right text-[10px] text-slate-500">
                      {fmtMs(summary.elapsed_ms)}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span className="w-10 text-[10px] text-slate-400">逐个</span>
                    <div className="h-1.5 flex-1 overflow-hidden rounded bg-slate-200">
                      <div className="h-full w-full rounded bg-slate-400" />
                    </div>
                    <span className="w-12 text-right text-[10px] text-slate-500">
                      {fmtMs(summary.serial_baseline_ms)}
                    </span>
                  </div>
                </div>
              )}

              {/* 一致性判定：矛盾必须显式暴露，不能藏在拼接后的长文里 */}
              {result!.consensus && (
                result!.consensus.status === 'conflict' ? (
                  <div className="mt-3 rounded-lg border border-amber-300 bg-amber-50 p-2.5">
                    <div className="flex items-center gap-2 text-[11px] font-semibold text-amber-800">
                      <span>⚠ 检出 {result!.conflicts.length} 处疑似结论分歧</span>
                      <span className="rounded bg-amber-200 px-1.5 py-0.5 text-[10px] font-medium">
                        未自动择一
                      </span>
                    </div>
                    <p className="mt-1 text-[10px] text-amber-700">
                      启发式判定，仅覆盖「同一命题被肯定又否定 / 同一指标数值差距显著」，不代表语义裁决。
                    </p>
                    <div className="mt-2 space-y-2">
                      {result!.conflicts.map((c) => (
                        <div key={c.conflict_id} className="rounded border border-amber-200 bg-white p-2">
                          <div className="text-[11px] font-medium text-slate-700">
                            <span className="mr-1.5 rounded bg-amber-100 px-1 py-0.5 text-[10px] text-amber-800">
                              {c.kind === 'polarity' ? '结论相反' : '数值分歧'}
                            </span>
                            {c.summary}
                          </div>
                          <ul className="mt-1.5 space-y-1">
                            {c.positions.map((p, i) => (
                              <li key={`${p.label}-${i}`} className="text-[10px] text-slate-600">
                                <span className="font-medium text-slate-700">{p.label}</span>
                                <span className="mx-1 text-slate-400">·</span>
                                {p.text}
                                {p.polarity < 0 && (
                                  <span className="ml-1 rounded bg-slate-100 px-1 text-[9px] text-slate-500">
                                    否定
                                  </span>
                                )}
                              </li>
                            ))}
                          </ul>
                          <p className="mt-1.5 text-[10px] text-amber-700">{c.hint}</p>
                        </div>
                      ))}
                    </div>
                  </div>
                ) : (
                  <p className={`mt-2 rounded px-2 py-1.5 text-[10px] ${
                    result!.consensus.status === 'aligned'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-slate-100 text-slate-500'
                  }`}>
                    {result!.consensus.note}
                  </p>
                )
              )}

              <div className="mt-2 space-y-1.5">
                {result!.results.map((r) => {
                  const key = `${r.plugin_id}:${r.label}`;
                  const open = !!expanded[key];
                  return (
                    <div key={key} className="rounded-lg border border-slate-200 bg-white p-2">
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]">
                        <span className={`h-1.5 w-1.5 rounded-full ${r.ok ? 'bg-emerald-500' : 'bg-red-500'}`} />
                        <span className="font-medium text-slate-700">{r.label}</span>
                        <span className="text-slate-400">{r.plugin_id}·{r.tool}</span>
                        <span className={r.ok ? 'text-emerald-600' : 'text-red-600'}>
                          {r.ok ? '成功' : r.error}
                        </span>
                        <span className="text-slate-400">{fmtMs(r.elapsed_ms)}</span>
                        {r.chars > 0 && <span className="text-slate-400">{r.chars} 字</span>}
                        {r.text && (
                          <button
                            onClick={() => setExpanded((s) => ({ ...s, [key]: !open }))}
                            className="ml-auto text-[10px] text-indigo-600 hover:underline"
                          >
                            {open ? '收起' : '展开'}
                          </button>
                        )}
                      </div>
                      {!r.ok && r.message && (
                        <p className="mt-1 text-[10px] text-red-500">{r.message}</p>
                      )}
                      {r.text && (
                        <pre
                          className={`mt-1 whitespace-pre-wrap break-words text-[10px] leading-relaxed text-slate-600 ${
                            open ? '' : 'line-clamp-2'
                          }`}
                        >
                          {r.text}
                        </pre>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
