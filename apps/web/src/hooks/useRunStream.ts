import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api/client';

export interface RunEvent {
  event_id: number;
  run_id: string;
  ts: string;
  node: string;
  type: string;
  payload: any;
  trace_id?: string;
}

export interface HitlItem {
  request_id: string;
  reason: string;
  hypothesis: string;
  step: string;
  execution: string;
  estimated_cost: number;
  stage?: string;
  decided?: 'approve' | 'reject' | 'edit';
}

export type StreamStatus = 'idle' | 'backfilling' | 'live' | 'reconnecting' | 'closed';

const MAX_EVENTS = 2000;

/**
 * 一条 run 的实时视图：历史回放 → 长连 SSE → 断线按 last_event_id 续推。
 * 用 fetch + ReadableStream 而非 EventSource：① 可带 Authorization 头；
 * ② 后端用命名事件（event: xxx），EventSource 的 onmessage 收不到。
 */
export function useRunStream(runId: string | null) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [status, setStatus] = useState<StreamStatus>('idle');
  const [error, setError] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<any>(null);

  const lastIdRef = useRef(0);
  const seenRef = useRef<Set<number>>(new Set());
  const abortRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);

  const reset = useCallback(() => {
    lastIdRef.current = 0;
    seenRef.current = new Set();
    setEvents([]);
    setSnapshot(null);
    setError(null);
    setStatus('idle');
  }, []);

  const appendEvent = useCallback((evt: RunEvent) => {
    if (typeof evt.event_id !== 'number') return;
    if (seenRef.current.has(evt.event_id)) return;
    seenRef.current.add(evt.event_id);
    if (evt.event_id > lastIdRef.current) lastIdRef.current = evt.event_id;
    setEvents((prev) => {
      const next = [...prev, evt];
      return next.length > MAX_EVENTS ? next.slice(next.length - MAX_EVENTS) : next;
    });
  }, []);

  // ---------------- 状态轮询 ----------------
  useEffect(() => {
    if (!runId) return;
    let cancelled = false;
    let timer: number | undefined;

    const poll = async () => {
      try {
        const snap = await api.getState(runId);
        if (!cancelled) setSnapshot(snap);
      } catch {
        /* 轮询失败不打断主流 */
      }
      if (!cancelled) timer = window.setTimeout(poll, 2500);
    };
    poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [runId]);

  // ---------------- 历史 + 实时流 ----------------
  useEffect(() => {
    if (!runId) {
      reset();
      return;
    }
    reset();
    const gen = ++generationRef.current;
    const ac = new AbortController();
    abortRef.current = ac;

    const alive = () => gen === generationRef.current && !ac.signal.aborted;

    const backfill = async () => {
      setStatus('backfilling');
      let after = 0;
      while (alive()) {
        const h = await api.history(runId, after, 500);
        const items: RunEvent[] = (h.items ?? []) as RunEvent[];
        if (!alive()) return;
        items.forEach(appendEvent);
        if (items.length === 0) break;
        after = items[items.length - 1].event_id;
        if (!h.truncated) break;
      }
    };

    const parseFrame = (raw: string) => {
      let eventType = 'message';
      const dataLines: string[] = [];
      for (const line of raw.split('\n')) {
        if (!line || line.startsWith(':')) continue;
        const colon = line.indexOf(':');
        const field = colon === -1 ? line : line.slice(0, colon);
        const value = colon === -1 ? '' : line.slice(colon + 1).replace(/^ /, '');
        if (field === 'event') eventType = value;
        else if (field === 'data') dataLines.push(value);
        else if (field === 'id') {
          const n = Number(value);
          if (Number.isFinite(n) && n > lastIdRef.current) lastIdRef.current = n;
        }
      }
      if (dataLines.length === 0) return;
      try {
        const parsed = JSON.parse(dataLines.join('\n'));
        const evt: RunEvent = {
          event_id: Number(parsed.event_id ?? lastIdRef.current),
          run_id: String(parsed.run_id ?? runId),
          ts: String(parsed.ts ?? new Date().toISOString()),
          node: String(parsed.node ?? ''),
          type: String(parsed.type ?? eventType),
          payload: parsed.payload ?? {},
          trace_id: parsed.trace_id,
        };
        appendEvent(evt);
      } catch {
        /* 非 JSON 帧忽略 */
      }
    };

    const openStream = async () => {
      setStatus((s) => (s === 'live' ? 'reconnecting' : 'backfilling'));
      const url =
        `${api.baseUrl}/v1/runs/${encodeURIComponent(runId)}/events` +
        `?last_event_id=${lastIdRef.current}`;
      const session = api.session();
      const res = await fetch(url, {
        headers: session ? { Authorization: `Bearer ${session.token}`, Accept: 'text/event-stream' } : {},
        signal: ac.signal,
      });
      if (res.status === 410) {
        // 断点超出保留窗口：用历史重建水位
        await backfill();
        return;
      }
      if (res.status === 401) {
        // 令牌被服务端作废（换密钥/过期）：换新的再重连，否则会一直 401 到放弃
        await api.refreshSession();
        throw new Error('登录凭证已刷新，正在重建事件流');
      }
      if (!res.ok || !res.body) {
        throw new Error(`事件流建立失败（HTTP ${res.status}）`);
      }
      setStatus('live');
      setError(null);

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      while (alive()) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        let idx = buf.indexOf('\n\n');
        while (idx !== -1) {
          parseFrame(buf.slice(0, idx));
          buf = buf.slice(idx + 2);
          idx = buf.indexOf('\n\n');
        }
      }
    };

    (async () => {
      try {
        await backfill();
        if (!alive()) return;
        for (let attempt = 0; attempt < 60 && alive(); attempt += 1) {
          try {
            await openStream();
          } catch (e: any) {
            if (!alive() || e?.name === 'AbortError') return;
            setError(e?.message ?? '事件流中断');
            setStatus('reconnecting');
          }
          if (!alive()) return;
          await new Promise((r) => setTimeout(r, 1500));
        }
        if (alive()) setStatus('closed');
      } catch (e: any) {
        if (!alive()) return;
        setError(e?.message ?? '加载事件失败');
        setStatus('closed');
      }
    })();

    return () => {
      ac.abort();
      abortRef.current?.abort();
    };
  }, [runId, appendEvent, reset]);

  // ---------------- HITL 派生 ----------------
  const decidedIds = new Set<string>();
  const pending: HitlItem[] = [];
  const seenPending = new Set<string>();

  for (const e of events) {
    if (e.type !== 'hitl.request') continue;
    const p = e.payload || {};
    if (p.status === 'decided' && p.request_id) decidedIds.add(String(p.request_id));
  }
  for (const e of events) {
    if (e.type !== 'hitl.request') continue;
    const p = e.payload || {};
    if (p.status === 'decided' || !p.request_id) continue;
    const id = String(p.request_id);
    if (decidedIds.has(id) || seenPending.has(id)) continue;
    seenPending.add(id);
    pending.push({
      request_id: id,
      reason: String(p.reason ?? '需要人工确认后继续'),
      hypothesis: String(p.hypothesis ?? '（未提供假设）'),
      step: String(p.step ?? ''),
      execution:
        typeof p.execution === 'string' ? p.execution : JSON.stringify(p.execution ?? {}, null, 2),
      estimated_cost: Number(p.estimated_cost ?? p.cost ?? 0),
      stage: p.stage,
    });
  }

  const decidedMap = new Map<
    string,
    { request_id: string; decision: string; reason: string; ts: string }
  >();
  for (const e of events) {
    if (e.type !== 'hitl.request' || e.payload?.status !== 'decided') continue;
    const id = String(e.payload?.request_id ?? '');
    if (!id) continue;
    decidedMap.set(id, {
      request_id: id,
      decision: String(e.payload?.decision ?? ''),
      reason: String(e.payload?.reason ?? ''),
      ts: e.ts,
    });
  }
  const decidedList = [...decidedMap.values()];

  const approve = useCallback(
    async (
      requestId: string,
      decision: 'approve' | 'reject' | 'edit',
      extra: { reason?: string; patch?: Record<string, any> } = {}
    ) => {
      if (!runId) return false;
      try {
        await api.approve(runId, {
          decision,
          request_id: requestId,
          reason: extra.reason ?? '',
          patch: extra.patch,
        });
        return true;
      } catch (e: any) {
        setError(e?.message ?? '裁决失败');
        return false;
      }
    },
    [runId]
  );

  const lastEvent = events.length > 0 ? events[events.length - 1] : null;
  const finished = events.some(
    (e) => e.type === 'run.finished' || e.type === 'run.error'
  );

  return {
    events,
    status,
    error,
    snapshot,
    pending,
    decided: decidedList,
    approve,
    lastEvent,
    finished,
    clearError: () => setError(null),
  };
}
