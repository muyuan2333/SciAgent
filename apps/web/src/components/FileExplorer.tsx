import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api/client';

/** 对齐后端 GET /v1/files 的文件记录（FileInfo.to_dict() + kind）。 */
interface FileItem {
  file_id: string;
  filename: string;
  size: number;
  mime_type?: string;
  hash_sha256?: string;
  created_at?: string;
  updated_at?: string;
  is_deleted?: boolean | number;
  kind?: FileKind;
}

type FileKind = 'doc' | 'sheet' | 'code' | 'image' | 'data' | 'other';
type SortKey = 'name' | 'time';

const KIND_LABEL: Record<FileKind, string> = {
  doc: '文档',
  sheet: '表格',
  code: '代码',
  image: '图片',
  data: '数据',
  other: '其他',
};

const KIND_FILTERS: Array<{ key: FileKind | 'all'; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'doc', label: '文档' },
  { key: 'sheet', label: '表格' },
  { key: 'code', label: '代码' },
  { key: 'image', label: '图片' },
  { key: 'data', label: '数据' },
];

/** 前端兜底判类：后端老版本没返回 kind 时也能分组。 */
function kindOf(name: string): FileKind {
  const ext = (name.split('.').pop() || '').toLowerCase();
  if (['doc', 'docx', 'md', 'markdown', 'txt', 'pdf', 'rtf', 'tex'].includes(ext)) return 'doc';
  if (['xls', 'xlsx', 'csv', 'tsv'].includes(ext)) return 'sheet';
  if (['py', 'js', 'ts', 'jsx', 'tsx', 'java', 'go', 'rs', 'c', 'cpp', 'h', 'sql',
       'html', 'css', 'sh'].includes(ext)) return 'code';
  if (['png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp', 'svg'].includes(ext)) return 'image';
  if (['json', 'yaml', 'yml', 'xml', 'toml'].includes(ext)) return 'data';
  return 'other';
}

function formatSize(bytes?: number): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes)) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatTime(value?: string): string {
  if (!value) return '—';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString('zh-CN', { hour12: false });
}

function isTextPreviewable(file: FileItem): boolean {
  const kind = file.kind || kindOf(file.filename);
  if (kind === 'image') return false;
  if (kind === 'sheet') return false;
  const ext = (file.filename.split('.').pop() || '').toLowerCase();
  return !['pdf', 'docx', 'doc', 'xlsx', 'xls'].includes(ext);
}

