import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';

/**
 * 技能面板：把「提示词 + 参数 + 分类」封装成可复用模板。
 *
 * 不是模型自主调工具——用户选技能、填空、运行，产出与预期一致，
 * 出错也能复现。这是「让 skill 好用」的最小实现。
 */

interface SkillParam {
  name: string;
  label?: string;
  placeholder?: string;
  required?: boolean;
  default?: string;
}

interface Skill {
  id: string;
  name: string;
  description?: string;
  category: 'literature' | 'office' | 'code';
  prompt: string;
  params: SkillParam[];
  builtin?: boolean;
}

const CATS: Array<{ key: '' | 'literature' | 'office' | 'code'; label: string }> = [
  { key: '', label: '全部' },
  { key: 'literature', label: '文献分析' },
  { key: 'office', label: '通用办公' },
  { key: 'code', label: '代码开发' },
];

const CAT_LABEL: Record<string, string> = {
  literature: '文献分析',
  office: '通用办公',
  code: '代码开发',
};

const CAT_STYLE: Record<string, string> = {
  literature: 'bg-blue-50 text-blue-700 ring-blue-200',
  office: 'bg-emerald-50 text-emerald-700 ring-emerald-200',
  code: 'bg-violet-50 text-violet-700 ring-violet-200',
};

