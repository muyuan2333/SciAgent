import React, { useMemo } from 'react';
import { RunEvent } from '../hooks/useRunStream';
import { api } from '../api/client';

interface EventTimelineProps {
  events: RunEvent[];
  autoScroll: boolean;
}

type Row =
  | { kind: 'stage'; ev: RunEvent }
  | { kind: 'delta'; ev: RunEvent; text: string }
  | { kind: 'citation'; ev: RunEvent }
  | { kind: 'hitl'; ev: RunEvent }
  | { kind: 'tool'; ev: RunEvent }
  | { kind: 'other'; ev: RunEvent };

/** 后端 llm.delta 载荷有三种形态，必须全兼容：
 *  ① {"delta": {"text": "..."} }           单帧
 *  ② {"deltas": [{delta: {...}}, ...] }     r3 批压缩展开
 *  ③ {"text": "...", "frame_count": n }     collapse_llm_delta 聚合视图
 */
function extractDeltaText(payload: any): string {
  if (!payload) return '';
  if (typeof payload === 'string') return payload;
  if (Array.isArray(payload.deltas)) {
    return payload.deltas.map((d: any) => extractDeltaText(d)).join('');
  }
  if (typeof payload.text === 'string') return payload.text;
  const d = payload.delta;
  if (typeof d === 'string') return d;
  if (d && typeof d === 'object') {
    if (typeof d.text === 'string') return d.text;
    if (typeof d.content === 'string') return d.content;
  }
  return '';
}

function buildRows(events: RunEvent[]): Row[] {
  const rows: Row[] = [];
  let buffer: { ev: RunEvent; texts: string[] } | null = null;
  // 同一 request_id 的裁决可能由执行器与审批接口各发一次，只展示首条
  const seenDecided = new Set<string>();

  const flush = () => {
    if (!buffer) return;
    rows.push({ kind: 'delta', ev: buffer.ev, text: buffer.texts.join('') });
    buffer = null;
  };

  for (const ev of events) {
    if (ev.type === 'llm.delta') {
      const text = extractDeltaText(ev.payload);
      if (!text) continue;
      if (buffer && buffer.ev.node === ev.node) buffer.texts.push(text);
      else {
        flush();
        buffer = { ev, texts: [text] };
      }
      continue;
    }
    flush();
    if (ev.type === 'stage.changed') rows.push({ kind: 'stage', ev });
    else if (ev.type === 'citation.resolved') rows.push({ kind: 'citation', ev });
    else if (ev.type === 'hitl.request') {
      if (ev.payload?.status === 'decided') {
        const id = String(ev.payload?.request_id ?? '');
        if (seenDecided.has(id)) continue;
        seenDecided.add(id);
      }
      rows.push({ kind: 'hitl', ev });
    } else if (ev.type === 'tool.call' || ev.type === 'tool.result') {
      rows.push({ kind: 'tool', ev });
    } else rows.push({ kind: 'other', ev });
  }
  flush();
  return rows;
}

/** 阶段徽章的中文名。key 用事件 node（a9.* / a3.* / demo.*），
 *  后端 `stage` 字段是裸名（plan/replan/cancelled…），兜底再拼一次前缀查表。 */
const NODE_LABELS: Record<string, string> = {
  'a9.supervisor': '任务拆解',
  'a9.plan': '任务规划',
  'a9.search': '文献检索',
  'a9.read': '文献阅读',
  'a9.extend': '补充检索',
  'a9.memory': '记忆检索',
  'a9.memory.write': '记忆沉淀',
  'a9.verify': '证据验证',
  'a9.compute': '数据分析',
  'a9.arbitrate': '冲突仲裁',
  'a9.write': '论据撰写',
  'a9.cite': '引用标注',
  'a9.review': '论文自纠',
  'a9.replan': '回边重做',
  'a9.cancel': '运行取消',
  'a3.fanout': '并行委派',
  'a3.fanout.conflict': '并行结论分歧',
  'demo.cancel': '运行取消',
};

function stageLabel(node: string | undefined, stage: string | undefined): string {
  const n = String(node ?? '');
  if (NODE_LABELS[n]) return NODE_LABELS[n];
  const s = String(stage ?? '');
  if (NODE_LABELS[`a9.${s}`]) return NODE_LABELS[`a9.${s}`];
  if (NODE_LABELS[s]) return NODE_LABELS[s];
  return s || n;
}