export function FileExplorer({
  workspaceId,
  activeRunId,
  runFinished,
  refreshToken,
}: {
  workspaceId?: string;
  activeRunId?: string | null;
  runFinished?: boolean;
  refreshToken?: number;
} = {}) {
  const [files, setFiles] = useState<FileItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedFile, setSelectedFile] = useState<FileItem | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>('time');
  const [kindFilter, setKindFilter] = useState<FileKind | 'all'>('all');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ text?: string; url?: string; error?: string } | null>(null);

  // ---- 本轮产物：agent 跑完生成的文件（review.md / references.bib / 文档等）----
  const [artifacts, setArtifacts] = useState<Array<{
    name: string; size_bytes: number; created_at: string; kind: string;
  }>>([]);
  const [artLoading, setArtLoading] = useState(false);
  const [artError, setArtError] = useState<string | null>(null);

  const loadArtifacts = useCallback(async (rid: string) => {
    setArtLoading(true);
    setArtError(null);
    try {
      const res = await api.listRunArtifacts(rid);
      setArtifacts(Array.isArray(res?.items) ? res.items : []);
    } catch (e: any) {
      setArtError(e?.message ?? '读取产物失败');
      setArtifacts([]);
    } finally {
      setArtLoading(false);
    }
  }, []);

  // run 切换时重读；run 结束（runFinished 变 true）时再读一次拿到最终产物
  useEffect(() => {
    if (!activeRunId) {
      setArtifacts([]);
      return;
    }
    void loadArtifacts(activeRunId);
  }, [activeRunId, runFinished, refreshToken, loadArtifacts]);

  const downloadArtifact = useCallback(async (name: string) => {
    if (!activeRunId) return;
    try {
      const blob = await api.downloadArtifact(activeRunId, name);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
    } catch (e: any) {
      window.alert(e?.message ?? '下载失败');
    }
  }, [activeRunId]);

  const revealArtifact = useCallback(async (name: string) => {
    if (!activeRunId) return;
    try {
      const res = await api.revealArtifact(activeRunId, name);
      if (res && res.revealed === false) {
        window.alert(`无法打开文件夹（${res.path ?? '路径未知'}）。浏览器模式下不支持，桌面版可用。`);
      }
    } catch (e: any) {
      window.alert(e?.message ?? '定位失败');
    }
  }, [activeRunId]);

  const fmtSize = (n: number) => {
    if (!n) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  };

  const loadFiles = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.listFiles(1, 50, workspaceId);
      const items = ((data.files || []) as FileItem[]).map((f) => ({
        ...f,
        kind: f.kind || kindOf(f.filename),
      }));
      setFiles(items);
      setTotal(data.total ?? items.length);
    } catch (e: any) {
      setError(e?.message || '加载文件列表失败');
      setFiles([]);
    } finally {
      setLoading(false);
    }
  }, [workspaceId]);

  useEffect(() => {
    loadFiles();
  }, [loadFiles]);

  // 预览：文本读内容，图片用 blob URL，其余提示用系统程序打开
  useEffect(() => {
    let revoked: string | null = null;
    let cancelled = false;
    setPreview(null);
    if (!selectedFile) return;
    const kind = selectedFile.kind || kindOf(selectedFile.filename);
    (async () => {
      try {
        const blob = await api.fetchFileBlob(selectedFile.file_id);
        if (cancelled) return;
        if (kind === 'image') {
          const url = URL.createObjectURL(blob);
          revoked = url;
          setPreview({ url });
        } else if (isTextPreviewable(selectedFile)) {
          const text = await blob.text();
          setPreview({ text: text.length > 20000 ? `${text.slice(0, 20000)}\n\n…（已截断，完整内容请下载）` : text });
        } else {
          setPreview({ error: '该格式不支持内置预览，点「打开」用系统程序查看' });
        }
      } catch (e: any) {
        if (!cancelled) setPreview({ error: e?.message || '预览失败' });
      }
    })();
    return () => {
      cancelled = true;
      if (revoked) URL.revokeObjectURL(revoked);
    };
  }, [selectedFile]);

  const counts = useMemo(() => {
    const out: Record<string, number> = { all: files.length };
    for (const f of files) {
      const k = f.kind || kindOf(f.filename);
      out[k] = (out[k] || 0) + 1;
    }
    return out;
  }, [files]);

  const visibleFiles = useMemo(() => {
    const list = kindFilter === 'all'
      ? files
      : files.filter((f) => (f.kind || kindOf(f.filename)) === kindFilter);
    return [...list].sort((a, b) =>
      sortKey === 'name'
        ? a.filename.localeCompare(b.filename)
        : String(b.created_at || '').localeCompare(String(a.created_at || ''))
    );
  }, [files, kindFilter, sortKey]);

  const withBusy = async (id: string, fn: () => Promise<void>) => {
    setBusyId(id);
    try {
      await fn();
    } finally {
      setBusyId(null);
    }
  };

  const handleOpen = (file: FileItem) => withBusy(file.file_id, async () => {
    try {
      const res = await api.openFile(file.file_id);
      if (!res.opened) {
        window.alert('系统未能打开该文件，请先下载后用本地程序查看');
      }
    } catch (e: any) {
      window.alert(e?.message ?? '打开失败');
    }
  });

  const handleReveal = (file: FileItem) => withBusy(file.file_id, async () => {
    try {
      await api.revealFile(file.file_id);
    } catch (e: any) {
      window.alert(e?.message ?? '定位失败');
    }
  });

  const handleDelete = (file: FileItem) => withBusy(file.file_id, async () => {
    if (!window.confirm(`确定删除「${file.filename}」？该操作会同时删除磁盘上的文件，且不可恢复。`)) {
      return;
    }
    try {
      await api.deleteFile(file.file_id);
      if (selectedFile?.file_id === file.file_id) setSelectedFile(null);
      await loadFiles();
    } catch (e: any) {
      window.alert(e?.message ?? '删除失败');
    }
  });

  const handleDownload = (file: FileItem) => withBusy(file.file_id, async () => {
    try {
      const blob = await api.fetchFileBlob(file.file_id);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = file.filename;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
    } catch (e: any) {
      window.alert(e?.message ?? '下载失败');
    }
  });

  return (
    <aside className="flex flex-col h-[calc(100vh-60px)] border-l border-slate-200 bg-white">
      {/* 文件浏览器头部 */}
      <div className="p-4 border-b border-slate-200">
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <svg className="h-5 w-5 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-6l-2-2H5a2 2 0 00-2 2z" />
            </svg>
            <span className="text-sm font-semibold">项目文件</span>
            <span className="text-xs text-slate-400">{total}</span>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={loadFiles}
              title="刷新列表"
              className="p-1.5 text-slate-400 hover:text-slate-600 rounded hover:bg-slate-50"
            >
              <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v6h6M20 20v-6h-6M5.5 15a7 7 0 0011.9 2M18.5 9a7 7 0 00-11.9-2" />
              </svg>
            </button>
            <button
              onClick={() => setSortKey(k => (k === 'time' ? 'name' : 'time'))}
              title={sortKey === 'time' ? '当前按时间排序，点击按名称排序' : '当前按名称排序，点击按时间排序'}
              className="p-1.5 text-slate-400 hover:text-slate-600 rounded hover:bg-slate-50"
            >
              <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 4h13M3 8h9m-9 4h6m4 0h4m-4 0v2m0-2h2" />
              </svg>
            </button>
          </div>
        </div>

        {/* 分类筛选：不再把所有文件堆在一起 */}
        <div className="flex flex-wrap gap-1">
          {KIND_FILTERS.map((f) => {
            const n = counts[f.key] ?? 0;
            const active = kindFilter === f.key;
            return (
              <button
                key={f.key}
                onClick={() => setKindFilter(f.key)}
                disabled={f.key !== 'all' && n === 0}
                className={`rounded-full px-2 py-0.5 text-[11px] transition ${
                  active
                    ? 'bg-blue-600 text-white'
                    : n === 0
                      ? 'bg-slate-50 text-slate-300 cursor-not-allowed'
                      : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
              >
                {f.label}{f.key === 'all' ? ` ${n}` : n ? ` ${n}` : ''}
              </button>
            );
          })}
        </div>
      </div>

      {/* 文件列表 */}
      <div className="flex-1 overflow-y-auto p-2">
        {/* 本轮产物：agent 跑完生成的文件，直接在这里下载/定位 */}
        {activeRunId && (
          <div className="mb-2 rounded-lg border border-emerald-100 bg-emerald-50/40">
            <div className="flex items-center justify-between px-2 pt-1.5">
              <span className="text-[11px] font-medium text-emerald-800">
                本轮产物{artifacts.length ? ` · ${artifacts.length}` : ''}
              </span>
              <span className="flex items-center gap-1">
              <button
                onClick={async () => {
                  if (!activeRunId) return;
                  setArtError(null);
                  try {
                    await api.exportRunDocx(activeRunId);
                    await loadArtifacts(activeRunId);
                  } catch (e: any) {
                    setArtError(e?.message ?? '导出失败');
                  }
                }}
                title="把本轮正文导出为 Word（有工作空间目录就写进去）"
                className="rounded px-1 text-[10px] text-emerald-700 hover:bg-white"
              >
                导出 Word
              </button>
              <button
                onClick={() => activeRunId && loadArtifacts(activeRunId)}
                title="刷新产物列表"
                className="p-0.5 text-emerald-600/70 hover:text-emerald-700"
              >
                <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v6h6M20 20v-6h-6M5.5 15a7 7 0 0011.9 2M18.5 9a7 7 0 00-11.9-2" />
                </svg>
              </button>
              </span>
            </div>

            {artLoading && <p className="px-2 py-1.5 text-[10px] text-slate-400">读取中…</p>}
            {!artLoading && artError && (
              <p className="px-2 py-1.5 text-[10px] text-red-600">{artError}</p>
            )}
            {!artLoading && !artError && artifacts.length === 0 && (
              <p className="px-2 pb-1.5 pt-0.5 text-[10px] text-slate-400">
                {runFinished
                  ? '本轮没有产生文件（可能被拒绝，或还没到写文件阶段）'
                  : '跑完后会出现在这里：review.md、references.bib 等'}
              </p>
            )}
            {!artLoading && artifacts.map((a) => (
              <div key={a.name} className="group flex items-center gap-1 px-2 py-0.5">
                <span className="min-w-0 flex-1 truncate text-[11px] text-slate-700" title={a.name}>
                  {a.name}
                </span>
                <span className="shrink-0 text-[9px] text-slate-400">{fmtSize(a.size_bytes)}</span>
                <button
                  onClick={() => downloadArtifact(a.name)}
                  className="shrink-0 rounded px-1 text-[10px] text-blue-600 opacity-0 hover:bg-blue-50 group-hover:opacity-100"
                  title="下载到本机"
                >
                  下载
                </button>
                <button
                  onClick={() => revealArtifact(a.name)}
                  className="shrink-0 rounded px-1 text-[10px] text-slate-500 opacity-0 hover:bg-slate-100 group-hover:opacity-100"
                  title="在文件夹中定位（桌面版）"
                >
                  定位
                </button>
              </div>
            ))}
          </div>
        )}

        {loading && (
          <p className="text-xs text-slate-400 text-center py-6">正在加载文件列表...</p>
        )}

        {!loading && error && (
          <div className="text-center py-6">
            <p className="text-xs text-red-600 mb-2">加载失败：{error}</p>
            <button onClick={loadFiles} className="text-xs px-3 py-1.5 rounded border border-slate-200 text-slate-600 hover:bg-slate-50">
              重试
            </button>
          </div>
        )}

        {!loading && !error && visibleFiles.length === 0 && (
          <p className="text-xs text-slate-400 text-center py-6">
            {files.length === 0 ? '暂无文件，上传后会显示在这里' : '该分类下没有文件'}
          </p>
        )}

        {!loading && !error && visibleFiles.map((file) => {
          const kind = file.kind || kindOf(file.filename);
          const active = selectedFile?.file_id === file.file_id;
          return (
            <div
              key={file.file_id}
              onClick={() => setSelectedFile(file)}
              className={`group flex items-center justify-between gap-2 p-2 rounded-lg cursor-pointer transition ${
                active ? 'bg-blue-50 border border-blue-200' : 'hover:bg-slate-50 border border-transparent'
              }`}
            >
              <div className="flex items-center gap-3 min-w-0">
                <svg className="h-5 w-5 shrink-0 text-slate-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                </svg>
                <div className="flex flex-col min-w-0">
                  <span className="text-sm text-slate-700 truncate">{file.filename}</span>
                  <span className="text-[10px] text-slate-400">
                    {KIND_LABEL[kind]} · {formatSize(file.size)} · {formatTime(file.created_at)}
                  </span>
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-0.5 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition">
                <button
                  title="打开"
                  disabled={busyId === file.file_id}
                  onClick={(e) => { e.stopPropagation(); handleOpen(file); }}
                  className="rounded p-1 text-slate-400 hover:bg-white hover:text-blue-600"
                ><svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" /></svg></button>
                <button
                  title="所在文件夹"
                  disabled={busyId === file.file_id}
                  onClick={(e) => { e.stopPropagation(); handleReveal(file); }}
                  className="rounded p-1 text-slate-400 hover:bg-white hover:text-blue-600"
                ><svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-6l-2-2H5a2 2 0 00-2 2z" /></svg></button>
                <button
                  title="删除"
                  disabled={busyId === file.file_id}
                  onClick={(e) => { e.stopPropagation(); handleDelete(file); }}
                  className="rounded p-1 text-slate-400 hover:bg-white hover:text-red-600"
                ><svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16" /></svg></button>
              </div>
            </div>
          );
        })}
      </div>

      {/* 文件详情 + 预览 */}
      {selectedFile && (
        <div className="border-t border-slate-200 p-4 max-h-[45vh] overflow-y-auto">
          <div className="flex items-center justify-between mb-2">
            <div className="flex items-center gap-2 min-w-0">
              <svg className="h-4 w-4 shrink-0 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
              </svg>
              <span className="text-sm font-medium truncate">{selectedFile.filename}</span>
            </div>
            <button onClick={() => setSelectedFile(null)} className="text-xs text-slate-400 hover:text-slate-600">
              关闭
            </button>
          </div>

          <div className="mb-2 flex flex-wrap gap-1">
            <button onClick={() => handleOpen(selectedFile)} className="rounded border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50">打开</button>
            <button onClick={() => handleReveal(selectedFile)} className="rounded border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50">所在文件夹</button>
            <button onClick={() => handleDownload(selectedFile)} className="rounded border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50">下载</button>
            <button onClick={() => handleDelete(selectedFile)} className="rounded border border-red-200 px-2 py-1 text-[11px] text-red-600 hover:bg-red-50">删除</button>
          </div>

          <dl className="space-y-1.5 rounded border border-slate-200 bg-slate-50 p-3 text-xs">
            <div className="flex justify-between gap-2">
              <dt className="shrink-0 text-slate-500">大小</dt>
              <dd className="text-slate-700 text-right break-all">{formatSize(selectedFile.size)}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt className="shrink-0 text-slate-500">类型</dt>
              <dd className="text-slate-700 text-right break-all">
                {KIND_LABEL[selectedFile.kind || kindOf(selectedFile.filename)]} · {selectedFile.mime_type || '—'}
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt className="shrink-0 text-slate-500">创建时间</dt>
              <dd className="text-slate-700 text-right">{formatTime(selectedFile.created_at)}</dd>
            </div>
          </dl>

          <div className="mt-2">
            {preview?.url && (
              <img src={preview.url} alt={selectedFile.filename} className="max-h-48 w-full rounded border border-slate-200 object-contain bg-slate-50" />
            )}
            {preview?.text !== undefined && (
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded border border-slate-200 bg-slate-50 p-2 text-[11px] text-slate-700">
                {preview.text}
              </pre>
            )}
            {preview?.error && (
              <p className="rounded border border-amber-200 bg-amber-50 p-2 text-[11px] text-amber-800">{preview.error}</p>
            )}
          </div>
        </div>
      )}
    </aside>
  );
}
