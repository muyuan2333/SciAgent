import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';

/**
 * 角色间协商：把 `agent_messages` 里的会话显示出来，并提供手动发消息的入口。
 *
 * 这里显示的都是后端**真存下来**的消息（只追加表），不是前端编的示意对话。
 * `review` 节点遇到被反驳的论断会自动发起协商，所以跑完一次 run 通常已有内容。
 *
 * 两个诚实性约束：
 * 1. 没有模型时后端不会生成回复，界面照实显示「未生成回复」及原因；
 * 2. 发消息需要指定发件/收件角色，角色列表来自 roster，不是硬编码下拉。
 */

interface Role {
  worker_id: string;
  role?: string;
  display_name?: string;
  task_kinds?: string[];
}

interface Msg {
  seq: number;
  from_role: string;
  to_role: string;
  kind: string;
  content: string;
  reply_to?: number | null;
  created_at?: string;
}

const KIND_LABEL: Record<string, string> = {
  question: '提问',
  reply: '回复',
  position: '立场',
  note: '备注',
};

function roleName(roles: Role[], id: string): string {
  const hit = roles.find((r) => r.worker_id === id || r.role === id);
  return hit?.display_name || id;
}

export function AgentMessagesPanel({ runId }: { runId: string }) {
  const [roles, setRoles] = useState<Role[]>([]);
  const [messages, setMessages] = useState<Msg[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [text, setText] = useState('');
  const [awaitReply, setAwaitReply] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const res = await api.listAgentMessages(runId);
      setMessages(Array.isArray(res?.messages) ? res.messages : []);
    } catch (e: any) {
      setError(e?.message ?? '读取协商记录失败');
      setMessages([]);
    }
  }, [runId]);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await api.listAgentRoles();
        if (!alive) return;
        const list: Role[] = Array.isArray(res?.roles) ? res.roles : [];
        setRoles(list);
        if (list.length >= 1) {
          setFrom((v) => v || list[0].worker_id);
          setTo((v) => v || (list[1]?.worker_id ?? list[0].worker_id));
        }
      } catch {
        /* 角色列表拿不到不影响看记录 */
      }
    })();
    void load();
    return () => { alive = false; };
  }, [load]);

  const submit = async () => {
    if (!text.trim() || !from || !to) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await api.sendAgentMessage({
        run_id: runId, from_role: from, to_role: to,
        content: text.trim(), await_reply: awaitReply,
      });
      if (awaitReply && !res?.replied) {
        // 后端没生成回复（多为未配模型）：如实提示，不假装对方已回应
        setNotice(`消息已保存，但未生成回复：${res?.reason ?? '未知原因'}`);
      }
      setText('');
      await load();
    } catch (e: any) {
      setError(e?.message ?? '发送失败');
    } finally {
      setBusy(false);
    }
  };

  const canSend = Boolean(text.trim() && from && to && !busy);

  return (
    <div className="flex h-full flex-col gap-2 overflow-hidden p-3">
      <div className="flex items-center justify-between gap-2">
        <div className="text-[11px] text-slate-500">
          角色之间互相发的消息，按时间顺序；`review` 遇到被反驳的论断会自动发起一轮。
        </div>
        <button
          onClick={() => void load()}
          className="shrink-0 rounded border border-slate-300 px-2 py-0.5 text-[11px] text-slate-600 hover:bg-slate-50"
        >
          刷新
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto rounded border border-slate-200 bg-white p-2">
        {messages === null && <div className="text-[11px] text-slate-400">读取中…</div>}
        {messages !== null && messages.length === 0 && (
          <div className="text-[11px] text-slate-400">
            本运行还没有角色间消息。若已有论断被语义校验驳回，`review` 会自动发起协商；
            也可以在下方手动发一条。
          </div>
        )}
        {messages !== null && messages.length > 0 && (
          <ul className="space-y-2">
            {messages.map((m) => {
              const isReply = m.kind === 'reply';
              return (
                <li
                  key={m.seq}
                  className={`rounded border px-2 py-1.5 ${
                    isReply
                      ? 'border-emerald-200 bg-emerald-50/60'
                      : 'border-slate-200 bg-slate-50'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
                    <span className="font-mono">#{m.seq}</span>
                    <span className="rounded bg-white px-1 py-[1px] font-medium text-slate-700">
                      {roleName(roles, m.from_role)} → {roleName(roles, m.to_role)}
                    </span>
                    <span className="rounded bg-white px-1 py-[1px]">
                      {KIND_LABEL[m.kind] ?? m.kind}
                    </span>
                    {m.reply_to != null && <span>回复 #{m.reply_to}</span>}
                  </div>
                  <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-slate-700">
                    {m.content}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {notice && (
        <div className="rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[10px] text-amber-700">
          {notice}
        </div>
      )}
      {error && (
        <div className="rounded border border-rose-200 bg-rose-50 px-2 py-1 text-[10px] text-rose-700">
          {error}
        </div>
      )}

      <div className="rounded border border-slate-200 bg-slate-50 p-2">
        <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-slate-600">
          <span>发件</span>
          <select
            value={from}
            onChange={(e) => setFrom(e.target.value)}
            className="rounded border border-slate-300 bg-white px-1 py-0.5 text-[10px]"
          >
            {roles.map((r) => (
              <option key={r.worker_id} value={r.worker_id}>
                {r.display_name || r.worker_id}
              </option>
            ))}
          </select>
          <span>收件</span>
          <select
            value={to}
            onChange={(e) => setTo(e.target.value)}
            className="rounded border border-slate-300 bg-white px-1 py-0.5 text-[10px]"
          >
            {roles.map((r) => (
              <option key={r.worker_id} value={r.worker_id}>
                {r.display_name || r.worker_id}
              </option>
            ))}
          </select>
          <label className="ml-1 flex items-center gap-1">
            <input
              type="checkbox"
              checked={awaitReply}
              onChange={(e) => setAwaitReply(e.target.checked)}
              className="h-3 w-3 rounded border-slate-300"
            />
            等对方回复
          </label>
          <span className="text-slate-400">（等回复要配好模型）</span>
        </div>
        <div className="mt-1.5 flex items-end gap-1.5">
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={2}
            placeholder="例如：这条结论你有异议吗？依据是原文哪一句？"
            className="min-h-[38px] flex-1 resize-none rounded border border-slate-300 px-1.5 py-1 text-[11px]"
          />
          <button
            onClick={() => void submit()}
            disabled={!canSend}
            className="shrink-0 rounded bg-indigo-600 px-2.5 py-1 text-[11px] text-white hover:bg-indigo-700 disabled:opacity-50"
          >
            {busy ? '发送中…' : '发送'}
          </button>
        </div>
      </div>
    </div>
  );
}

export default AgentMessagesPanel;