/** run.finished 的 status 直出会显示英文，这里统一转中文 */
const STATUS_LABELS: Record<string, string> = {
  completed: '已完成',
  cancelled: '已取消',
  canceled: '已取消',
  failed: '失败',
  rejected: '已驳回',
  blocked: '已阻塞',
};

const TYPE_LABEL: Record<string, string> = {
  'run.started': '流程启动',
  'run.finished': '流程结束',
  'run.error': '流程异常',
  'stage.changed': '阶段切换',
  'node.started': '节点开始',
  'node.finished': '节点结束',
  'llm.delta': '模型增量',
  'tool.call': '工具调用',
  'tool.result': '工具返回',
  'hitl.request': '人工裁决',
  'citation.resolved': '引用解析',
  'format.issue': '格式问题',
  'job.progress': '作业进度',
  'audit.recorded': '审计记录',
};

function clock(ts: string): string {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return '--:--:--';
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

export function EventTimeline({ events, autoScroll }: EventTimelineProps) {
  const rows = useMemo(() => buildRows(events), [events]);
  const endRef = React.useRef<HTMLDivElement | null>(null);

  React.useEffect(() => {
    if (autoScroll && endRef.current) {
      endRef.current.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }
  }, [rows.length, autoScroll]);

  if (rows.length === 0) {
    return (
      <div className="flex h-full min-h-[280px] flex-col items-center justify-center gap-2 text-slate-400">
        <svg className="h-10 w-10" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={1.5}
            d="M13 10V3L4 14h7v7l9-11h-7z"
          />
        </svg>
        <p className="text-sm">尚无事件。创建一个运行后，事件会实时出现在这里。</p>
      </div>
    );
  }

  return (
    <div className="space-y-2">
      {rows.map((row, i) => {
        if (row.kind === 'stage') {
          const p = row.ev.payload || {};
          // 回边重做是「质量不达标后的返工」，用琥珀色把它从正常阶段流里拎出来
          const isReplan = row.ev.node === 'a9.replan';
          const scope: any = p.scope;
          return (
            <div key={i} className="flex flex-wrap items-center gap-2 py-1.5">
              <span className="h-px min-w-[24px] flex-1 bg-slate-200" />
              <span
                className={`rounded-full px-3 py-1 text-[11px] font-medium text-white ${
                  isReplan ? 'bg-amber-600' : 'bg-slate-900'
                }`}
              >
                {p.index ? `${p.index}/${p.total} · ` : ''}
                {stageLabel(row.ev.node, p.stage)}
              </span>
              <span className="text-[11px] text-slate-500">{p.description ?? ''}</span>
              {scope && (
                <span className="flex flex-wrap items-center gap-1" data-testid="replan-scope">
                  <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] text-emerald-800">
                    复用 {Number(scope.kept_count ?? 0)}
                    {Array.isArray(scope.kept_kinds) && scope.kept_kinds.length > 0
                      ? `（${scope.kept_kinds.join('/')}）`
                      : ''}
                  </span>
                  <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] text-amber-800">
                    重做 {Number(scope.rerun_count ?? 0)}
                    {Array.isArray(scope.rerun_kinds) && scope.rerun_kinds.length > 0
                      ? `（${scope.rerun_kinds.join('/')}）`
                      : ''}
                  </span>
                  {scope.mode === 'full' && (
                    <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[10px] text-slate-700">
                      无可复用节点，整趟重跑
                    </span>
                  )}
                </span>
              )}
              <span className="h-px min-w-[24px] flex-1 bg-slate-200" />
            </div>
          );
        }

        if (row.kind === 'delta') {
          return (
            <div key={i} className="flex gap-3">
              <div className="w-16 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
                {clock(row.ev.ts)}
              </div>
              <div className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-3 py-2">
                <div className="mb-1 flex items-center gap-2">
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-500">
                    {row.ev.node}
                  </span>
                  <span className="text-[10px] uppercase tracking-wider text-slate-400">
                    模型输出
                  </span>
                </div>
                <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-700">
                  {row.text}
                </p>
              </div>
            </div>
          );
        }

        if (row.kind === 'citation') {
          const p = row.ev.payload || {};
          const confidence = Number(p.confidence ?? 0);
          const hits = Number(p.hits ?? 0);
          const weak = hits === 0 || (confidence > 0 && confidence < 0.6);
          const topTitle = p.top?.[0]?.title as string | undefined;
          return (
            <div key={i} className="flex gap-3">
              <div className="w-16 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
                {clock(row.ev.ts)}
              </div>
              <div
                className={`min-w-0 flex-1 rounded-lg border px-3 py-2 ${
                  weak ? 'border-amber-300 bg-amber-50' : 'border-emerald-200 bg-emerald-50/60'
                }`}
              >
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span
                    className={`inline-flex h-4 w-4 items-center justify-center rounded-full text-[10px] font-bold text-white ${
                      weak ? 'bg-amber-500' : 'bg-emerald-500'
                    }`}
                  >
                    {weak ? '!' : '✓'}
                  </span>
                  <span className="font-semibold text-slate-800">{p.source ?? '未知来源'}</span>
                  <span className="text-slate-500">命中 {hits}</span>
                  {confidence > 0 && (
                    <span className="text-slate-500">完整度 {confidence.toFixed(2)}</span>
                  )}
                  {hits === 0 && (
                    <span className="rounded-full bg-amber-200 px-2 py-0.5 text-[10px] font-medium text-amber-800">
                      无命中
                    </span>
                  )}
                  {hits > 0 && weak && (
                    <span className="rounded-full bg-amber-200 px-2 py-0.5 text-[10px] font-medium text-amber-800">
                      弱证据
                    </span>
                  )}
                  {p.traceable === false && (
                    <span className="rounded-full bg-red-100 px-2 py-0.5 text-[10px] text-red-700">
                      不可溯源
                    </span>
                  )}
                </div>
                {topTitle && (
                  <p className="mt-1 truncate text-[11px] text-slate-600" title={topTitle}>
                    {topTitle}
                  </p>
                )}
                {!topTitle && p.note && (
                  <p className="mt-1 text-[11px] text-slate-500">{p.note}</p>
                )}
              </div>
            </div>
          );
        }

        if (row.kind === 'hitl') {
          const decided = row.ev.payload?.status === 'decided';
          return (
            <div key={i} className="flex gap-3">
              <div className="w-16 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
                {clock(row.ev.ts)}
              </div>
              <div
                className={`min-w-0 flex-1 rounded-lg border px-3 py-2 text-xs ${
                  decided
                    ? 'border-slate-200 bg-slate-50 text-slate-600'
                    : 'border-amber-300 bg-amber-50 text-amber-900'
                }`}
              >
                {decided
                  ? `人工裁决已记录：${row.ev.payload?.decision ?? ''}${
                      row.ev.payload?.reason ? `（${row.ev.payload.reason}）` : ''
                    }`
                  : `等待人工裁决：${row.ev.payload?.reason ?? ''}`}
              </div>
            </div>
          );
        }

        if (row.kind === 'tool') {
          const p: any = row.ev.payload || {};
          const isCall = row.ev.type === 'tool.call';
          const ok = p.ok !== false;
          return (
            <div key={i} className="flex gap-3">
              <div className="w-16 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
                {clock(row.ev.ts)}
              </div>
              <div
                className={`min-w-0 flex-1 rounded-lg border px-3 py-1.5 text-xs ${
                  isCall
                    ? 'border-indigo-200 bg-indigo-50/60 text-indigo-900'
                    : ok
                      ? 'border-emerald-200 bg-emerald-50/60 text-emerald-900'
                      : 'border-red-200 bg-red-50 text-red-800'
                }`}
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="rounded bg-white/70 px-1.5 py-0.5 font-mono text-[10px]">
                    {isCall ? '调用工具' : ok ? '工具返回' : '工具失败'}
                  </span>
                  <span className="font-mono text-[11px] font-medium">{p.tool ?? p.path ?? ''}</span>
                  {p.plugin_id && (
                    <span className="text-[10px] text-slate-500">@{p.plugin_id}</span>
                  )}
                  {!isCall && typeof p.duration_ms === 'number' && (
                    <span className="text-[10px] text-slate-500">{p.duration_ms} ms</span>
                  )}
                  {!isCall && typeof p.chars === 'number' && p.chars > 0 && (
                    <span className="text-[10px] text-slate-500">{p.chars} 字符</span>
                  )}
                </div>
                {isCall && p.args && (
                  <p className="mt-1 break-all font-mono text-[10px] text-slate-600">
                    {JSON.stringify(p.args).slice(0, 200)}
                  </p>
                )}
                {!isCall && p.preview && (
                  <p className="mt-1 line-clamp-2 whitespace-pre-wrap break-words text-[10px] text-slate-600">
                    {String(p.preview).slice(0, 240)}
                  </p>
                )}
                {!isCall && p.error && (
                  <p className="mt-1 break-words text-[10px] text-red-700">{p.error}</p>
                )}
              </div>
            </div>
          );
        }

        const ev = row.ev;
        const isFinish = ev.type === 'run.finished' || ev.type === 'run.error';
        const artifact = ev.payload?.artifact;
        return (
          <div key={i} className="flex gap-3">
            <div className="w-16 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
              {clock(ev.ts)}
            </div>
            <div
              className={`min-w-0 flex-1 rounded-lg border px-3 py-2 text-xs ${
                isFinish
                  ? 'border-blue-300 bg-blue-50 text-blue-900'
                  : 'border-slate-200 bg-white text-slate-600'
              }`}
            >
              <div className="flex flex-wrap items-center gap-2">
                <span className="rounded bg-slate-900/80 px-1.5 py-0.5 font-mono text-[10px] text-white">
                  {TYPE_LABEL[ev.type] ?? ev.type}
                </span>
                <span className="font-mono text-[10px] text-slate-400">{ev.node}</span>
                <span className="text-slate-600">{describeOther(ev)}</span>
                {artifact?.name && (
                  <button
                    type="button"
                    data-testid="artifact-link"
                    onClick={async () => {
                      try {
                        const blob = await api.downloadArtifact(ev.run_id, String(artifact.name));
                        const url = URL.createObjectURL(blob);
                        const a = document.createElement('a');
                        a.href = url;
                        a.download = String(artifact.name);
                        a.click();
                        setTimeout(() => URL.revokeObjectURL(url), 4000);
                      } catch (err: any) {
                        window.alert(err?.message ?? '下载失败');
                      }
                    }}
                    className="rounded-full bg-blue-600 px-2 py-0.5 text-[10px] font-medium text-white hover:bg-blue-700"
                  >
                    下载 {artifact.name}
                    {artifact.size_bytes
                      ? ` · ${(Number(artifact.size_bytes) / 1024).toFixed(1)} KB`
                      : ''}
                  </button>
                )}
                {typeof ev.payload?.output_path === 'string' && ev.payload.output_path && (
                  <span
                    className="break-all font-mono text-[10px] text-slate-500"
                    data-testid="output-path"
                  >
                    已保存到：{ev.payload.output_path}
                  </span>
                )}
                {typeof ev.payload?.output_path === 'string' && ev.payload.output_path && (
                  <button
                    type="button"
                    data-testid="reveal-link"
                    onClick={async () => {
                      try {
                        await api.revealArtifact(ev.run_id, String(artifact?.name ?? ''));
                      } catch (err: any) {
                        window.alert(err?.message ?? '打开文件夹失败');
                      }
                    }}
                    className="rounded-full border border-blue-300 bg-white px-2 py-0.5 text-[10px] font-medium text-blue-700 hover:bg-blue-50"
                  >
                    打开所在文件夹
                  </button>
                )}
              </div>
            </div>
          </div>
        );
      })}
      <div ref={endRef} />
    </div>
  );
}

