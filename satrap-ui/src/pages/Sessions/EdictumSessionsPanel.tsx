import { useConfirm } from '@/hooks/useConfirm';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Plus, Puzzle, RefreshCw, Settings, Trash2 } from 'lucide-react';

import { edictumApi } from '@/api/edictum';
import { sessionApi } from '@/api/session';
import { controlApi } from '@/api/control';
import type { ConfigReloadResult } from '@/api/backend';
import { createEdictumApplication } from '@/api/backend';
import { ApplicationUnconfirmedError, applicationPhaseLabel } from '@/api/runtimeApplication';
import { useRuntimeApplication } from '@/hooks/useRuntimeApplication';
import { RuntimeApplicationProgress } from '@/components/common/RuntimeApplicationProgress';
import { useBackendStore } from '@/stores/useBackendStore';
import { useConfigStore } from '@/stores/useConfigStore';
import { useShallow } from 'zustand/react/shallow';
import { useConfigWatch } from '@/hooks/useConfigWatch';
import type {
  EdictumAvailablePlugin,
  EdictumSessionConfig,
  EdictumTypeDefinition,
  PlatformConfig,
} from '@/api/types';
import { ActionButtons, DataTable, FormModal } from '@/components/common';
import type { Column, FormField } from '@/components/common';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { toast } from '@/components/ui/Toast';
import { EdictumPluginManager } from './EdictumPluginManager';
import { SessionEnabledToggle } from '@/components/common/SessionEnabledToggle';
import { readEdictumParams, writeEdictumParams } from '@/utils/edictumParams';
import { getThinkingOptions } from '@/utils/constants';

interface EdictumConfigItem {
  name: string;
  config: EdictumSessionConfig;
}

interface EdictumSessionsPanelProps {
  llmNames: string[];
  onRuntimeCreated?: () => void | Promise<void>;
}

function parsePlugins(value: string): EdictumSessionConfig['plugins'] {
  const parsed = JSON.parse(value) as unknown;
  if (!Array.isArray(parsed)) {
    throw new Error('插件配置必须是 JSON 数组');
  }
  for (const item of parsed) {
    if (typeof item === 'string' && item.trim()) continue;
    if (
      typeof item === 'object'
      && item !== null
      && !Array.isArray(item)
      && typeof (item as { name?: unknown }).name === 'string'
      && Boolean((item as { name: string }).name.trim())
    ) continue;
    throw new Error('插件项必须是非空名称或包含 name 的对象');
  }
  return parsed as EdictumSessionConfig['plugins'];
}

