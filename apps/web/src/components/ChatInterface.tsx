import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { MessageBubble } from './MessageBubble';
import { FileUploadWidget } from './FileUploadWidget';
import { HitlCard } from './HitlCard';
import { SkillPanel } from './SkillPanel';
import { FanoutPanel } from './FanoutPanel';
import { api, Session } from '../api/client';

type TaskCategory = 'auto' | 'literature' | 'office' | 'code';

/** 分类不是装饰：它决定后端走哪条执行链路，并决定输入框提示与示例。 */
const CATEGORY_META: Record<TaskCategory, {
  label: string;
  hint: string;
  placeholder: string;
  examples: string[];
}> = {
  auto: {
    label: '自动判断',
    hint: '按输入内容自动选择执行链路',
    placeholder: '输入研究问题或描述你要做的事...',
    examples: [
      '评估机器学习在药物发现中的证据强度',
      '在桌面新建一个 Word 空文档',
      '写一个快速排序的 Python 程序',
    ],
  },
  literature: {
    label: '文献分析',
    hint: '检索文献 → 抽取论断 → 交叉验证 → 写综述',
    placeholder: '描述研究主题，例如：阿尔茨海默病早期标志物的研究进展',
    examples: [
      '梳理 CRISPR 脱靶检测方法的证据等级与争议点',
      '比较多模态大模型在材料表征中的可靠性',
    ],
  },
  office: {
    label: '通用办公',
    hint: '直接生成 Word / Excel / Markdown 等文件并落盘',
    placeholder: '描述要生成的文件，例如：在桌面新建一份本周项目进展周报',
    examples: [
      '在桌面新建一个 Word 空文档',
      '生成一份实验数据分析报告',
      '新建一个 Excel 表格记录实验分组',
    ],
  },
  code: {
    label: '代码开发',
    hint: '生成可运行的代码文件（默认 Python）',
    placeholder: '描述要写的程序，例如：写一个批量重命名文件的 Python 脚本',
    examples: [
      '写一个快速排序的 Python 程序',
      '写一个读取 CSV 并绘图的分析脚本',
      '生成一个 Flask 健康检查接口',
    ],
  },
};

interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
  runId?: string;
  isLoading?: boolean;
}

/** 已选附件：对齐后端 POST /v1/files/upload 的返回结构。 */
interface AttachedFile {
  file_id: string;
  filename: string;
  size: number;
  mime_type?: string;
  created_at?: string;
}

/**
 * 从 llm.delta 的 payload 中取正文，兼容历史回放 / SSE / 聚合帧的多种形态。
 */
function extractDeltaText(payload: any): string {
  if (!payload) return '';
  if (typeof payload === 'string') return payload;
  if (Array.isArray(payload.deltas)) {
    return payload.deltas.map((d: any) => extractDeltaText(d)).join('');
  }
  if (typeof payload.text === 'string') return payload.text;
  if (typeof payload.delta === 'string') return payload.delta;
  if (typeof payload.delta?.text === 'string') return payload.delta.text;
  return '';
}

/** 阶段/节点中文名，用于把结构化事件翻译成人话。 */
const NODE_LABELS: Record<string, string> = {
  intake: '任务接收',
  audit: '审计',
  'a9.supervisor': '总控调度',
  'a9.plan': '任务规划',
  'a9.search': '文献检索',
  'a9.read': '文献阅读',
  'a9.verify': '证据验证',
  'a9.compute': '数据分析',
  'a9.write': '报告撰写',
  'a9.review': '论文自纠',
  'a9.cite': '引用整理',
  'a9.memory': '记忆归集',
  'a9.extend': '补充检索',
};

function nodeLabel(node: string): string {
  if (!node) return '系统';
  return NODE_LABELS[node] || node.replace(/^a9\./, '');
}

/**
 * 把一条结构化事件翻译成可见的助手文本。
 * A9 编排引擎主要发 stage.changed / task.state / node.* / tool.* /
 * citation.resolved / hitl.request / run.finished 等，而不是 llm.delta，
 * 所以对话视图必须消费这些事件，否则用户点发送后看不到任何反馈。
 */
