import React, { useMemo } from 'react';
import { RunEvent } from '../hooks/useRunStream';

interface ThinkingViewProps {
  events: RunEvent[];
  autoScroll: boolean;
}

type ThinkingStep = {
  type: 'node_started' | 'prompt' | 'thinking' | 'response' | 'node_finished';
  ts: string;
  node: string;
  content: string;
  label: string;
  category?: string;
  confidence?: number;
};

const NODE_LABELS: Record<string, string> = {
  'a9.supervisor': '任务拆解',
  'a9.plan': '任务规划',
  'a9.search': '文献检索',
  'a9.read': '文献阅读',
  'a9.extend': '补充检索',
  'a9.memory': '记忆检索',
  'a9.verify': '证据验证',
  'a9.compute': '数据分析',
  'a9.arbitrate': '冲突仲裁',
  'a9.write': '论据撰写',
  'a9.cite': '引用标注',
  'a9.review': '论文自纠',
};

const CATEGORY_LABELS: Record<string, string> = {
  'plan': '推理路径',
  'read': '文献提取',
  'verify': '证据判定',
  'write': '写作过程',
};

function extractThinkingSteps(events: RunEvent[]): ThinkingStep[] {
  const steps: ThinkingStep[] = [];
  const timeline: Map<string, any[]> = new Map();

  // 按节点分组事件
  for (const ev of events) {
    if (ev.type === 'node.started') {
      if (!timeline.has(ev.node)) {
        timeline.set(ev.node, []);
      }
      const target = timeline.get(ev.node)!;
      target.push({ type: 'node_started', ts: ev.ts, node: ev.node });
    } else if (ev.type === 'llm.delta') {
      if (!timeline.has(ev.node)) {
        timeline.set(ev.node, []);
      }
      const delta = extractDelta(ev.payload);
      if (delta) {
        const target = timeline.get(ev.node)!;
        target.push({ type: 'llm.delta', ts: ev.ts, node: ev.node, ...delta });
      }
    } else if (ev.type === 'node.finished') {
      if (!timeline.has(ev.node)) {
        timeline.set(ev.node, []);
      }
      const target = timeline.get(ev.node)!;
      target.push({ type: 'node_finished', ts: ev.ts, node: ev.node });
    }
  }

  // 转换为思考步骤
  for (const [node, events] of timeline) {
    let isThinking = false;
    let buffer = '';
    let bufferStart = '';

    for (const ev of events) {
      // console.log('evt', ev);
      if (ev.type === 'node_started') {
        steps.push({
          type: 'node_started',
          ts: ev.ts,
          node: ev.node,
          content: `开始执行 ${NODE_LABELS[node] || ev.node} 任务`,
          label: NODE_LABELS[node] || ev.node,
          category: 'node',
        });
      } else if (ev.type === 'node_finished') {
        if (buffer && isThinking) {
          steps.push({
            type: 'response',
            ts: ev.ts,
            node: ev.node,
            content: buffer,
            label: '思考输出',
            category: 'response',
          });
        }
        buffer = '';
        isThinking = false;
        const nodeSummary = String((ev.payload as any)?.summary || '').trim();
        const nodeLabel = NODE_LABELS[ev.node] || ev.node;
        steps.push({
          type: 'node_finished',
          ts: ev.ts,
          node: ev.node,
          content: nodeSummary ? `${nodeLabel}：${nodeSummary}` : `完成 ${nodeLabel} 任务`,
          label: '任务结束',
          category: 'node',
        });
      } else if (ev.type === 'llm.delta' && (ev.node === 'a9.verify' || ev.node === 'a9.read' || ev.node === 'a9.write' || ev.node === 'a9.review' || ev.node === 'a9.plan')) {
        if (!isThinking) {
          steps.push({
            type: 'thinking',
            ts: ev.ts,
            node: ev.node,
            content: `> 思考开始 (${ev.node})`,
            label: '思考过程',
            category: 'prompt',
          });
          buffer = bufferStart = '';
        }
        if (ev.node === 'a9.verify' && events[0].type === 'llm.delta' && (events[0].ts === ev.ts || buffer)) {
          // 验证阶段有多个人的推理步骤，不能简单合并
        }

        // 对于 verify 类事件，需要合并多个查重结果
        if (ev.node === 'a9.verify') {
          // 整合验证结果
          buffer += bufferStart + ev.delta;
          bufferStart = '';
        } else {
          buffer += ev.delta;
        }
        isThinking = true;
      }
    }
  }

  return steps;
}

