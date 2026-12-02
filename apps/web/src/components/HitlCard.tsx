import React, { useMemo, useState } from 'react';
import { HitlItem } from '../hooks/useRunStream';

interface HitlCardProps {
  item: HitlItem;
  onDecide: (
    requestId: string,
    decision: 'approve' | 'reject' | 'edit',
    extra?: { reason?: string; patch?: Record<string, any> }
  ) => Promise<boolean>;
}

const PATCH_ALLOWED_HINT = '可用字段：brief / constraints / priority / brief.length / compute_specs';

export function HitlCard({ item, onDecide }: HitlCardProps) {
  const [busy, setBusy] = useState<null | 'approve' | 'reject' | 'edit'>(null);
  const [showEdit, setShowEdit] = useState(false);
  const [showReject, setShowReject] = useState(false);
  const [rejectReason, setRejectReason] = useState('');
  const [patchText, setPatchText] = useState('');
  const [localError, setLocalError] = useState<string | null>(null);

  const executionPretty = useMemo(() => {
    try {
      return JSON.stringify(JSON.parse(item.execution), null, 2);
    } catch {
      return item.execution;
    }
  }, [item.execution]);

  const submit = async (
    decision: 'approve' | 'reject' | 'edit',
    extra: { reason?: string; patch?: Record<string, any> } = {}
  ) => {
    setLocalError(null);
    setBusy(decision);
    const ok = await onDecide(item.request_id, decision, extra);
    setBusy(null);
    if (!ok) setLocalError('裁决未生效，请检查后端日志后重试');
  };

  const handleEdit = async () => {
    let patch: Record<string, any>;
    try {
      patch = patchText.trim() ? JSON.parse(patchText) : {};
    } catch {
      setLocalError('参数补丁不是合法 JSON');
      return;
    }
    if (Object.keys(patch).length === 0) {
      setLocalError('请至少填写一个要覆盖的字段');
      return;
    }
    await submit('edit', { patch, reason: '人工调整参数后放行' });
    setShowEdit(false);
  };

  return (
    <div
      data-testid="hitl-card"
      className="rounded-xl border border-amber-200 bg-amber-50/60 shadow-sm overflow-hidden"
    >
      <div className="px-4 py-2.5 bg-amber-100/80 border-b border-amber-200 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-amber-500 text-white text-xs font-bold">
            !
          </span>
          <span className="text-sm font-semibold text-amber-900">待人工裁决</span>
        </div>
        <span className="font-mono text-[11px] text-amber-700">{item.request_id}</span>
      </div>

      <div className="p-4 space-y-3 text-sm">
        <Field label="裁决原因">{item.reason}</Field>
        <Field label="当前假设" mono>
          {item.hypothesis}
        </Field>
        {item.step && (
          <Field label="待执行计算" mono tone="blue">
            {item.step}
          </Field>
        )}
        {item.execution && (
          <div>
            <div className="text-[11px] uppercase tracking-wider text-slate-500 mb-1">执行参数</div>
            <pre className="max-h-32 overflow-auto rounded-lg bg-slate-900 text-slate-100 p-3 text-[11px] leading-relaxed font-mono">
              {executionPretty}
            </pre>
          </div>
        )}
        <div className="flex items-center justify-between rounded-lg bg-white border border-slate-200 px-3 py-2">
          <span className="text-xs text-slate-500">预估成本</span>
          <span className="font-mono text-sm font-semibold text-orange-600">
            ¥{item.estimated_cost.toFixed(3)}
          </span>
        </div>

        {localError && (
          <p className="text-xs text-red-600 bg-red-50 border border-red-200 rounded-md px-2 py-1.5">
            {localError}
          </p>
        )}

        <div className="grid grid-cols-3 gap-2 pt-1">
          <button
            type="button"
            data-testid="hitl-approve"
            disabled={busy !== null}
            onClick={() => submit('approve')}
            className="rounded-lg bg-emerald-600 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
          >
            {busy === 'approve' ? '提交中…' : '批准'}
          </button>
          <button
            type="button"
            disabled={busy !== null}
            onClick={() => {
              setShowEdit((v) => !v);
              setShowReject(false);
            }}
            className="rounded-lg bg-slate-800 px-3 py-2 text-sm font-medium text-white hover:bg-slate-900 disabled:opacity-50"
          >
            编辑后放行
          </button>
          <button
            type="button"
            disabled={busy !== null}
            onClick={() => {
              setShowReject((v) => !v);
              setShowEdit(false);
            }}
            className="rounded-lg bg-red-600 px-3 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
          >
            驳回
          </button>
        </div>

        {showReject && (
          <div className="rounded-lg border border-red-200 bg-white p-3 space-y-2">
            <label className="text-xs font-medium text-slate-600">驳回理由（会写入审计）</label>
            <textarea
              value={rejectReason}
              onChange={(e) => setRejectReason(e.target.value)}
              rows={2}
              placeholder="例如：计算成本超出本轮预算，需先缩小检索范围"
              className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-sm focus:border-red-400 focus:outline-none"
            />
            <button
              type="button"
              disabled={busy !== null || rejectReason.trim().length === 0}
              onClick={() => submit('reject', { reason: rejectReason.trim() })}
              className="w-full rounded-md bg-red-600 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
            >
              确认驳回并终止
            </button>
          </div>
        )}

        {showEdit && (
          <div className="rounded-lg border border-slate-300 bg-white p-3 space-y-2">
            <label className="text-xs font-medium text-slate-600">
              参数补丁（JSON Merge Patch）
            </label>
            <textarea
              value={patchText}
              onChange={(e) => setPatchText(e.target.value)}
              rows={4}
              spellCheck={false}
              placeholder={'{\n  "brief.length": 6000\n}'}
              className="w-full rounded-md border border-slate-300 px-2 py-1.5 font-mono text-xs focus:border-slate-500 focus:outline-none"
            />
            <p className="text-[11px] text-slate-500">{PATCH_ALLOWED_HINT}</p>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => setShowEdit(false)}
                className="flex-1 rounded-md bg-slate-100 py-2 text-sm text-slate-700 hover:bg-slate-200"
              >
                取消
              </button>
              <button
                type="button"
                disabled={busy !== null}
                onClick={handleEdit}
                className="flex-1 rounded-md bg-emerald-600 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
              >
                {busy === 'edit' ? '提交中…' : '应用并放行'}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function Field({
  label,
  children,
  mono,
  tone,
}: {
  label: string;
  children: React.ReactNode;
  mono?: boolean;
  tone?: 'blue';
}) {
  const toneCls =
    tone === 'blue'
      ? 'bg-blue-50 border-blue-200 text-blue-900'
      : 'bg-white border-slate-200 text-slate-800';
  return (
    <div>
      <div className="text-[11px] uppercase tracking-wider text-slate-500 mb-1">{label}</div>
      <div className={`rounded-md border px-2.5 py-1.5 text-sm ${toneCls} ${mono ? 'font-mono' : ''}`}>
        {children}
      </div>
    </div>
  );
}
