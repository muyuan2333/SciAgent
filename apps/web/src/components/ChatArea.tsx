import React, { useEffect, useRef } from 'react';
import { ChatInterface } from './ChatInterface';
import { ThinkingView } from './ThinkingView';
import { EventTimeline } from './EventTimeline';
import { AgentMessagesPanel } from './AgentMessagesPanel';
import { useRunStream } from '../hooks/useRunStream';

interface RunMetaLite {
  id: string;
  goal: string;
  created_at: string;
  status: string;
}

interface ChatAreaProps {
  /** 追问产出文件后通知外层刷新右侧产物 */
  onArtifactsChanged?: () => void;
  session: any | null;
  activeRunId: string | null;
  stream: any;
  autoScroll: boolean;
  setAutoScroll: (v: boolean) => void;
  onRunCreated: (run: any) => void;
  /** 当前 run 在左侧列表里的元数据（重跑要复用它的 goal）。 */
  currentRun?: RunMetaLite | null;
  onCancel?: (runId: string) => Promise<void>;
  onRerun?: (run: RunMetaLite) => Promise<void> | void;
  /** 当前工作空间：新建 run 与上传文件都归属到这里 */
  workspaceId?: string;
}

const TERMINAL_STATUSES = ['completed', 'failed', 'cancelled', 'canceled', 'rejected', 'blocked'];