function describeEvent(ev: any): string | null {
  const p = ev?.payload ?? {};
  switch (ev.type) {
    case 'run.started': {
      const goal = String(p.goal ?? '').trim();
      return goal ? `收到任务：${goal}` : null;
    }
    case 'format.issue':
      return `⚠ ${String(p.message ?? '输出格式有问题，已降级处理')}`;
    case 'stage.changed': {
      const desc = String(p.description ?? '').trim() || String(p.stage ?? '').trim();
      const step = typeof p.index === 'number' && p.total
        ? `（${p.index}/${p.total}）` : '';
      return desc ? `▸ ${desc}${step}` : null;
    }
    case 'task.state': {
      if (p.state === 'dispatched' || p.state === 'assigned') {
        const who = p.assignee ? ` → ${p.assignee}` : '';
        const what = p.kind ? String(p.kind) : '任务';
        return `· 派发 ${what}${who}`;
      }
      if (p.state === 'blocked') return `· 任务受阻：${String(p.reason ?? p.state)}`;
      return null;
    }
    case 'node.started':
      return `· 开始「${String(p.title ?? nodeLabel(ev.node))}」`;
    case 'node.finished': {
      const summary = String(p.summary ?? '').trim();
      const dur = typeof p.duration_ms === 'number' ? ` · ${(p.duration_ms / 1000).toFixed(1)}s` : '';
      return summary
        ? `· 完成「${nodeLabel(ev.node)}」：${summary}${dur}`
        : `· 完成「${nodeLabel(ev.node)}」${dur}`;
    }
    case 'tool.call':
      return `· 调用工具 ${String(p.tool ?? '')}`;
    case 'tool.result': {
      if (p.tool === 'academic_search') {
        const per = p.per_source ?? {};
        const parts = Object.keys(per).map((k) => `${k}:${per[k]}`);
        return `· 检索完成，命中 ${String(p.count ?? 0)} 条${parts.length ? `（${parts.join(', ')}）` : ''}`;
      }
      return `· 工具 ${String(p.tool ?? '')} 返回结果`;
    }
    case 'citation.resolved': {
      const note = String(p.note ?? '').trim();
      const src = String(p.source ?? '').trim();
      return `· 引用核查 ${src}：${String(p.hits ?? 0)} 条${note ? `，${note}` : ''}`;
    }
    case 'hitl.request':
      return `⏸ 需要人工裁决：${String(p.reason ?? '高成本操作需确认')}`;
    case 'run.finished':
      return `✅ 任务完成${p.status ? `（${String(p.status)}）` : ''}`;
    case 'run.error':
      return `❌ 任务失败：${String(p.message ?? p.error ?? '未知错误')}`;
    default:
      return null;
  }
}

/** 事件类型是否要在对话区显示（过滤审计等噪音）。 */
const VISIBLE_TYPES = new Set([
  'run.started', 'format.issue', 'stage.changed', 'task.state',
  'node.started', 'node.finished', 'tool.call', 'tool.result',
  'citation.resolved', 'hitl.request', 'run.finished', 'run.error',
]);

interface ChatInterfaceProps {
  session: Session | null;
  onRunSelected: (runId: string) => void;
  runs: Array<{ id: string; goal: string; created_at: string; status: string }>;
  activeRunId: string | null;
  stream: any;
  onStartRun: (run: any) => void;
  /** 当前工作空间；不传 = 由后端落到默认空间 */
  workspaceId?: string;
  /** 追问产出了文件（导出/修订）时通知外层刷新右侧产物列表 */
  onArtifactsChanged?: () => void;
}