function extractDelta(payload: any): { delta: string; text: string } {
  if (!payload) return { delta: '', text: '' };
  if (typeof payload === 'string') return { delta: payload, text: payload };
  if (Array.isArray(payload.deltas)) {
    return payload.deltas.reduce((acc: { delta: string; text: string }, d: any) => {
      const nested = extractDelta(d);
      return { delta: acc.delta + nested.delta, text: acc.text + nested.text };
    }, { delta: '', text: '' });
  }
  if (typeof payload.text === 'string') return { delta: payload.text, text: payload.text };
  if (typeof payload.delta === 'string') return { delta: payload.delta, text: payload.delta };
  if (payload.delta?.text) return { delta: payload.delta.text, text: payload.delta.text };
  return { delta: '', text: '' };
}

function ThinkingStepComponent({ step }: { step: ThinkingStep }) {
  if (step.category === 'node' || step.category === 'response') {
    // 简化信息，只显示关键部分
    return (
      <div className="flex gap-3">
        <div className="w-20 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
          {new Date(step.ts).toLocaleTimeString('zh-CN', { hour12: false })}
        </div>
        <div className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-blue-50 px-3 py-2">
          <div className="mb-1 flex items-center gap-2">
            <span className="rounded bg-blue-100 px-1.5 py-0.5 font-mono text-[10px] text-blue-700">
              {step.label}
            </span>
            {step.content.length > 80 && (
              <span className="text-[10px] text-slate-400">
                完整内容 ({step.content.length} 字符)
              </span>
            )}
          </div>
          <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-700">
            {step.content.length > 200 ? step.content.substring(0, 200) + '...' : step.content}
          </p>
          {step.content.length > 200 && (
            <details className="mt-2">
              <summary className="text-[11px] text-blue-600 cursor-pointer">
                查看完整内容
              </summary>
              <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-700 mt-2">
                {step.content}
              </p>
            </details>
          )}
        </div>
      </div>
    );
  }

  // prompt/thinking 类显示
  return (
    <div className="flex gap-3">
      <div className="w-20 shrink-0 pt-1 text-right font-mono text-[10px] text-slate-400">
        {new Date(step.ts).toLocaleTimeString('zh-CN', { hour12: false })}
      </div>
      <div className="min-w-0 flex-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2">
        <div className="mb-1 flex items-center gap-2">
          <span className="rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[10px] text-amber-700">
            {step.label}
          </span>
          <span className="text-[10px] uppercase tracking-wider text-slate-400">
            思考中
          </span>
        </div>
        <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-700">
          {step.content}
        </p>
      </div>
    </div>
  );
}

export function ThinkingView({ events, autoScroll }: ThinkingViewProps) {
  const thinkingSteps = useMemo(() => extractThinkingSteps(events), [events]);
  const endRef = React.useRef<HTMLDivElement | null>(null);

  React.useEffect(() => {
    if (autoScroll && endRef.current) {
      endRef.current.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }
  }, [thinkingSteps.length, autoScroll]);

  return (
    <div className="space-y-2">
      {thinkingSteps.length === 0 ? (
        <div className="flex h-full min-h-[280px] flex-col items-center justify-center gap-2 text-slate-400">
          <svg className="h-10 w-10" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={1.5}
              d="M13 10V3L4 14h7v7l9-11h-7z"
            />
          </svg>
          <p className="text-sm">暂无思考过程。创建一个运行后，模型推理过程会实时显示。</p>
        </div>
      ) : (
        <div className="space-y-2">
          {thinkingSteps.map((step, i) => (
            <ThinkingStepComponent key={i} step={step} />
          ))}
          <div ref={endRef} />
        </div>
      )}
    </div>
  );
}