export function EdictumSessionsPanel({ llmNames, onRuntimeCreated }: EdictumSessionsPanelProps) {
  const confirm = useConfirm();
  useConfigWatch(['edictum']);
  const [searchParams] = useSearchParams();
  const linkedName = searchParams.get('edictum');
  const openedLink = useRef<string | null>(null);
  const { isRunning, reloadConfig } = useBackendStore(useShallow((state) => ({ isRunning: state.isRunning, reloadConfig: state.reloadConfig })));
  const [types, setTypes] = useState<EdictumTypeDefinition[]>([]);
  const [availablePlugins, setAvailablePlugins] = useState<EdictumAvailablePlugin[]>([]);
  const { edictumConfigs: configs, fetchEdictumConfigs, acceptEdictumConfig, llmConfigs } = useConfigStore(useShallow((state) => ({
    edictumConfigs: state.edictumConfigs, fetchEdictumConfigs: state.fetchEdictumConfigs, acceptEdictumConfig: state.acceptEdictumConfig, llmConfigs: state.llmConfigs })));
  const [platforms, setPlatforms] = useState<PlatformConfig[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [creatingName, setCreatingName] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingName, setEditingName] = useState<string | null>(null);
  const [pluginManagerName, setPluginManagerName] = useState<string | null>(null);
  const [pluginSaving, setPluginSaving] = useState(false);
  const [pluginProgress, setPluginProgress] = useState('');
  const [runtimeResult, setRuntimeResult] = useState<ConfigReloadResult | null>(null);
  const [runtimeApplyKind, setRuntimeApplyKind] = useState<'plugins' | 'full'>('plugins');
  const application = useRuntimeApplication<ConfigReloadResult>();
  const runApplication = application.apply;
  const applyRuntime = useCallback((operation: ReturnType<typeof createEdictumApplication>, kind: 'plugins' | 'full') => {
    setRuntimeResult(null);
    setRuntimeApplyKind(kind);
    return runApplication(operation, kind);
  }, [runApplication]);
  useEffect(() => {
    if (application.view?.result) {
      setRuntimeResult(application.view.result);
      setRuntimeApplyKind(application.view.kind);
    }
  }, [application.view?.result, application.view?.kind]);
  const [retryingRuntime, setRetryingRuntime] = useState(false);
  const [runtimeTargetName, setRuntimeTargetName] = useState<string | null>(null);
  const [runtimePlatformId, setRuntimePlatformId] = useState('');
  const [form, setForm] = useState({
    name: '',
    edictum_type: '',
    enabled: true,
    description: '',
    model_name: '',
    ...readEdictumParams({}, true),
    plugins: '[]',
  });

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const [availableTypes, plugins, platformResult] = await Promise.all([
        edictumApi.listTypes(),
        edictumApi.listPlugins(),
        controlApi.listPlatforms(),
        fetchEdictumConfigs(),
      ]);
      setTypes(availableTypes);
      setAvailablePlugins(plugins);
      setPlatforms(platformResult.platforms || []);
    } catch (error) {
      toast('error', '读取 Edictum 配置失败: ' + (error instanceof Error ? error.message : '未知错误'));
    } finally {
      setLoading(false);
    }
  }, [fetchEdictumConfigs]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const openCreate = useCallback(() => {
    setEditingName(null);
    setForm({
      name: '',
      edictum_type: types[0]?.name || '',
      enabled: true,
      description: '',
      model_name: llmNames[0] || '',
      ...readEdictumParams({}, true),
      plugins: ['simple', 'async_simple'].includes(types[0]?.name || '') && availablePlugins.some((plugin) => plugin.name === 'debug_logger')
        ? JSON.stringify([{ name: 'debug_logger', enabled: true, config: {}, capabilities: {} }], null, 2) : '[]',
    });
    setModalOpen(true);
  }, [llmNames, types, availablePlugins]);

  const openEdit = useCallback((name: string) => {
    const config = configs[name];
    if (!config) return;
    setEditingName(name);
    setForm({
      name,
      edictum_type: config.edictum_type,
      enabled: config.enabled,
      description: config.description || '',
      model_name: config.model_name || '',
      ...readEdictumParams(config.params || {}, ['simple', 'async_simple'].includes(config.edictum_type)),
      plugins: JSON.stringify(config.plugins || [], null, 2),
    });
    setModalOpen(true);
  }, [configs]);

  useEffect(() => {
    if (linkedName && configs[linkedName] && openedLink.current !== linkedName) {
      openedLink.current = linkedName;
      setPluginManagerName(linkedName);
    }
  }, [linkedName, configs]);

  const save = useCallback(async () => {
    if (application.view?.busy) { toast('warning', '正在查询或应用配置, 请等待本次结果'); return; }
    const name = form.name.trim();
    const typeName = form.edictum_type.trim();
    if (!name || !typeName) {
      toast('error', '名称和 Edictum 类型为必填项');
      return;
    }
    setSaving(true);
    let saved = false;
    try {
      if (['simple', 'async_simple'].includes(typeName) && form.thinking
        && !getThinkingOptions(llmConfigs[form.model_name]).some((option) => option.value === form.thinking)) {
        throw new Error('绑定模型不支持当前思考强度, 请重新选择');
      }
      const payload = {
        name,
        edictum_type: typeName,
        enabled: form.enabled,
        description: form.description,
        model_name: form.model_name,
        params: writeEdictumParams(form, ['simple', 'async_simple'].includes(typeName)),
        plugins: parsePlugins(form.plugins),
      };
      if (isRunning && editingName) {
        const preview = await edictumApi.previewFullRuntimeChanges(editingName, payload);
        const affected = preview.edictum_sessions.filter((item) => item.action !== 'noop');
        if (
          affected.length > 0
          && !(await confirm('本次配置将立即协调 ' + affected.length + ' 个活跃会话, 是否继续?'))
        ) return;
      }
      const updated = editingName ? await edictumApi.update(editingName, payload) : await edictumApi.create(payload);
      saved = true;
      const finalName = updated.name || name;
      acceptEdictumConfig(finalName, updated.config || await edictumApi.get(finalName), editingName || undefined);
      const reloadResult = isRunning ? await applyRuntime(createEdictumApplication('full', { config_name: finalName }), 'full') : null;
      if (reloadResult) { setRuntimeResult(reloadResult); setRuntimeApplyKind('full'); }
      const reloaded = !reloadResult || reloadResult.ok;
      toast(
        reloaded ? 'success' : 'warning',
        reloaded
          ? (editingName ? 'Edictum 配置已保存' : 'Edictum 配置已创建')
          : 'Edictum 配置已保存, 但后端热加载失败',
      );
      setModalOpen(false);
    } catch (error) {
      if (error instanceof ApplicationUnconfirmedError && error.code === 'query_stopped') return;
      toast(saved ? 'warning' : 'error', (saved ? 'Edictum 配置已保存, 运行时应用未确认: ' : '保存失败: ') + (error instanceof Error ? error.message : '未知错误'));
    } finally {
      setSaving(false);
    }
  }, [editingName, form, isRunning, acceptEdictumConfig, llmConfigs, applyRuntime, application.view?.busy, confirm]);

  const remove = useCallback(async (name: string) => {
    if (!(await confirm(`确定要删除 Edictum 配置 "${name}" 吗?`))) return;
    try {
      await edictumApi.remove(name);
      const reloaded = !isRunning || await reloadConfig();
      toast(
        reloaded ? 'success' : 'warning',
        reloaded ? 'Edictum 配置已删除' : 'Edictum 配置已删除, 但后端热加载失败',
      );
      await refresh();
    } catch (error) {
      toast('error', '删除失败: ' + (error instanceof Error ? error.message : '未知错误'));
    }
  }, [isRunning, refresh, reloadConfig, confirm]);

  const createRuntime = useCallback(async (name: string, selectedPlatformId?: string) => {
    const config = configs[name];
    if (!config) return;
    const boundPlatforms = platforms.filter(
      (platform) => platform.session_provider === 'edictum' && platform.session_type === name,
    );
    if (boundPlatforms.length > 1 && !selectedPlatformId) {
      setRuntimeTargetName(name);
      setRuntimePlatformId(boundPlatforms[0]?.id || '');
      return;
    }
    const targetPlatform = selectedPlatformId
      ? boundPlatforms.find((platform) => platform.id === selectedPlatformId)
      : boundPlatforms[0];
    if (selectedPlatformId && !targetPlatform) {
      toast('error', `目标平台不再绑定 Edictum 配置: ${selectedPlatformId}`);
      return;
    }
    setCreatingName(name);
    try {
      const result = await sessionApi.createRuntime({
        session_provider: 'edictum',
        session_type: name,
        platform_id: targetPlatform?.id,
        adapter_id: targetPlatform?.id,
        activate: isRunning,
      }, isRunning);
      toast(
        'success',
        isRunning
          ? `Edictum 会话已创建并激活: ${result.session.session_id}`
          : `Edictum 会话已冷创建: ${result.session.session_id}`,
      );
      await onRuntimeCreated?.();
    } catch (error) {
      toast('error', '创建运行时会话失败: ' + (error instanceof Error ? error.message : '未知错误'));
    } finally {
      setCreatingName(null);
    }
  }, [configs, isRunning, onRuntimeCreated, platforms]);

  const runtimePlatformOptions = useMemo(
    () => platforms
      .filter(
        (platform) => platform.session_provider === 'edictum'
          && platform.session_type === runtimeTargetName,
      )
      .map((platform) => ({ value: platform.id, label: `${platform.id} (${platform.type})` })),
    [platforms, runtimeTargetName],
  );

  const savePlugins = useCallback(async (plugins: EdictumSessionConfig['plugins']) => {
    if (!pluginManagerName) return;
    if (application.view?.busy) { toast('warning', '正在查询或应用配置, 请等待本次结果'); return; }
    setPluginSaving(true);
    let saved = false;
    try {
      if (isRunning) {
        setPluginProgress('正在核对活跃会话');
        const preview = await edictumApi.previewRuntimeChanges(pluginManagerName, plugins);
        const affected = preview.edictum_sessions.filter(
          (item) => item.config_name === pluginManagerName && (item.plugins?.length || 0) > 0,
        );
        const pluginChanges = affected.reduce((total, item) => total + (item.plugins?.length || 0), 0);
        if (
          pluginChanges > 0
          && !(await confirm(`本次插件配置将影响 ${affected.length} 个活跃会话, 共 ${pluginChanges} 项运行时变更, 是否继续?`))
        ) return;
      }
      setPluginProgress('正在保存插件配置');
      const updated = await edictumApi.update(pluginManagerName, { plugins });
      saved = true;
      acceptEdictumConfig(updated.name || pluginManagerName, updated.config || await edictumApi.get(pluginManagerName));
      if (isRunning) {
        setPluginProgress('配置已保存, 正在应用到该 Agent 的活跃会话');
        const result = await applyRuntime(createEdictumApplication('plugins', { config_name: pluginManagerName }), 'plugins');
        setRuntimeResult(result);
        setRuntimeApplyKind('plugins');
        const affected = result.edictum_sessions.filter(
          (item) => item.config_name === pluginManagerName,
        );
        const failed = affected.filter((item) => !item.ok);
        toast(
          failed.length === 0 ? 'success' : 'warning',
          failed.length === 0
            ? `Edictum 插件配置已保存, 已同步 ${affected.length} 个活跃会话`
            : `插件配置已保存, ${failed.length}/${affected.length} 个活跃会话同步失败`,
        );
      } else {
        toast('success', 'Edictum 插件配置已保存, 将在会话激活时生效');
      }
      setPluginManagerName(null);
    } catch (error) {
      if (error instanceof ApplicationUnconfirmedError && error.code === 'query_stopped') return;
      toast(saved ? 'warning' : 'error', (saved ? '插件配置已保存, 运行时应用未确认: ' : '插件配置保存失败: ') + (error instanceof Error ? error.message : '未知错误'));
    } finally {
      setPluginSaving(false);
      setPluginProgress('');
    }
  }, [isRunning, pluginManagerName, acceptEdictumConfig, applyRuntime, application.view?.busy, confirm]);

  const retryRuntimeChanges = useCallback(async () => {
    const failedSessions = runtimeResult?.edictum_sessions.filter((item) => !item.ok) || [];
    if (!failedSessions.length) return;
    setRetryingRuntime(true);
    try {
      const sessionRefs = failedSessions.map((item) => ({ platform_id: item.platform_id, session_id: item.session_id }));
      const result = await applyRuntime(createEdictumApplication(runtimeApplyKind, { session_refs: sessionRefs }), runtimeApplyKind);
      setRuntimeResult(result);
      const failed = result.edictum_sessions.filter((item) => !item.ok).length;
      toast(
        failed === 0 ? 'success' : 'warning',
        failed === 0 ? (runtimeApplyKind === 'full' ? '配置同步重试完成' : '插件漂移重试完成') : `仍有 ${failed} 个会话未同步`,
      );
      await onRuntimeCreated?.();
    } catch (error) {
      if (error instanceof ApplicationUnconfirmedError && error.code === 'query_stopped') return;
      toast('error', '重试失败: ' + (error instanceof Error ? error.message : '未知错误'));
    } finally {
      setRetryingRuntime(false);
    }
  }, [onRuntimeCreated, runtimeResult, runtimeApplyKind, applyRuntime]);

  const typeMap = useMemo(
    () => Object.fromEntries(types.map((definition) => [definition.name, definition])),
    [types],
  );
  const tableData = useMemo<EdictumConfigItem[]>(
    () => Object.entries(configs).map(([name, config]) => ({ name, config })),
    [configs],
  );
  const columns = useMemo<Column<EdictumConfigItem>[]>(() => [
    { key: 'name', title: '名称', render: (item) => <span className="font-medium">{item.name}</span> },
    {
      key: 'edictum_type',
      title: 'Edictum 类型',
      render: (item) => {
        const definition = typeMap[item.config.edictum_type];
        return (
          <div className="flex items-center gap-2">
            <span className="font-mono text-sm">{item.config.edictum_type}</span>
            {definition && <Badge variant="info">{definition.is_async ? 'async' : 'sync'}</Badge>}
          </div>
        );
      },
    },
    { key: 'model_name', title: '模型', render: (item) => item.config.model_name || '-' },
    {
      key: 'plugins',
      title: '插件',
      render: (item) => {
        const enabledCount = item.config.plugins.filter(
          (plugin) => typeof plugin === 'string' || plugin.enabled !== false,
        ).length;
        return item.config.plugins.length ? `${enabledCount}/${item.config.plugins.length} 启用` : '-';
      },
    },
    {
      key: 'enabled',
      title: '状态',
      render: (item) => (
        <SessionEnabledToggle provider="edictum" name={item.name} enabled={item.config.enabled}
          onChanged={async () => { await refresh(); await onRuntimeCreated?.(); }} />
      ),
    },
    {
      key: 'actions',
      title: '操作',
      render: (item) => (
        <ActionButtons actions={[
          {
            key: 'create-runtime',
            label: '创建会话',
            icon: <Plus className={`h-4 w-4 ${creatingName === item.name ? 'animate-pulse' : ''}`} />,
            onClick: () => createRuntime(item.name),
            title: isRunning ? '创建并激活会话' : '冷创建持久化会话',
            disabled: !item.config.enabled || creatingName !== null,
          },
          {
            key: 'plugins',
            icon: <Puzzle className="h-4 w-4" />,
            onClick: () => setPluginManagerName(item.name),
            title: '管理插件',
          },
          { key: 'edit', icon: <Settings className="h-4 w-4" />, onClick: () => openEdit(item.name), title: '编辑配置' },
          { key: 'delete', icon: <Trash2 className="h-4 w-4" />, onClick: () => remove(item.name), title: '删除', className: 'text-error hover:text-error' },
        ]} />
      ),
    },
  ], [createRuntime, creatingName, isRunning, openEdit, remove, refresh, onRuntimeCreated, typeMap]);

  const fields = useMemo<FormField[]>(() => [
    { key: 'name', label: '配置名称', required: true, placeholder: '如: platform-assistant' },
    {
      key: 'edictum_type',
      label: 'Edictum 类型',
      type: 'select',
      required: true,
      options: types.map((item) => ({
        value: item.name,
        label: `${item.name} (${item.is_async ? '异步' : '同步'})`,
      })),
    },
    { key: 'enabled', label: '启用配置', type: 'checkbox', placeholder: '允许后续运行时创建此会话' },
    {
      key: 'model_name',
      label: '绑定 LLM',
      type: 'select',
      options: [{ value: '', label: '暂不绑定' }, ...llmNames.map((name) => ({ value: name, label: name }))],
    },
    { key: 'description', label: '描述', placeholder: '说明该命名会话的用途' },
    ...(['simple', 'async_simple'].includes(form.edictum_type) ? [
      { key: 'system_prompt_enabled', label: '配置系统提示词', type: 'checkbox' as const, placeholder: '启用后使用下方提示词, 空文本会清空已有提示词' },
      { key: 'default_agent_prompt_enabled', label: '使用内置 Agent 提示', type: 'checkbox' as const, placeholder: '补充工具调用与结果核实的通用规则, 可与自定义提示同时使用' },
      { key: 'system_prompt', label: '系统提示词', type: 'textarea' as const, rows: 6, disabled: !form.system_prompt_enabled, placeholder: '填写 bot 的角色、行为要求和回复风格' },
      { key: 'thinking', label: '默认思考强度', type: 'select' as const,
        options: [{ value: '', label: '默认 (不发送思考参数)' }, ...getThinkingOptions(llmConfigs[form.model_name]).filter((option) => option.value !== 'default'),
          ...(form.thinking && !getThinkingOptions(llmConfigs[form.model_name]).some((option) => option.value === form.thinking)
            ? [{ value: form.thinking, label: `${form.thinking} (当前模型不支持, 请重新选择)` }] : [])] },
      { key: 'command_history_enabled', label: '命令写入上下文', type: 'checkbox' as const, placeholder: '让 AI 在后续对话中看到已执行的命令及回复, 不会额外调用模型' },
      { key: 'temperature', label: '温度', type: 'number' as const, min: 0, max: 2, step: 0.01, placeholder: '留空继承绑定模型配置' },
      { key: 'top_p', label: 'top_p', type: 'number' as const, min: 0, max: 1, step: 0.01, placeholder: '留空继承绑定模型配置' },
      { key: 'max_tokens', label: '最大输出 token 数', type: 'number' as const, min: 1, step: 1, placeholder: '留空继承绑定模型配置' },
    ] : []),
    { key: 'params', label: '其他会话参数 (JSON 对象)', type: 'textarea', rows: 6 },
  ], [llmNames, types, form.edictum_type, form.system_prompt_enabled, form.thinking, form.model_name, llmConfigs]);

  const fullProgressInModal = modalOpen && application.view?.kind === 'full' && application.view.application.label === form.name.trim();
  const pluginProgressInModal = pluginManagerName && application.view?.kind === 'plugins' && application.view.application.label === pluginManagerName;
  const progressCard = application.view ? <RuntimeApplicationProgress
    id={application.view.application.id} label={application.view.application.label} snapshot={application.view.snapshot}
    resultOk={application.view.result?.ok} busy={application.view.busy} error={application.view.error} onQuery={() => void application.query()}
  /> : undefined;

  return (
    <div className="space-y-4">
      <Card>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h3 className="text-lg font-semibold text-text-primary">可用 Edictum 类型</h3>
            <p className="mt-1 text-sm text-text-secondary">类型由后端注册表提供, 配置写入不需要启动平台后端</p>
          </div>
          <div className="flex gap-2">
            <Button variant="ghost" size="sm" onClick={refresh} disabled={loading}>
              <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            </Button>
            <Button variant="primary" onClick={openCreate} disabled={types.length === 0}>
              <Plus className="mr-2 h-4 w-4" />新建 Edictum 配置
            </Button>
          </div>
        </div>
        <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {types.map((definition) => (
            <div key={definition.name} className="rounded-sm bg-glass p-3">
              <div className="flex items-center gap-2">
                <span className="font-mono font-medium text-text-primary">{definition.name}</span>
                <Badge variant="info">{definition.is_async ? 'async' : 'sync'}</Badge>
              </div>
              <p className="mt-2 text-sm text-text-secondary">{definition.description || '暂无描述'}</p>
              <div className="mt-3 flex flex-wrap gap-2 text-xs text-text-secondary">
                {definition.capabilities.plugins && <Badge variant="default">插件</Badge>}
                {definition.capabilities.mcp && <Badge variant="default">MCP</Badge>}
                {definition.capabilities.stream && <Badge variant="default">流式</Badge>}
              </div>
            </div>
          ))}
          {!loading && types.length === 0 && (
            <p className="text-sm text-text-secondary">没有可用的 Edictum 类型</p>
          )}
        </div>
      </Card>

      <DataTable
        columns={columns}
        data={tableData}
        keyExtractor={(item) => item.name}
        emptyMessage="暂无 Edictum 命名配置"
      />

      {!fullProgressInModal && !pluginProgressInModal && progressCard}

      {runtimeResult && runtimeResult.edictum_sessions.length > 0 && (
        <Card>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h3 className="text-base font-semibold text-text-primary">插件运行时同步结果</h3>
              <p className="mt-1 text-sm text-text-secondary">
                展示每个活跃会话的实际应用状态, 回滚结果和残留漂移
              </p>
            </div>
            <Button variant="ghost" size="sm" onClick={retryRuntimeChanges} disabled={retryingRuntime || application.view?.busy || !runtimeResult.edictum_sessions.some((item) => !item.ok)}>
              <RefreshCw className={`mr-2 h-4 w-4 ${retryingRuntime ? 'animate-spin' : ''}`} />
              重试未同步会话
            </Button>
          </div>
          <div className="mt-4 max-h-72 space-y-3 overflow-y-auto custom-scrollbar fade-edges py-1.5 pr-1">
            {runtimeResult.edictum_sessions.map((session) => (
              <div
                key={`${session.platform_id}:${session.session_id}`}
                className="rounded-sm bg-glass p-3 text-sm"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-text-primary">{session.platform_id}:{session.session_id}</span>
                  <Badge variant={session.ok ? 'success' : 'warning'}>
                    {session.ok ? '已同步' : session.restart_required ? '需重启' : '存在漂移'}
                  </Badge>
                  {(session.drift || 0) > 0 && <Badge variant="warning">漂移 {session.drift}</Badge>}
                </div>
                {session.error && <p className="mt-2 text-error">{session.error}</p>}
                {(session.plugins || []).map((plugin) => (
                  <div key={plugin.plugin} className="mt-2 text-text-secondary">
                    <span className="font-mono">{plugin.plugin}</span>
                    <span className="mx-2">·</span>
                    <span>{plugin.action || '同步'} / {plugin.status}</span>
                    {plugin.error && <span className="ml-2 text-error">{plugin.error}</span>}
                  </div>
                ))}
              </div>
            ))}
          </div>
        </Card>
      )}

      <FormModal
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        title={editingName ? `编辑 Edictum 配置: ${editingName}` : '新建 Edictum 配置'}
        fields={fields}
        values={form}
        onChange={(key, value) => {
          if (key === 'edictum_type') {
            try {
              const params = writeEdictumParams(form, ['simple', 'async_simple'].includes(form.edictum_type));
              setForm((current) => ({ ...current, edictum_type: String(value), ...readEdictumParams(params, ['simple', 'async_simple'].includes(String(value))) }));
            } catch (error) {
              toast('error', error instanceof Error ? error.message : '会话参数无效');
            }
          } else setForm((current) => ({ ...current, [key]: value }));
        }}
        onSubmit={save}
        submitText={editingName ? '保存' : '创建'}
        loading={saving}
        statusContent={fullProgressInModal ? progressCard : undefined}
        size="lg"
      />

      <FormModal
        open={runtimeTargetName !== null}
        onClose={() => setRuntimeTargetName(null)}
        title={`选择运行平台: ${runtimeTargetName || ''}`}
        fields={[{
          key: 'platform_id',
          label: '目标平台',
          type: 'select',
          required: true,
          options: runtimePlatformOptions,
        }]}
        values={{ platform_id: runtimePlatformId }}
        onChange={(_key, value) => setRuntimePlatformId(String(value))}
        onSubmit={() => {
          if (!runtimeTargetName || !runtimePlatformId) return;
          const name = runtimeTargetName;
          const platformId = runtimePlatformId;
          setRuntimeTargetName(null);
          void createRuntime(name, platformId);
        }}
        submitText="创建并激活"
        loading={creatingName !== null}
      />

      <EdictumPluginManager
        open={pluginManagerName !== null}
        configName={pluginManagerName}
        availablePlugins={availablePlugins}
        configuredPlugins={pluginManagerName ? configs[pluginManagerName]?.plugins : undefined}
        saving={pluginSaving}
        progress={pluginSaving && application.view?.busy && application.view.snapshot
          ? '配置已保存, ' + applicationPhaseLabel(application.view.snapshot.instances.find((item) => item.status === 'running')?.phase || application.view.snapshot.stage.phase)
          : pluginProgress}
        statusContent={pluginProgressInModal ? progressCard : undefined}
        onClose={() => setPluginManagerName(null)}
        onSave={savePlugins}
      />
    </div>
  );
}