export function ChatInterface({
  session,
  activeRunId,
  stream,
  onStartRun,
  workspaceId,
  onArtifactsChanged,
}: ChatInterfaceProps) {
  const [inputValue, setInputValue] = useState('');
  const [category, setCategory] = useState<TaskCategory>('auto');
  const [skillOpen, setSkillOpen] = useState(false);
  const [fanoutOpen, setFanoutOpen] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<AttachedFile[]>([]);
  const [fileList, setFileList] = useState<AttachedFile[]>([]);
  const [submitError, setSubmitError] = useState<string | null>(null);
  /** 仅保存「本轮本地刚提交、后端事件还没回来」的用户消息，避免竞态被覆盖。 */
  const [pendingUser, setPendingUser] = useState<ChatMessage | null>(null);
  /** 追问记录：run 完成后可以在这个 run 的证据池上继续问（多轮） */
  const [followups, setFollowups] = useState<any[]>([]);
  const [asking, setAsking] = useState(false);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);

  // ---------------- 输入框聚焦（新建任务） ----------------
  useEffect(() => {
    const focusComposer = () => composerRef.current?.focus();
    window.addEventListener('sciagent:focus-composer', focusComposer);
    return () => window.removeEventListener('sciagent:focus-composer', focusComposer);
  }, []);

  useEffect(() => {
    if (session) loadFileList();
  }, [session]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [stream.events?.length, pendingUser]);

  const loadFileList = async () => {
    try {
      const data = await api.listFiles(1, 50, workspaceId);
      setFileList(data.files || []);
    } catch (e) {
      console.error('加载文件列表失败:', e);
    }
  };

  // ---------------- 追问（多轮）：只在 run 结束后开放 ----------------
  const events: any[] = Array.isArray(stream.events) ? stream.events : [];
  const runDone = useMemo(() => events.some((e) => e.type === 'run.finished'), [events]);
  // 被拒绝（问题不合适 / 拆解失败）：没有证据池可追问，应该按建议改写后重新提问
  const runRefused = useMemo(
    () => events.some((e) => e.type === 'run.error')
      && String(events.find((e) => e.type === 'run.error')?.payload?.stage ?? '') === 'refused',
    [events]
  );
  const canFollowup = runDone && !runRefused;

  const loadFollowups = useCallback(async (rid: string) => {
    try {
      const res = await api.listFollowups(rid);
      setFollowups(Array.isArray(res?.followups) ? res.followups : []);
    } catch {
      setFollowups([]);          // 读不到就当没有，不阻塞主界面
    }
  }, []);

  useEffect(() => {
    if (!activeRunId) {
      setFollowups([]);
      return;
    }
    void loadFollowups(activeRunId);
  }, [activeRunId, loadFollowups]);

  // ---------------- 消息派生：以 stream.events 为唯一数据源 ----------------
  // stream.events 由 useRunStream 统一负责「历史回放 + SSE 实时 + 断线续推」，
  // 所以这里不再自己发 history 请求、也不用 setMessages 覆盖，彻底消除竞态。
  const messages = useMemo<ChatMessage[]>(() => {
    const out: ChatMessage[] = [];

    // 1) 用户消息：优先用本地刚提交的，否则从 run.started 事件还原
    const started = events.find((e) => e.type === 'run.started');
    const startedGoal = started ? String(started.payload?.goal ?? '').trim() : '';
    const userText = pendingUser?.content ?? startedGoal;
    if (userText) {
      out.push({
        id: pendingUser?.id ?? `user-${started?.event_id ?? 0}`,
        role: 'user',
        content: userText,
        timestamp: pendingUser?.timestamp ?? String(started?.ts ?? new Date().toISOString()),
        runId: activeRunId ?? undefined,
      });
    }

    // 2) llm.delta 按 node 聚合成正文（若模型走了流式输出）
    const deltas = events.filter((e) => e.type === 'llm.delta');
    const parts: string[] = [];
    let currentNode = '';
    let buffer = '';
    for (const e of deltas) {
      const text = extractDeltaText(e.payload);
      if (!text) continue;
      const node = e.node || '';
      if (node !== currentNode) {
        if (buffer) parts.push(buffer);
        currentNode = node;
        buffer = '';
      }
      buffer += text;
    }
    if (buffer) parts.push(buffer);
    const llmText = parts.join('\n\n');

    // 3) 结构化事件 → 可见进度
    const lines: string[] = [];
    for (const e of events) {
      if (!VISIBLE_TYPES.has(e.type)) continue;
      if (e.type === 'run.started') continue; // 已作为用户消息
      const desc = describeEvent(e);
      if (desc) lines.push(desc);
    }

    // 4) 组装助手消息
    const body = [llmText, lines.join('\n')].filter(Boolean).join('\n\n');
    const finished = events.some((e) => e.type === 'run.finished' || e.type === 'run.error');
    if (body) {
      out.push({
        id: `assistant-${activeRunId ?? 'none'}`,
        role: 'assistant',
        content: body,
        timestamp: String(events[events.length - 1]?.ts ?? new Date().toISOString()),
        runId: activeRunId ?? undefined,
        isLoading: !!activeRunId && !finished && events.length > 0,
      });
    } else if (activeRunId && events.length > 0 && !finished) {
      out.push({
        id: `assistant-pending-${activeRunId}`,
        role: 'assistant',
        content: '正在启动多智能体流程…',
        timestamp: new Date().toISOString(),
        runId: activeRunId,
        isLoading: true,
      });
    }

    // 5) 追问（多轮）：问答都来自后端 run_followups，不在这里凭空生成
    for (const f of followups) {
      if (!f || typeof f.question !== 'string') continue;
      out.push({
        id: `fu-q-${f.turn}`,
        role: 'user',
        content: f.question,
        timestamp: String(f.created_at ?? new Date().toISOString()),
        runId: activeRunId ?? undefined,
      });
      const cites = Array.isArray(f.citations) && f.citations.length
        ? `\n\n引用：${f.citations.map((c: any) => `[${c.index}] ${c.title ?? ''}`).join('、')}`
        : '';
      const basis = f.context_basis && typeof f.context_basis.fulltext === 'number'
        ? `\n\n依据：正文 ${f.context_basis.fulltext} 条 / 摘要 ${f.context_basis.abstract} 条`
        : '';
      out.push({
        id: `fu-a-${f.turn}`,
        role: 'assistant',
        content: `${f.answer ?? ''}${cites}${basis}`,
        timestamp: String(f.created_at ?? new Date().toISOString()),
        runId: activeRunId ?? undefined,
      });
    }

    if (submitError) {
      out.push({
        id: 'submit-error',
        role: 'assistant',
        content: `⚠ ${submitError}`,
        timestamp: new Date().toISOString(),
      });
    }
    return out;
  }, [events, activeRunId, pendingUser, submitError, followups]);

  // 切到别的 run 时清掉上一条本地乐观消息
  useEffect(() => {
    setPendingUser(null);
    setSubmitError(null);
  }, [activeRunId]);

  // ---------------- 提交 ----------------
  //: 追问：复用本轮证据池，不新建 run（导出 Word / 修订正文也在后端就地执行）
  const runFollowup = async (text: string) => {
    if (!activeRunId) return;
    setAsking(true);
    try {
      const res = await api.askFollowup(activeRunId, text);
      // 追问可能产出了文件（导出 Word / 修订版正文）→ 让右侧栏刷新
      if (Array.isArray((res as any)?.artifacts) && (res as any).artifacts.length) {
        onArtifactsChanged?.();
      }
      if (!res?.answered) {
        // 后端没生成答案（多为未配模型）：如实提示，不伪造回复
        setSubmitError('这条追问没有被回答，原因见下方回复。');
      }
      await loadFollowups(activeRunId);
    } catch (err: any) {
      setSubmitError(`追问失败：${err?.message ?? err}`);
    } finally {
      setAsking(false);
    }
  };

  //: 新建一轮研究（真正的 DAG 执行）
  const startNewRun = async (text: string, files: AttachedFile[]) => {
    // 先本地乐观显示用户消息；后端事件到达后由 run.started 接管，不会闪回欢迎页
    setPendingUser({
      id: `user-${Date.now()}`,
      role: 'user',
      content: text + (files.length ? `\n上传了 ${files.map((f) => f.filename).join(', ')}` : ''),
      timestamp: new Date().toISOString(),
    });
    try {
      if (!session) throw new Error('登录状态已失效');
      const res = await api.createRun(text, {
        kb_ids: [],
        file_ids: files.map((f) => f.file_id),
        ...(category === 'auto' ? {} : { category }),
        // 归属当前工作空间：空串 = 默认空间（后端按空串归一，不会报错）
        ...(workspaceId === undefined ? {} : { workspace_id: workspaceId }),
      });
      onStartRun({
        id: res.run_id,
        goal: text,
        created_at: res.created_at,
        status: res.status || 'queued',
      });
    } catch (err: any) {
      setSubmitError(`创建运行失败：${err?.message ?? err}`);
    }
  };

  const handleSubmit = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    const text = inputValue.trim();
    // isLoading / asking 任一为真都算「正在处理」，不重复提交
    if (!text || isLoading || asking) return;

    // 附件要先取出来：下面马上会 setAttachedFiles([])，闭包里读到的才是本次选的
    const files = attachedFiles;
    setIsLoading(true);
    setInputValue('');
    setAttachedFiles([]);
    setSubmitError(null);

    try {
      // 本轮已完成 → 追问；否则新建一轮。
      // 两条路都收在**同一个** try/finally 里：只要进了这个函数，
      // 无论走哪条分支、是否提前 return，isLoading 一定会复位。
      // 之前追问分支自己 return 却漏了 setIsLoading(false)，结果按钮永远
      // 停在「处理中...」，而且提交守卫 `if (!text || isLoading)` 会让输入
      // 彻底失效——只能刷新页面。
      if (activeRunId && canFollowup) {
        await runFollowup(text);
      } else {
        await startNewRun(text, files);
      }
    } finally {
      setIsLoading(false);
    }
  };

  const handleFileSelect = async (file: File) => {
    try {
      const uploadRes = await api.uploadFile(file, workspaceId);
      loadFileList();
      setAttachedFiles((prev) => [...prev, uploadRes]);
    } catch (e: any) {
      console.error('文件上传失败:', e);
      setSubmitError(`上传文件失败：${e?.message ?? e}`);
    }
  };

  const removeFile = (index: number) => {
    setAttachedFiles((prev) => prev.filter((_, i) => i !== index));
  };

  const pendingHitl: any[] = Array.isArray(stream.pending) ? stream.pending : [];

  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-y-auto p-4 space-y-6">
        {messages.length === 0 && (
          <div className="flex h-full flex-col items-center justify-center text-center">
            <svg className="mb-4 h-14 w-14 text-slate-300" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M8 10h.01M12 10h.01M16 10h.01M9 16H5a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v8a2 2 0 01-2 2h-5l-5 5v-5z" />
            </svg>
            <p className="mb-1 text-lg font-medium text-slate-600">你好，我是 SciAgent 助手</p>
            <p className="mb-5 text-sm text-slate-400">先选一个任务分类，点下面的例子即可开始</p>
            <div className="grid w-full max-w-2xl gap-3 sm:grid-cols-3">
              {(['literature', 'office', 'code'] as TaskCategory[]).map((key) => {
                const meta = CATEGORY_META[key];
                // 静态类名，避免 Tailwind JIT 扫不到动态拼接的类
                const accent = key === 'literature'
                  ? { border: 'hover:border-blue-300', text: 'text-blue-700' }
                  : key === 'office'
                    ? { border: 'hover:border-emerald-300', text: 'text-emerald-700' }
                    : { border: 'hover:border-violet-300', text: 'text-violet-700' };
                return (
                  <button
                    key={key}
                    onClick={() => {
                      setCategory(key);
                      setInputValue(meta.examples[0]);
                    }}
                    className={`rounded-xl border border-slate-200 bg-white p-3 text-left transition hover:shadow-sm ${accent.border}`}
                  >
                    <div className={`mb-1 text-sm font-semibold ${accent.text}`}>{meta.label}</div>
                    <div className="text-[11px] leading-relaxed text-slate-500">{meta.hint}</div>
                    <div className="mt-2 truncate text-[11px] text-slate-400">例：{meta.examples[0]}</div>
                  </button>
                );
              })}
            </div>
          </div>
        )}
        {messages.map((msg) => (
          <MessageBubble key={msg.id} role={msg.role} content={msg.content} timestamp={msg.timestamp} isTyping={msg.isLoading} />
        ))}

        {/* HITL 裁决卡片：run 卡在 waiting_hitl 时必须让用户能批准，否则流程永远停住 */}
        {pendingHitl.length > 0 && (
          <div className="space-y-3">
            {pendingHitl.map((item: any) => (
              <HitlCard key={item.request_id} item={item} onDecide={stream.approve} />
            ))}
          </div>
        )}
        <div ref={messagesEndRef} />
      </div>

      {/* 底部输入区无条件渲染：首次进入即可输入、可发送、可上传 */}
      <div className="border-t border-slate-200 bg-slate-50 p-3">
        {attachedFiles.length > 0 && (
          <div className="mb-2 flex items-center gap-2 overflow-x-auto">
            {attachedFiles.map((file, idx) => (
              <div key={file.file_id || idx} className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-2 py-1 text-sm shadow-sm">
                <span className="max-w-[80px] truncate">{file.filename}</span>
                <span className="text-xs text-slate-400">({((file.size || 0) / 1024).toFixed(1)} KB)</span>
                <button onClick={() => removeFile(idx)} className="rounded-full p-1 text-slate-400 hover:bg-slate-200 hover:text-slate-600" aria-label="移除附件">✕</button>
              </div>
            ))}
          </div>
        )}
        {fileList.length > 0 && (
          <div className="mb-2 rounded-lg border border-slate-200 bg-white p-2">
            <div className="mb-2 text-xs font-medium text-slate-500">已上传的文件:</div>
            <div className="flex flex-wrap gap-1">
              {fileList.map((file) => (
                <button key={file.file_id} onClick={() => setAttachedFiles((prev) => [...prev, file])} className="rounded-full border border-slate-200 bg-slate-50 px-2 py-1 text-xs text-slate-600 hover:border-blue-300 hover:text-blue-700">
                  {file.filename}
                </button>
              ))}
            </div>
          </div>
        )}
        <FileUploadWidget onFileSelect={handleFileSelect} />

        {/* 任务分类：决定后端走文献 DAG 还是直接建文件/写代码 */}
        <div className="mt-2 flex flex-wrap items-center gap-1">
          <button
            type="button"
            data-testid="open-skills"
            onClick={() => setSkillOpen(true)}
            className="mr-1 flex items-center gap-1 rounded-full border border-indigo-200 bg-indigo-50 px-2.5 py-1 text-[11px] font-medium text-indigo-700 hover:bg-indigo-100"
          >
            <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 10V3L4 14h7v7l9-11h-7z" />
            </svg>
            技能
          </button>
          <button
            type="button"
            data-testid="open-fanout"
            onClick={() => setFanoutOpen(true)}
            title="同一个目标同时问多个 Agent，全部结束后汇总"
            className="mr-1 flex items-center gap-1 rounded-full border border-cyan-200 bg-cyan-50 px-2.5 py-1 text-[11px] font-medium text-cyan-700 hover:bg-cyan-100"
          >
            <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                d="M4 6h6m0 0a2 2 0 100-4 2 2 0 000 4zm10 8h6m0 0a2 2 0 100-4 2 2 0 000 4zM10 6v4a4 4 0 004 4h0" />
            </svg>
            并行
          </button>
          <span className="mr-1 text-[11px] text-slate-400">任务分类</span>
          {(['auto', 'literature', 'office', 'code'] as TaskCategory[]).map((key) => {
            const meta = CATEGORY_META[key];
            const active = category === key;
            return (
              <button
                key={key}
                type="button"
                title={meta.hint}
                data-testid={`category-${key}`}
                onClick={() => setCategory(key)}
                className={`rounded-full border px-2.5 py-1 text-[11px] transition ${
                  active
                    ? 'border-blue-500 bg-blue-600 text-white'
                    : 'border-slate-200 bg-white text-slate-600 hover:border-blue-300 hover:text-blue-700'
                }`}
              >
                {meta.label}
              </button>
            );
          })}
          <span className="ml-auto hidden truncate text-[10px] text-slate-400 sm:block">
            {CATEGORY_META[category].hint}
          </span>
        </div>

        <form onSubmit={handleSubmit} className="mt-2 flex gap-2">
          <textarea
            id="sciagent-chat-input"
            ref={composerRef}
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void handleSubmit();
              }
            }}
            placeholder={
              activeRunId
                ? runRefused
                  ? '本轮被拒绝执行（原因见上方）；按建议改写问题后在这里重新提问…'
                  : canFollowup
                    ? '继续追问这份结果（只基于本轮证据池，材料不足会直说未涉及）…'
                    : '本轮还在运行，结束后可以继续追问…'
                : CATEGORY_META[category].placeholder
            }
            disabled={isLoading || asking || (!!activeRunId && !runDone && !runRefused)}
            className="flex-1 resize-none rounded-xl border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:cursor-not-allowed disabled:opacity-50"
            rows={1}
          />
          <button type="button" onClick={() => setInputValue('')} disabled={isLoading || asking} className="rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 hover:bg-slate-50 disabled:opacity-50" aria-label="清空输入">✕</button>
          <button
            type="submit"
            disabled={isLoading || asking || !inputValue.trim() || (!!activeRunId && !runDone && !runRefused)}
            data-testid="chat-submit"
            className="rounded-xl bg-gradient-to-r from-blue-600 to-cyan-500 px-4 py-2 text-sm font-semibold text-white transition hover:from-blue-700 hover:to-cyan-600 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {asking ? '追问中…' : isLoading ? '处理中...' : canFollowup ? '追问' : '发送'}
          </button>
        </form>
      </div>

      <FanoutPanel open={fanoutOpen} onClose={() => setFanoutOpen(false)} />

      <SkillPanel
        open={skillOpen}
        onClose={() => setSkillOpen(false)}
        onStarted={(run) => {
          setPendingUser({
            id: `user-${Date.now()}`,
            role: 'user',
            content: run.goal,
            timestamp: new Date().toISOString(),
          });
          onStartRun(run);
        }}
      />
    </div>
  );
}
