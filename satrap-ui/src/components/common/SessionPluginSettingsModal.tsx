import { useEffect, useState } from 'react';
import { pluginSettingsApi, type PluginSettingsContext, type SessionPluginSettings } from '@/api/pluginSettings';
import { PluginConfigFields } from './PluginConfigFields';
import type { ConfigOption } from './PluginConfigFields';
import { ragApi } from '@/api/rag';
import { Modal } from '@/components/ui/Modal';
import { Button } from '@/components/ui/Button';
import { Select as KitSelect } from '@/components/kit/Select';
import { confirmDiscard } from '@/hooks/useDirtyGuard';
import { errorText } from '@/utils/errorText';

interface Props {
  context: PluginSettingsContext | null;
  plugins: string[];
  onClose: () => void;
}

export function SessionPluginSettingsModal({ context, plugins, onClose }: Props) {
  const [plugin, setPlugin] = useState('');
  const [data, setData] = useState<SessionPluginSettings | null>(null);
  const [overrides, setOverrides] = useState<Record<string, unknown>>({});
  const [toolOverrides, setToolOverrides] = useState<Record<string, boolean>>({});
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [saving, setSaving] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [knowledgeBases, setKnowledgeBases] = useState<ConfigOption[]>([]);
  const [knowledgeState, setKnowledgeState] = useState<'loading' | 'error' | 'ready'>('ready');
  const selected = plugins.includes(plugin) ? plugin : plugins[0] || '';
  const platformId = context?.platformId;
  const sessionId = context?.sessionId;

  useEffect(() => {
    setData(null);
    setKnowledgeBases([]);
    setKnowledgeState('loading');
    setError('');
    setNotice('');
    if (!platformId || !sessionId || !selected) {
      setKnowledgeState('ready');
      return;
    }
    let cancelled = false;
    pluginSettingsApi.get({ platformId, sessionId }, selected).then(async (result) => {
      if (cancelled) return;
      const needsKb = Object.values(result.schema).some((field) => field.type.startsWith('knowledge_base'));
      setKnowledgeState(needsKb ? 'loading' : 'ready');
      setData(result);
      setOverrides(result.overrides);
      setToolOverrides(result.tool_overrides || {});
      if (needsKb) {
        try {
          const libraries = await ragApi.list({ platformId, sessionId });
          if (!cancelled) {
            setKnowledgeBases(libraries.knowledge_bases.map((item) => ({ value: item.id, label: item.name, scope: item.scope })));
            setKnowledgeState('ready');
          }
        } catch {
          if (!cancelled) setKnowledgeState('error');
        }
      }
    }).catch((reason) => {
      if (!cancelled) {
        setKnowledgeState('ready');
        setError(reason.response?.data?.error || reason.message || String(reason));
      }
    });
    return () => { cancelled = true; };
  }, [platformId, sessionId, selected, refresh]);

  const save = async () => {
    if (!context || !data) return;
    setSaving(true);
    setError('');
    setNotice('');
    try {
      const result = await pluginSettingsApi.save(context, selected, overrides, data.revision, data.tool_descriptions ? {
        tool_overrides: toolOverrides, expected_tool_revision: data.tool_revision || 0,
      } : undefined);
      setData(result);
      setOverrides(result.overrides);
      setToolOverrides(result.tool_overrides || {});
      setNotice(result.runtime?.ok === false ? '配置已保存, 运行时应用失败, 请检查配置' : result.runtime?.ok ? '已保存并应用' : '已保存, 将在下一轮或下次激活时应用');
    } catch (reason) {
      setError(errorText(reason, '保存失败'));
    } finally { setSaving(false); }
  };

  const dirty = data !== null && (
    JSON.stringify(overrides) !== JSON.stringify(data.overrides)
    || JSON.stringify(toolOverrides) !== JSON.stringify(data.tool_overrides || {})
  );
  const guardedClose = () => {
    if (saving) return;
    if (dirty && !confirmDiscard()) return;
    onClose();
  };

  return <Modal open={context !== null} title="会话插件参数" onClose={guardedClose} size="lg">
    <div className="space-y-4">
      <p className="text-sm text-text-secondary">仅保存当前会话主动修改的参数，其余参数继续继承。{sessionId}</p>
      <KitSelect className="field w-full" value={selected} disabled={saving} onChange={(value) => {
        if (value === selected) return;
        if (dirty && !confirmDiscard()) return;
        setPlugin(value);
      }}>
        {plugins.length === 0 && <option value="">没有可配置的插件</option>}
        {plugins.map((name) => <option key={name} value={name}>{name}</option>)}
      </KitSelect>
      {error && <p role="alert" className="text-sm text-error">{error}</p>}
      {notice && <p role="status" className="text-sm text-text-secondary">{notice}</p>}
      {data ? <PluginConfigFields schema={data.schema} values={overrides} inherited={data.inherited} sources={data.inherited_sources || data.sources} modelOptions={data.model_options} knowledgeBases={knowledgeBases} knowledgeState={knowledgeState} sessionMode disabled={saving}
        onChange={(key, value) => setOverrides((current) => ({ ...current, [key]: value }))}
        onReset={(key) => setOverrides((current) => { const next = { ...current }; delete next[key]; return next; })} />
        : selected && !error && <p className="text-sm text-text-tertiary">加载中...</p>}
      {data?.tool_descriptions && <div className="space-y-3"><p className="font-medium">当前会话的工具开关</p>
        {Object.entries(data.tool_descriptions).map(([name, description]) => <div key={name} className="space-y-1">
          <label className="flex items-center gap-2"><input type="checkbox" disabled={saving} aria-label={name}
            checked={toolOverrides[name] ?? data.inherited_tools?.[name] ?? true}
            onChange={(event) => setToolOverrides((current) => ({ ...current, [name]: event.target.checked }))} /><span>{description}</span></label>
          <p className="text-xs text-text-secondary">{name} · {Object.prototype.hasOwnProperty.call(toolOverrides, name) ? '当前会话覆盖' : '继承上层工具配置'}</p>
          {Object.prototype.hasOwnProperty.call(toolOverrides, name) && <Button size="sm" variant="ghost" disabled={saving} onClick={() => setToolOverrides((current) => {
            const next = { ...current }; delete next[name]; return next;
          })}>恢复工具继承</Button>}
        </div>)}</div>}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" disabled={saving} onClick={() => { if (!dirty || confirmDiscard()) setRefresh((value) => value + 1); }}>重新加载</Button>
        <Button variant="ghost" disabled={!data || saving} onClick={() => { setOverrides({}); setToolOverrides({}); }}>全部恢复继承</Button>
        <Button variant="primary" disabled={!data || saving} onClick={save}>{saving ? '保存中...' : '保存'}</Button>
      </div>
    </div>
  </Modal>;
}