function describeOther(ev: RunEvent): string {
  const p: any = ev.payload || {};
  if (ev.type === 'run.finished') {
    const label = STATUS_LABELS[String(p.status ?? '')];
    if (label) return p.note ? `${label} · ${p.note}` : label;
  }
  return summarize(ev.payload);
}

function summarize(payload: any): string {
  if (!payload || typeof payload !== 'object') return '';
  // summary 放前面：node.finished 的节点摘要（如「校验 5 条：supported 3（依据 正文 3 / 摘要 2）」）
  // 比裸 status 有用得多，而 status 永远存在，放前面会把摘要挤掉。
  // 'error' 要排在 'status' 前面：被拦住/失败的调用，用户想知道的是原因而不是状态码。
  for (const key of ['summary', 'message', 'error', 'status', 'note', 'stage', 'artifact', 'goal']) {
    const v = payload[key];
    if (v === undefined || v === null) continue;
    if (typeof v === 'string') return v;
    if (key === 'artifact' && typeof v === 'object') return `产物：${v.name ?? ''}`;
  }
  const keys = Object.keys(payload);
  return keys.length > 0 ? keys.slice(0, 4).map((k) => `${k}=${short(payload[k])}`).join(' · ') : '';
}

function short(v: any): string {
  if (typeof v === 'object') return '…';
  const s = String(v);
  return s.length > 28 ? `${s.slice(0, 28)}…` : s;
}