export function SkillPanel({
  open,
  onClose,
  onStarted,
}: {
  open: boolean;
  onClose: () => void;
  onStarted: (run: { id: string; goal: string; created_at: string; status: string }) => void;
}) {
  const [skills, setSkills] = useState<Skill[]>([]);
  const [cat, setCat] = useState<'' | 'literature' | 'office' | 'code'>('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState<Skill | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [running, setRunning] = useState(false);
  const [creating, setCreating] = useState(false);
  const [draft, setDraft] = useState({ name: '', prompt: '', category: 'office' as Skill['category'] });

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.listSkills(cat || undefined);
      setSkills((data.skills || []) as Skill[]);
    } catch (e: any) {
      setError(e?.message ?? '加载技能失败');
    } finally {
      setLoading(false);
    }
  }, [cat]);

  useEffect(() => {
    if (open) {
      load();
      setActive(null);
    }
  }, [open, load]);

  if (!open) return null;

  const pick = (s: Skill) => {
    setActive(s);
    const init: Record<string, string> = {};
    for (const p of s.params || []) init[p.name] = p.default || '';
    setValues(init);
    setError(null);
  };

  const submit = async () => {
    if (!active) return;
    setRunning(true);
    setError(null);
    try {
      const res = await api.runSkill(active.id, values);
      onStarted({
        id: res.run_id,
        goal: res.goal,
        created_at: res.created_at || new Date().toISOString(),
        status: res.status || 'queued',
      });
      onClose();
      setActive(null);
    } catch (e: any) {
      setError(e?.message ?? '运行失败');
    } finally {
      setRunning(false);
    }
  };

  const remove = async (s: Skill) => {
    if (!window.confirm(`删除技能「${s.name}」？`)) return;
    try {
      await api.deleteSkill(s.id);
      if (active?.id === s.id) setActive(null);
      await load();
    } catch (e: any) {
      setError(e?.message ?? '删除失败');
    }
  };

  const create = async () => {
    if (!draft.name.trim() || !draft.prompt.trim()) {
      setError('名称和提示词都要填');
      return;
    }
    setRunning(true);
    setError(null);
    try {
      // 参数由后端从 {占位符} 自动推导，用户只写一句话模板
      await api.createSkill({
        name: draft.name.trim(),
        prompt: draft.prompt.trim(),
        category: draft.category,
      });
      setCreating(false);
      setDraft({ name: '', prompt: '', category: 'office' });
      await load();
    } catch (e: any) {
      setError(e?.message ?? '创建失败');
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4" onClick={onClose}>
      <div
        className="flex max-h-[80vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl bg-white shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
          <div className="flex items-center gap-2">
            <span className="text-sm font-semibold text-slate-800">
              {active ? active.name : '技能'}
            </span>
            {active && (
              <span className={`rounded px-1.5 py-0.5 text-[10px] ring-1 ${CAT_STYLE[active.category]}`}>
                {CAT_LABEL[active.category]}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            {!active && (
              <button
                onClick={() => { setCreating((v) => !v); setError(null); }}
                className="rounded border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                {creating ? '取消' : '新建技能'}
              </button>
            )}
            {active && (
              <button
                onClick={() => { setActive(null); setError(null); }}
                className="rounded border border-slate-200 px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                返回列表
              </button>
            )}
            <button onClick={onClose} className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600" aria-label="关闭">
              ✕
            </button>
          </div>
        </div>

        {!active && (
          <div className="flex items-center gap-1 border-b border-slate-100 px-4 py-2">
            {CATS.map((c) => (
              <button
                key={c.key}
                onClick={() => setCat(c.key)}
                className={`rounded-full px-2.5 py-1 text-[11px] transition ${
                  cat === c.key ? 'bg-slate-900 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
              >
                {c.label}
              </button>
            ))}
            <span className="ml-auto text-[10px] text-slate-400">选一个技能，填参数就能跑</span>
          </div>
        )}

        <div className="flex-1 overflow-y-auto p-4">
          {error && (
            <p className="mb-3 rounded border border-red-200 bg-red-50 p-2 text-[11px] text-red-700">{error}</p>
          )}

          {!active && !creating && loading && <p className="py-8 text-center text-xs text-slate-400">加载中…</p>}

          {!active && creating && (
            <div className="space-y-3">
              <label className="block">
                <span className="mb-1 block text-[11px] font-medium text-slate-600">技能名称</span>
                <input
                  value={draft.name}
                  onChange={(e) => setDraft((d) => ({ ...d, name: e.target.value }))}
                  placeholder="例：实验方案生成"
                  className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:outline-none"
                />
              </label>
              <label className="block">
                <span className="mb-1 block text-[11px] font-medium text-slate-600">分类</span>
                <select
                  value={draft.category}
                  onChange={(e) => setDraft((d) => ({ ...d, category: e.target.value as Skill['category'] }))}
                  className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:outline-none"
                >
                  <option value="literature">文献分析</option>
                  <option value="office">通用办公</option>
                  <option value="code">代码开发</option>
                </select>
              </label>
              <label className="block">
                <span className="mb-1 block text-[11px] font-medium text-slate-600">
                  提示词模板（用 {'{变量}'} 表示要填的参数）
                </span>
                <textarea
                  value={draft.prompt}
                  onChange={(e) => setDraft((d) => ({ ...d, prompt: e.target.value }))}
                  rows={4}
                  placeholder="例：在桌面生成一份关于{topic}的实验方案文档，包含{parts}。"
                  className="w-full resize-none rounded-lg border border-slate-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:outline-none"
                />
              </label>
              <p className="text-[10px] text-slate-400">
                模板里的每个 {'{变量}'} 会自动变成一个必填参数，运行时填进去即可。
              </p>
              <div className="flex justify-end">
                <button
                  onClick={create}
                  disabled={running}
                  className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  {running ? '保存中…' : '保存技能'}
                </button>
              </div>
            </div>
          )}

          {!active && !creating && !loading && skills.length === 0 && (
            <p className="py-8 text-center text-xs text-slate-400">该分类下还没有技能</p>
          )}

          {!active && !creating && !loading && (
            <div className="grid gap-2 sm:grid-cols-2">
              {skills.map((s) => (
                <div
                  key={s.id}
                  className="group flex flex-col rounded-xl border border-slate-200 p-3 text-left transition hover:border-blue-300 hover:shadow-sm"
                >
                  <button onClick={() => pick(s)} className="text-left">
                    <div className="mb-1 flex items-center gap-2">
                      <span className="text-sm font-medium text-slate-800">{s.name}</span>
                      <span className={`rounded px-1.5 py-0.5 text-[10px] ring-1 ${CAT_STYLE[s.category]}`}>
                        {CAT_LABEL[s.category]}
                      </span>
                      {!s.builtin && (
                        <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">自定义</span>
                      )}
                    </div>
                    <p className="text-[11px] leading-relaxed text-slate-500">{s.description || s.prompt}</p>
                  </button>
                  <div className="mt-2 flex items-center justify-between">
                    <span className="text-[10px] text-slate-400">
                      {(s.params || []).filter((p) => p.required !== false).length} 个必填参数
                    </span>
                    {!s.builtin && (
                      <button
                        onClick={() => remove(s)}
                        className="text-[10px] text-slate-400 hover:text-red-600"
                      >
                        删除
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}

          {active && (
            <div className="space-y-3">
              <p className="rounded-lg bg-slate-50 p-2.5 text-[11px] leading-relaxed text-slate-500">
                模板：{active.prompt}
              </p>
              {(active.params || []).length === 0 && (
                <p className="text-[11px] text-slate-400">这个技能不需要参数，直接运行即可。</p>
              )}
              {(active.params || []).map((p) => (
                <label key={p.name} className="block">
                  <span className="mb-1 block text-[11px] font-medium text-slate-600">
                    {p.label || p.name}
                    {p.required !== false && <span className="ml-0.5 text-red-500">*</span>}
                  </span>
                  <input
                    value={values[p.name] ?? ''}
                    onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.value }))}
                    placeholder={p.placeholder || ''}
                    className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
                  />
                </label>
              ))}
              <div className="flex justify-end pt-1">
                <button
                  onClick={submit}
                  disabled={running}
                  className="rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50"
                >
                  {running ? '运行中…' : '运行'}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
