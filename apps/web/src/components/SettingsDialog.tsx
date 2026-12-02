import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';

interface SettingsDialogProps {
  open: boolean;
  onClose: () => void;
  /** 保存成功后回调，让主界面刷新「模型」状态 */
  onSaved?: () => void;
}

interface LlmForm {
  base_url: string;
  model: string;
  api_key: string;
  temperature: number;
  timeout_seconds: number;
}

const PRESETS: Array<{ label: string; base: string; model: string }> = [
  { label: '商汤日日新 / 书生（OpenAI 兼容）', base: 'https://api.sensenova.cn/compatible-mode/v1', model: 'SenseChat-5' },
  { label: 'OpenAI', base: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
  { label: 'DeepSeek', base: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  { label: '本地 Ollama', base: 'http://127.0.0.1:11434/v1', model: 'qwen2.5' },
];

export function SettingsDialog({ open, onClose, onSaved }: SettingsDialogProps) {
  const [form, setForm] = useState<LlmForm>({
    base_url: '',
    model: '',
    api_key: '',
    temperature: 0.3,
    timeout_seconds: 60,
  });
  const [masked, setMasked] = useState('');
  const [configured, setConfigured] = useState(false);
  const [configPath, setConfigPath] = useState('');
  const [sourceLabel, setSourceLabel] = useState('');
  const [source, setSource] = useState('');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [message, setMessage] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setMessage(null);
    try {
      const s = await api.getSettings();
      setForm({
        base_url: s.llm.base_url || '',
        model: s.llm.model || '',
        api_key: '',
        temperature: s.llm.temperature ?? 0.3,
        timeout_seconds: s.llm.timeout_seconds ?? 60,
      });
      setMasked(s.llm.api_key_masked || '');
      setConfigured(!!s.llm.configured);
      setConfigPath(s.config_path || '');
      setSource(s.llm.source || '');
      setSourceLabel(s.llm.source_label || '');
    } catch (e: any) {
      setMessage({ kind: 'err', text: e?.message ?? '读取配置失败' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) load();
  }, [open, load]);

  if (!open) return null;

  const save = async () => {
    setSaving(true);
    setMessage(null);
    try {
      const payload: Record<string, unknown> = {
        base_url: form.base_url.trim(),
        model: form.model.trim(),
        temperature: form.temperature,
        timeout_seconds: form.timeout_seconds,
      };
      // 留空表示"沿用已保存的 key"，避免掩码值被写回去
      if (form.api_key.trim()) payload.api_key = form.api_key.trim();
      const s = await api.saveSettings(payload as any);
      setMasked(s.llm.api_key_masked || '');
      setConfigured(!!s.llm.configured);
      setSource(s.llm.source || '');
      setSourceLabel(s.llm.source_label || '');
      setForm((f) => ({ ...f, api_key: '' }));
      setMessage({ kind: 'ok', text: '已保存，后续新建的运行会使用该模型' });
      onSaved?.();
    } catch (e: any) {
      setMessage({ kind: 'err', text: e?.message ?? '保存失败' });
    } finally {
      setSaving(false);
    }
  };

  const test = async () => {
    setTesting(true);
    setMessage(null);
    try {
      const r = await api.testLlm();
      setMessage(
        r.ok
          ? { kind: 'ok', text: `连接正常 · ${r.model} · ${r.latency_ms}ms · 回复「${r.reply}」` }
          : { kind: 'err', text: `连接失败：${r.error}` }
      );
    } catch (e: any) {
      setMessage({ kind: 'err', text: e?.message ?? '测试失败' });
    } finally {
      setTesting(false);
    }
  };

  const field = 'w-full rounded-md border border-slate-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:outline-none';

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4">
      <div className="w-full max-w-lg overflow-hidden rounded-xl bg-white shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-3">
          <div>
            <h3 className="text-sm font-semibold text-slate-900">模型配置</h3>
            <p className="mt-0.5 text-[11px] text-slate-500">
              配置后，新建的运行将由该模型生成阶段内容
            </p>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-slate-600">✕</button>
        </div>

        <div className="max-h-[70vh] space-y-3 overflow-y-auto px-5 py-4">
          {loading ? (
            <p className="py-6 text-center text-xs text-slate-400">读取中…</p>
          ) : (
            <>
              <div>
                <label className="mb-1 block text-xs font-medium text-slate-600">快速填充</label>
                <div className="flex flex-wrap gap-1.5">
                  {PRESETS.map((p) => (
                    <button
                      key={p.label}
                      type="button"
                      onClick={() => setForm((f) => ({ ...f, base_url: p.base, model: p.model }))}
                      className="rounded-full border border-slate-200 bg-slate-50 px-2 py-1 text-[11px] text-slate-600 hover:border-blue-300 hover:text-blue-700"
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-slate-600">
                  API Base URL（OpenAI 兼容，需以 /v1 结尾）
                </label>
                <input
                  data-testid="settings-base-url"
                  className={field}
                  placeholder="https://api.deepseek.com/v1"
                  value={form.base_url}
                  onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
                />
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">模型名</label>
                  <input
                    data-testid="settings-model"
                    className={field}
                    placeholder="deepseek-chat"
                    value={form.model}
                    onChange={(e) => setForm((f) => ({ ...f, model: e.target.value }))}
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">温度</label>
                  <input
                    type="number"
                    step="0.1"
                    min="0"
                    max="2"
                    className={field}
                    value={form.temperature}
                    onChange={(e) => setForm((f) => ({ ...f, temperature: Number(e.target.value) }))}
                  />
                </div>
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-slate-600">
                  API Key {masked ? <span className="text-slate-400">（已保存：{masked}，留空不修改）</span> : null}
                </label>
                <input
                  data-testid="settings-api-key"
                  type="password"
                  autoComplete="off"
                  className={field}
                  placeholder={masked ? '留空则沿用已保存的密钥' : 'sk-…'}
                  value={form.api_key}
                  onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                />
                <p className="mt-1 text-[11px] text-slate-400">
                  密钥只写入本机配置文件，接口返回一律掩码。
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-2 rounded-lg bg-slate-50 px-3 py-2 text-[11px] text-slate-500">
                <span className={`h-2 w-2 rounded-full ${configured ? 'bg-emerald-500' : 'bg-slate-300'}`} />
                {configured ? '已配置，运行将调用真实模型' : '未配置，将使用内置演示文案'}
                {sourceLabel && (
                  <span className="rounded bg-white px-1.5 py-0.5 text-[10px] text-slate-500 ring-1 ring-slate-200">
                    当前生效：{sourceLabel}
                  </span>
                )}
                {source === 'config' && (
                  <button
                    type="button"
                    onClick={async () => {
                      setSaving(true);
                      setMessage(null);
                      try {
                        await api.saveSettings({ base_url: '', model: '', api_key: '' });
                        await load();
                        setMessage({ kind: 'ok', text: '已清空本地设置，改用内置配置（.env）' });
                        onSaved?.();
                      } catch (e: any) {
                        setMessage({ kind: 'err', text: e?.message ?? '恢复失败' });
                      } finally {
                        setSaving(false);
                      }
                    }}
                    disabled={saving}
                    className="ml-auto rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                  >
                    改用内置配置
                  </button>
                )}
              </div>

              <p className="text-[10px] text-slate-400">
                接口地址、模型名、密钥必须来自同一家服务；换服务商时三项要一起改。
              </p>

              {configPath && (
                <p className="break-all font-mono text-[10px] text-slate-400">配置文件：{configPath}</p>
              )}

              {message && (
                <p
                  className={`rounded-md px-2.5 py-1.5 text-xs ${
                    message.kind === 'ok'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-red-50 text-red-700'
                  }`}
                >
                  {message.text}
                </p>
              )}
            </>
          )}
        </div>

        <div className="flex justify-end gap-2 border-t border-slate-100 px-5 py-3">
          <button
            onClick={test}
            disabled={testing || loading}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            {testing ? '测试中…' : '测试连接'}
          </button>
          <button
            onClick={save}
            disabled={saving || loading}
            className="rounded-md bg-blue-600 px-4 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
    </div>
  );
}