export function ChatArea({ session, activeRunId, stream, autoScroll, setAutoScroll,
  onRunCreated, currentRun, onCancel, onRerun, workspaceId,
  onArtifactsChanged }: ChatAreaProps) {
  const [tab, setTab] = React.useState<'conversation' | 'timeline' | 'thinking' | 'agents' | 'snapshot'>('conversation');
  const [busyAction, setBusyAction] = React.useState<'cancel' | 'rerun' | null>(null);
  const [actionError, setActionError] = React.useState<string | null>(null);
  const [localCancelled, setLocalCancelled] = React.useState(false);

  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (autoScroll && endRef.current) {
      endRef.current.scrollIntoView({ behavior: 'smooth', block: 'end' });
    }
  }, [stream.events.length, autoScroll]);

  // 「新建任务」会清空 activeRunId；若用户此刻停在事件流/思维链/快照 tab，
  // 输入框不会挂载，聚焦必然落空。监听同一事件把 tab 切回对话。
  useEffect(() => {
    const backToConversation = () => setTab('conversation');
    window.addEventListener('sciagent:focus-composer', backToConversation);
    return () => window.removeEventListener('sciagent:focus-composer', backToConversation);
  }, []);

  // 切换 run 时清掉上一条的操作态，避免「已取消」被带到新任务上
  useEffect(() => {
    setLocalCancelled(false);
    setActionError(null);
    setBusyAction(null);
  }, [activeRunId]);

  const terminalEvent = stream.events.find((e: any) => e.type === 'run.finished');
  const terminalStatus = terminalEvent?.payload?.status as string | undefined;
  // 取消请求返回后立刻反映到 UI，不等 SSE 终态帧（协作式取消可能还要等当前节点收尾）
  const effectiveStatus = localCancelled
    ? 'cancelled'
    : terminalStatus || currentRun?.status || '';
  const isTerminal = TERMINAL_STATUSES.includes(effectiveStatus) || Boolean(stream.finished);
  const rerunGoal = currentRun?.goal || stream.snapshot?.state?.goal || '';

  const doCancel = async () => {
    if (!activeRunId || !onCancel || busyAction) return;
    setBusyAction('cancel');
    setActionError(null);
    try {
      await onCancel(activeRunId);
      setLocalCancelled(true);
    } catch (e: any) {
      setActionError(e?.message ?? '停止失败');
    } finally {
      setBusyAction(null);
    }
  };

  const doRerun = async () => {
    if (!activeRunId || !onRerun || !rerunGoal || busyAction) return;
    setBusyAction('rerun');
    setActionError(null);
    try {
      await onRerun({
        id: activeRunId,
        goal: rerunGoal,
        created_at: currentRun?.created_at ?? '',
        status: effectiveStatus,
      });
    } catch (e: any) {
      setActionError(e?.message ?? '重跑失败');
    } finally {
      setBusyAction(null);
    }
  };

  const statusBadge = () => {
    if (!activeRunId) return { text: '未选择', cls: 'bg-slate-100 text-slate-600' };
    const stage = stream.snapshot?.state?.stage;
    if (effectiveStatus === 'cancelled' || effectiveStatus === 'canceled')
      return { text: '已取消', cls: 'bg-slate-200 text-slate-700' };
    if (effectiveStatus === 'completed' || stage === 'done')
      return { text: '已完成', cls: 'bg-emerald-100 text-emerald-700' };
    if (['failed', 'rejected', 'blocked'].includes(effectiveStatus) ||
        stream.events.some((e: any) => e.type === 'run.error'))
      return { text: '已终止', cls: 'bg-red-100 text-red-700' };
    if (stream.pending.length > 0) return { text: '等待裁决', cls: 'bg-amber-100 text-amber-800' };
    return { text: '运行中', cls: 'bg-blue-100 text-blue-700' };
  };
  const badge = statusBadge();

  return (
    <main className="flex flex-col h-[calc(100vh-60px)]">
      {/* 顶部状态栏 */}
      <div className="flex items-center justify-between px-4 py-2 border-b border-slate-200 bg-white">
        <div className="flex items-center gap-2">
          <div className="flex rounded-lg bg-slate-100 p-0.5">
            {(['conversation', 'timeline', 'thinking', 'agents', 'snapshot'] as const).map((t) => (
              <button
                key={t}
                onClick={() => setTab(t)}
                className={`rounded-md px-3 py-1.5 text-sm font-medium transition ${
                  tab === t ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'
                }`}
              >
                {t === 'conversation' ? '对话'
                  : t === 'timeline' ? '事件流'
                  : t === 'thinking' ? '思维链'
                  : t === 'agents' ? '角色协商'
                  : '快照'}
              </button>
            ))}
          </div>
          <div className="hidden sm:flex items-center gap-2 text-[11px] text-slate-500">
            <label className="flex cursor-pointer items-center gap-1.5">
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-slate-300"
              />
              自动滚动
            </label>
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${badge.cls}`}>
              {badge.text}
            </span>
          </div>
        </div>

        {activeRunId && (
          <div className="flex min-w-0 items-center gap-2">
            <span className="max-w-[240px] truncate text-sm text-slate-600" title={rerunGoal}>
              {rerunGoal || '运行中...'}
            </span>
            {!isTerminal && onCancel && (
              <button
                type="button"
                onClick={doCancel}
                disabled={busyAction === 'cancel'}
                title="请求停止：执行器将在下一个节点边界停下，当前节点会自然收尾"
                className="rounded-md border border-rose-200 bg-white px-2.5 py-1 text-xs font-medium text-rose-600 hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {busyAction === 'cancel' ? '停止中…' : '停止'}
              </button>
            )}
            {isTerminal && onRerun && rerunGoal && (
              <button
                type="button"
                onClick={doRerun}
                disabled={busyAction === 'rerun'}
                title="用同一目标新建一个运行（不复用旧 run_id）"
                className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {busyAction === 'rerun' ? '创建中…' : '重跑'}
              </button>
            )}
            {actionError && (
              <span className="max-w-[180px] truncate text-[11px] text-rose-600" title={actionError}>
                {actionError}
              </span>
            )}
          </div>
        )}
      </div>

      {/* 主内容区域
          对话 tab 必须常驻挂载 ChatInterface：点击「新建任务」会把 activeRunId
          清空，若此时卸载输入框，用户就没有任何地方能输入第一个字（死锁）。
          其余 tab 在无运行数据时给出引导，避免出现空白或误导性的空面板。 */}
      <div className="flex-1 overflow-hidden p-4 bg-slate-50">
        {tab === 'conversation' ? (
          <div className="h-full">
            <ChatInterface
              session={session}
              onRunSelected={onRunCreated}
              runs={[]}
              activeRunId={activeRunId}
              stream={stream}
              onStartRun={onRunCreated}
              workspaceId={workspaceId}
              onArtifactsChanged={onArtifactsChanged}
            />
          </div>
        ) : activeRunId ? (
          <div className="h-full">
            {tab === 'timeline' && (
              <div className="h-full overflow-y-auto rounded-lg border border-slate-200 bg-white">
                <EventTimeline events={stream.events} autoScroll={autoScroll} />
              </div>
            )}
            {tab === 'thinking' && (
              <div className="h-full overflow-y-auto rounded-lg border border-slate-200 bg-white p-1">
                <ThinkingView events={stream.events} autoScroll={autoScroll} />
              </div>
            )}
            {tab === 'agents' && (
              <div className="h-full overflow-hidden rounded-lg border border-slate-200 bg-white">
                <AgentMessagesPanel runId={activeRunId} />
              </div>
            )}
            {tab === 'snapshot' && (
              <pre className="h-full overflow-auto rounded-lg bg-slate-900 p-4 text-[11px] leading-relaxed text-slate-100">
                {JSON.stringify(stream.snapshot ?? {}, null, 2)}
              </pre>
            )}
          </div>
        ) : (
          <div className="h-full flex items-center justify-center">
            <div className="text-center">
              <svg className="mx-auto h-12 w-12 text-slate-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M8 10h.01M12 10h.01M16 10h.01M9 16H5a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v8a2 2 0 01-2 2h-5l-5 5v-5z" />
              </svg>
              <p className="mt-4 text-lg font-medium text-slate-600">还没有运行数据</p>
              <p className="mt-1 text-sm text-slate-400">切到「对话」输入研究问题即可创建任务</p>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
