import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ArrowUp,
  BookOpen,
  Brain,
  Cpu,
  Database,
  Folder,
  FolderOpen,
  HardDrive,
  Pencil,
  Plus,
  Puzzle,
  SlidersHorizontal,
  Trash2,
  type LucideIcon,
} from 'lucide-react';
import { useShallow } from 'zustand/react/shallow';
import {
  chatApi,
  type CapabilityKind,
  type ChatDefaults,
  type ChatPlugin,
  type DirEntry,
  type MemoryRecord,
  type ModelConfigItem,
} from '@/api/chat';
import { controlApi } from '@/api/control';
import { chatPluginFrontendApi } from '@/api/pluginFrontend';
import { ragApi } from '@/api/rag';
import type { GlobalPluginConfig, PluginFrontendPluginItem, PluginRuntimeResult } from '@/api/types';
import { LLMConfigModal } from '@/components/common/LLMConfigModal';
import { PluginCapabilities } from '@/components/common/PluginCapabilities';
import { PluginConfigFields, type ConfigOption, type ModelOptions } from '@/components/common/PluginConfigFields';
import { PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import { NumericInput } from '@/components/kit/Field';
import { Button } from '@/components/ui/Button';
import { Modal } from '@/components/ui/Modal';
import { toast } from '@/components/ui/Toast';
import { Toggle } from '@/components/ui/Toggle';
import { PluginRuntimeStatus } from '@/pages/Plugins/GlobalPluginSettings';
import { pluginError } from '@/pages/Plugins/InstallPluginModal';
import { useBackendStore } from '@/stores/useBackendStore';
import { cn } from '@/utils/cn';
import { isImeComposing } from '@/utils/overlayStack';
import { ApprovalSettings } from './ApprovalSettings';
import { Select } from './Select';
import type { ChatSettings } from './types';
import type { ApprovalControl } from './useApprovalMode';

// 目录选择对话框 (浏览服务器文件系统, 只列目录; Windows 空路径为盘符视图)
function DirectoryPicker({
  open,
  initialPath,
  onClose,
  onSelect,
}: {
  open: boolean;
  initialPath: string;    // 打开时的初始定位 ('' = 根视图)
  onClose: () => void;
  onSelect: (path: string) => void;
}) {
  const [current, setCurrent] = useState('');
  const [location, setLocation] = useState('');
  const generation = useRef(0);
  const [parent, setParent] = useState<string | null>(null);
  const [dirs, setDirs] = useState<DirEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async (path: string) => {
    const version = ++generation.current;
    setLoading(true);
    setError('');
    try {
      const resp = await chatApi.browseDirs(path);
      if (version !== generation.current) return;
      setCurrent(resp.path);
      setLocation(resp.path);
      setParent(resp.parent);
      setDirs(resp.dirs);
    } catch (err) {
      if (version === generation.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (version === generation.current) setLoading(false);
    }
  }, []);

  const invalidate = useCallback(() => {
    generation.current += 1;
  }, []);

  useEffect(() => {
    if (open) void load(initialPath.trim());
    return invalidate;
  }, [open, initialPath, load, invalidate]);

  // 根视图 (盘符页) 无具体路径可选
  const canSelect = current !== '' && !loading && !error && location.trim() === current;

  return (
    <Modal open={open} onClose={onClose} title="选择工作区目录" size="md">
      <div className="space-y-3">
        <div className="flex items-center gap-2">
          <button
            type="button"
            title="上一级"
            aria-label="上一级"
            disabled={parent === null || loading}
            onClick={() => parent !== null && void load(parent)}
            className="ctl ctl-ghost ctl-icon ctl-sm flex-none"
          >
            <ArrowUp className="h-4 w-4" />
          </button>
          <input
            aria-label="目录路径"
            className="field min-w-0 flex-1"
            value={location}
            onChange={(event) => setLocation(event.target.value)}
            onKeyDown={(event) => { if (!isImeComposing(event) && event.key === 'Enter') { event.preventDefault(); void load(location.trim()); } }}
            placeholder="选择磁盘或输入服务器目录路径"
          />
          <Button variant="ghost" size="sm" disabled={loading} onClick={() => void load(location.trim())}>前往</Button>
        </div>
        {error && <p role="alert" className="rounded-lg border border-[rgb(var(--rgb-red)/0.3)] bg-[rgb(var(--rgb-red)/0.1)] px-3 py-2 text-sm text-red">{error}</p>}
        <div className="overflow-hidden rounded-xl border border-line">
          <div className="scroll fade-edges fade-edges-sm max-h-72 space-y-0.5 px-1 py-2">
          {loading ? (
            <p className="px-2 py-2 text-sm text-fg-3">加载中...</p>
          ) : dirs.length === 0 ? (
            <p className="px-2 py-2 text-sm text-fg-3">无子目录</p>
          ) : (
            dirs.map((d) => (
              <button
                key={d.path}
                onClick={() => void load(d.path)}
                className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-glass-hover"
              >
                {current === '' ? (
                  <HardDrive className="h-4 w-4 flex-none text-accent" />
                ) : (
                  <Folder className="h-4 w-4 flex-none text-accent" />
                )}
                <span className="truncate text-[13px] text-fg">{d.name}</span>
              </button>
            ))
          )}
          </div>
        </div>
        <div className="flex justify-end gap-2 pt-1">
          <Button variant="ghost" onClick={onClose}>取消</Button>
          <Button variant="primary" disabled={!canSelect} onClick={() => { onSelect(current); onClose(); }}>
            选择此目录
          </Button>
        </div>
      </div>
    </Modal>
  );
}

// 新建项目对话框 (名称 + 工作区路径, 后端校验路径存在且是目录; 支持浏览选择目录)
export function ProjectDialog({
  open,
  onClose,
  onCreate,
}: {
  open: boolean;
  onClose: () => void;
  onCreate: (name: string, rootPath: string) => Promise<void>;
}) {
  const [name, setName] = useState('');
  const [rootPath, setRootPath] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  // 目录选择器开关
  const [pickerOpen, setPickerOpen] = useState(false);

  useEffect(() => {
    if (open) {
      setName('');
      setRootPath('');
      setError('');
    }
  }, [open]);

  // 浏览选择回填: 名称为空时顺手用目录名填入
  const handlePick = (p: string) => {
    setRootPath(p);
    if (!name.trim()) {
      const base = p.replace(/[\\/]+$/, '').split(/[\\/]/).pop() ?? '';
      if (base) setName(base);
    }
  };

  const handleSubmit = async () => {
    if (!name.trim() || !rootPath.trim()) return;
    setSaving(true);
    setError('');
    try {
      await onCreate(name.trim(), rootPath.trim());
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="新建项目" size="sm">
      <div className="space-y-3">
        <p className="text-[13px] leading-5 text-fg-3">
          项目绑定一个工作区文件夹, 项目下的对话可读写该文件夹, 并拥有独立的项目记忆层
        </p>
        {error && <p role="alert" className="rounded-lg border border-[rgb(var(--rgb-red)/0.3)] bg-[rgb(var(--rgb-red)/0.1)] px-3 py-2 text-sm text-red">{error}</p>}
        <input
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="项目名称"
          aria-label="项目名称"
          className="field"
        />
        <div className="flex gap-2">
          <input
            type="text"
            value={rootPath}
            onChange={(e) => setRootPath(e.target.value)}
            placeholder="工作区文件夹绝对路径, 如 F:\work\my-project"
            aria-label="工作区文件夹路径"
            className="field min-w-0 flex-1"
          />
          <button
            type="button"
            title="浏览服务器目录"
            aria-label="浏览服务器目录"
            onClick={() => setPickerOpen(true)}
            className="ctl ctl-ghost ctl-icon flex-none"
          >
            <FolderOpen className="h-4 w-4" />
          </button>
        </div>
        <div className="flex justify-end gap-2 pt-1">
          <Button variant="ghost" onClick={onClose}>取消</Button>
          <Button
            variant="primary"
            onClick={() => void handleSubmit()}
            disabled={saving || !name.trim() || !rootPath.trim()}
          >
            {saving ? '创建中...' : '创建'}
          </Button>
        </div>
      </div>
      <DirectoryPicker
        open={pickerOpen}
        initialPath={rootPath}
        onClose={() => setPickerOpen(false)}
        onSelect={handlePick}
      />
    </Modal>
  );
}

// 聊天设置弹窗分类
type ChatSettingsCategory = 'chat' | 'models' | 'plugins' | 'data';

const CHAT_SETTINGS_CATEGORIES: { key: ChatSettingsCategory; label: string; icon: LucideIcon }[] = [
  { key: 'chat', label: '对话', icon: SlidersHorizontal },
  { key: 'models', label: '模型管理', icon: Cpu },
  { key: 'plugins', label: '插件', icon: Puzzle },
  { key: 'data', label: '数据管理', icon: Database },
];

// 聊天设置弹窗: 左侧分类导航 + 右侧分类内容
export function ChatSettingsModal({
  defaults,
  defaultSaving,
  onDefaultModel,
  modelDisabled,
  canEditSystemPrompt,
  approval,
  open,
  onClose,
  settings,
  modelOptions,
  thinkingOptions,
  onChange,
  plugins,
  onTogglePlugin,
  onViewCapabilities,
  onViewConfig,
  onOpenMemory,
  onOpenRag,
  onOpenHistory,
  modelsDetail,
  onAddModel,
  onEditModel,
  onDeleteModel,
  conversationId,
  pluginConfigRevision,
  onPluginActionCompleted,
}: {
  defaults: ChatDefaults | null;
  defaultSaving: boolean;
  onDefaultModel: (model: string) => void;
  modelDisabled: boolean;
  canEditSystemPrompt: boolean;
  approval: ApprovalControl;
  open: boolean;
  onClose: () => void;
  settings: ChatSettings;
  modelOptions: { value: string; label: string }[];
  thinkingOptions: { value: string; label: string }[];
  onChange: <K extends keyof ChatSettings>(key: K, value: ChatSettings[K]) => void;
  plugins: ChatPlugin[];
  onTogglePlugin: (name: string, enabled: boolean) => void;
  onViewCapabilities: (name: string) => void;
  onViewConfig: (name: string) => void;
  onOpenMemory: () => void;
  onOpenRag: () => void;
  onOpenHistory: () => void;
  modelsDetail: Record<string, ModelConfigItem>;
  onAddModel: () => void;
  onEditModel: (name: string) => void;
  onDeleteModel: (name: string) => void;
  conversationId: string;
  pluginConfigRevision: number;
  onPluginActionCompleted: () => void;
}) {
  const [category, setCategory] = useState<ChatSettingsCategory>('chat');
  const [settingSlotItems, setSettingSlotItems] = useState<PluginFrontendPluginItem[]>([]);

  // 每次打开重置到第一个分类
  useEffect(() => {
    if (open) setCategory('chat');
  }, [open]);

  // 弹窗打开或插件配置变化时刷新 chat-setting 扩展视图
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void chatPluginFrontendApi
      .getSlot('chat-setting', { conversation: conversationId, model: settings.model }, controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setSettingSlotItems(res.items || []);
      })
      .catch((error) => {
        if (!controller.signal.aborted) console.error('[Chat] 读取设置挂载点失败:', error);
      });
    return () => controller.abort();
  }, [open, conversationId, settings.model, plugins, pluginConfigRevision]);

  const handleSettingPluginAction = async (pluginName: string, action: string, params: Record<string, unknown>) => {
    try {
      const res = await chatPluginFrontendApi.invokeAction(pluginName, {
        action,
        params,
        slot: 'chat-setting',
        conversation: conversationId,
        model: settings.model,
      });
      setSettingSlotItems((prev) =>
        prev.map((item) => (item.plugin === pluginName ? { ...item, data: res.data, error: res.data_error } : item)),
      );
      if (res.message) toast('success', res.message);
      onPluginActionCompleted();
    } catch (err) {
      toast('error', `执行插件操作失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="对话设置" size="3xl"
      footer={<Button variant="primary" onClick={onClose}>完成</Button>}>
      <div className="flex h-[62vh] min-h-[420px] flex-col gap-3 sm:flex-row sm:gap-4">
        {/* 左侧分类导航 */}
        <nav className="grid flex-none grid-cols-2 gap-1 border-b border-line pb-2 sm:flex sm:w-44 sm:flex-col sm:border-b-0 sm:border-r sm:pb-0 sm:pr-3">
          {CHAT_SETTINGS_CATEGORIES.map((item) => (
            <button
              key={item.key}
              type="button"
              onClick={() => setCategory(item.key)}
              className={cn(
                'flex min-w-0 items-center gap-2 rounded-[10px] px-3 py-2 text-left text-[13px] transition-colors sm:w-full sm:text-sm',
                category === item.key
                  ? 'bg-[rgb(var(--rgb-accent)/0.14)] font-medium text-accent'
                  : 'text-fg-2 hover:bg-glass-hover hover:text-fg',
              )}
            >
              <item.icon className="h-4 w-4 flex-none" />
              <span className="truncate">{item.label}</span>
            </button>
          ))}
        </nav>

        {/* 右侧分类内容: 负边距与等量内边距留出卡片悬停阴影, 布局位置不变 */}
        <div className="scroll -my-3 -mr-5 min-h-0 min-w-0 flex-1 py-3 pr-5 sm:-ml-3 sm:pl-4">
          <div key={category} className="animate-tab-in space-y-5">
            {category === 'chat' && (
              <>
                <ApprovalSettings approval={approval} />
                {/* 模型 */}
                <div className="space-y-1.5">
                  <label className="block text-sm font-medium text-fg">当前会话模型</label>
                  <Select
                    disabled={modelDisabled}
                    value={settings.model}
                    onChange={(e) => onChange('model', e.target.value)}
                    options={modelOptions}
                  />
                  <p className="text-xs text-fg-3">模型配置的新增与编辑见「模型管理」页</p>
                </div>

                <div className="space-y-1.5">
                  <label className="block text-sm font-medium text-fg">整体默认模型</label>
                  <Select value={defaults?.default_model ?? 'default'} disabled={!defaults || defaultSaving}
                    onChange={(event) => onDefaultModel(event.target.value)}
                    options={defaults && !modelOptions.some((option) => option.value === defaults.default_model)
                      ? [{ value: defaults.default_model, label: `${defaults.default_model} (不可用, 请重选)` }, ...modelOptions] : modelOptions} />
                  <p className="text-xs text-fg-3">{defaultSaving ? '正在保存…' : '仅影响之后创建的会话, 已有会话和草稿保持自己的选择'}</p>
                </div>

                {/* 思考强度 */}
                <div className="flex items-center justify-between gap-4">
                  <div>
                    <div className="text-sm font-medium text-fg">思考强度</div>
                    <div className="mt-0.5 text-xs text-fg-3">控制模型推理深度(需模型支持)</div>
                  </div>
                  <div className="w-28 flex-none">
                    <Select
                      value={settings.think}
                      onChange={(e) => onChange('think', e.target.value)}
                      options={thinkingOptions}
                    />
                  </div>
                </div>

                <label className="flex items-center justify-between gap-4">
                  <div>
                    <div className="text-sm font-medium text-fg">使用内置 Agent 提示</div>
                    <div className="text-xs text-fg-3">补充工具调用与结果核实的通用规则, 可与自定义提示同时使用</div>
                  </div>
                  <span className="relative inline-flex h-6 w-11 flex-none items-center">
                    <input
                      type="checkbox"
                      className="peer absolute inset-0 z-10 m-0 cursor-pointer opacity-0"
                      checked={settings.defaultAgentPromptEnabled}
                      onChange={(e) => onChange('defaultAgentPromptEnabled', e.target.checked)}
                    />
                    <span className="absolute inset-0 rounded-full border border-[var(--glass-border-strong)] bg-glass-hover transition-colors duration-300 peer-checked:border-[rgb(var(--rgb-accent))] peer-checked:bg-[rgb(var(--rgb-accent))]" />
                    <span className="pointer-events-none absolute left-1 h-4 w-4 rounded-full bg-fg-3 shadow-sm transition-all duration-300 [transition-timing-function:var(--ease-spring)] peer-checked:translate-x-5 peer-checked:bg-white" />
                  </span>
                </label>

                <label className="flex items-center justify-between gap-4">
                  <div>
                    <div className="text-sm font-medium text-fg">命令写入上下文</div>
                    <div className="text-xs text-fg-3">让 AI 在后续对话中看到已执行的命令及回复, 不会额外调用模型</div>
                  </div>
                  <span className="relative inline-flex h-6 w-11 flex-none items-center">
                    <input
                      type="checkbox"
                      className="peer absolute inset-0 z-10 m-0 cursor-pointer opacity-0"
                      checked={settings.commandHistoryEnabled}
                      onChange={(e) => onChange('commandHistoryEnabled', e.target.checked)}
                    />
                    <span className="absolute inset-0 rounded-full border border-[var(--glass-border-strong)] bg-glass-hover transition-colors duration-300 peer-checked:border-[rgb(var(--rgb-accent))] peer-checked:bg-[rgb(var(--rgb-accent))]" />
                    <span className="pointer-events-none absolute left-1 h-4 w-4 rounded-full bg-fg-3 shadow-sm transition-all duration-300 [transition-timing-function:var(--ease-spring)] peer-checked:translate-x-5 peer-checked:bg-white" />
                  </span>
                </label>

                <div className="flex items-center justify-between gap-4">
                  <div>
                    <div className="text-sm font-medium text-fg">最大工具迭代</div>
                    <div className="text-xs text-fg-3">单轮对话中主 Agent 的工具调用轮数上限，填 0 或留空均为无限制</div>
                  </div>
                  <NumericInput
                    allowEmpty
                    min={0}
                    step={1}
                    placeholder="默认"
                    aria-label="最大工具迭代"
                    value={settings.maxIterations ?? ''}
                    onValueChange={(next) => {
                      if (next === undefined) { onChange('maxIterations', undefined); return; }
                      if (!Number.isInteger(next) || next < 0) return;
                      onChange('maxIterations', next);
                    }}
                    className="!h-8 w-20 flex-none text-right"
                  />
                </div>

                {/* 温度 */}
                <div>
                  <div className="mb-2 flex items-center justify-between gap-3">
                    <label htmlFor="chat-temperature" className="text-sm font-medium text-fg">温度</label>
                    <div className="flex items-center gap-2">
                      {settings.temperature !== null && (
                        <button type="button" className="text-xs text-fg-3 hover:text-accent" onClick={() => onChange('temperature', null)}>
                          恢复跟随
                        </button>
                      )}
                      <span className="num text-sm font-medium text-accent">
                        {settings.temperature !== null ? settings.temperature.toFixed(2)
                          : settings.requestTemperature == null ? '跟随模型' : `跟随模型 (${settings.requestTemperature.toFixed(2)})`}
                      </span>
                    </div>
                  </div>
                  <input
                    id="chat-temperature"
                    type="range"
                    min={0}
                    max={2}
                    step={0.05}
                    value={settings.temperature ?? settings.requestTemperature ?? 1}
                    onChange={(e) => onChange('temperature', Number(e.target.value))}
                    className="h-1.5 w-full cursor-pointer appearance-none rounded-full bg-[var(--glass-border-strong)] accent-[rgb(var(--rgb-accent))]"
                  />
                  <div className="mt-1 flex justify-between text-xs text-fg-3">
                    <span>严谨 0</span>
                    <span>平衡 1</span>
                    <span>发散 2</span>
                  </div>
                </div>

                {/* 系统提示词 */}
                <div className="space-y-1.5">
                  <label className="block text-sm font-medium text-fg">系统提示词</label>
                  <textarea
                    value={canEditSystemPrompt ? settings.systemPrompt : ''}
                    disabled={!canEditSystemPrompt}
                    onChange={(e) => onChange('systemPrompt', e.target.value)}
                    placeholder={canEditSystemPrompt ? '为当前新对话设置系统级指令, 留空使用默认' : '已有会话的系统提示词在创建时固定, 新建对话后可重新设置'}
                    rows={4}
                    className="field w-full resize-y disabled:opacity-60"
                  />
                  {!canEditSystemPrompt && (
                    <p className="text-xs text-fg-3">系统提示词仅在新建对话发送首条消息前可修改。</p>
                  )}
                </div>

                {settingSlotItems.length > 0 && (
                  <div className="space-y-3 border-t border-line pt-4">
                    <label className="block text-sm font-medium text-fg">插件状态与快捷调节</label>
                    <PluginFrontendSlot
                      items={settingSlotItems}
                      compact
                      onInvokeAction={handleSettingPluginAction}
                    />
                  </div>
                )}
              </>
            )}

            {category === 'models' && (
              <div>
                <div className="mb-2 flex items-center justify-between">
                  <label className="text-sm font-medium text-fg">模型配置</label>
                  <button
                    type="button"
                    onClick={onAddModel}
                    className="inline-flex items-center gap-1 text-xs text-accent hover:underline"
                  >
                    <Plus className="h-3 w-3" /> 新增模型
                  </button>
                </div>
                {Object.keys(modelsDetail).length === 0 ? (
                  <p className="text-xs text-fg-3">暂无模型配置</p>
                ) : (
                  <div className="mt-2 space-y-1.5">
                    {Object.entries(modelsDetail).map(([name, cfg]) => (
                      <div key={name} className="glass-card tile flex items-center justify-between gap-2 rounded-xl px-3 py-2 text-xs">
                        <div className="min-w-0 flex-1">
                          <span className="font-medium text-fg">{name}</span>
                          {cfg.model && <span className="ml-2 truncate text-fg-3">{cfg.model}</span>}
                        </div>
                        <div className="flex flex-none items-center gap-1">
                          <button
                            type="button"
                            onClick={() => onEditModel(name)}
                            className="rounded-md p-1 text-fg-3 transition-colors hover:bg-glass-hover hover:text-accent"
                            title="编辑"
                            aria-label={`编辑模型 ${name}`}
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => onDeleteModel(name)}
                            className="rounded-md p-1 text-fg-3 transition-colors hover:bg-glass-hover hover:text-red"
                            title="删除"
                            aria-label={`删除模型 ${name}`}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {category === 'plugins' && (() => {
              const availablePlugins = plugins.filter((p) => p.availability?.allowed !== false);
              const unavailablePlugins = plugins.filter((p) => p.availability?.allowed === false);
              const renderPluginItem = (p: (typeof plugins)[number], unavailable = false) => {
                const capCount = Object.values(p.capabilities).reduce((n, list) => n + list.length, 0);
                return (
                  <div
                    key={p.name}
                    className={cn(
                      'tile flex items-center justify-between gap-3 rounded-xl px-3 py-2.5',
                      unavailable && 'opacity-75 transition-opacity hover:opacity-100',
                    )}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <Puzzle className="h-4 w-4 flex-none text-accent" />
                        <span className="truncate text-[13px] font-medium text-fg">{p.name}</span>
                        <span className="flex-none text-xs text-fg-4">v{p.version}</span>
                      </div>
                      <p className="mt-1 line-clamp-2 text-xs text-fg-3">{p.description}</p>
                      {p.availability?.allowed === false && (
                        <p className="mt-1 text-xs text-orange">{p.availability.message}</p>
                      )}
                      <div className="mt-1.5 flex items-center gap-2">
                        <button
                          type="button"
                          onClick={() => onViewCapabilities(p.name)}
                          className="inline-flex items-center gap-1 text-xs text-accent hover:underline"
                        >
                          查看全部能力 ({capCount})
                        </button>
                        <button
                          type="button"
                          onClick={() => onViewConfig(p.name)}
                          className="inline-flex items-center gap-1 text-xs text-accent hover:underline"
                        >
                          配置
                        </button>
                      </div>
                    </div>
                    <Toggle
                      checked={p.enabled}
                      disabled={p.availability?.allowed === false && !p.enabled}
                      onChange={(v) => onTogglePlugin(p.name, v)}
                      title={p.enabled ? '停用插件' : '启用插件'}
                    />
                  </div>
                );
              };

              return (
                <div>
                  <label className="mb-2 block text-sm font-medium text-fg">插件</label>
                  {plugins.length === 0 ? (
                    <p className="text-xs text-fg-3">暂无可用插件</p>
                  ) : (
                    <div className="space-y-3">
                      {availablePlugins.length > 0 && (
                        <div className="space-y-2">
                          {availablePlugins.map((p) => renderPluginItem(p))}
                        </div>
                      )}
                      {unavailablePlugins.length > 0 && (
                        <div className="space-y-2">
                          <div className="flex items-center gap-2 pt-1 text-[11px] font-medium text-fg-4">
                            <span>当前会话不可用 ({unavailablePlugins.length})</span>
                            <span className="h-px flex-1 bg-line" />
                          </div>
                          {unavailablePlugins.map((p) => renderPluginItem(p, true))}
                        </div>
                      )}
                    </div>
                  )}
                  <p className="mt-1.5 text-xs text-fg-3">启用后对新会话生效, 能力来自插件 meta.yaml 声明</p>
                </div>
              );
            })()}

            {category === 'data' && (
              <>
                <div>
                  <label className="mb-2 block text-sm font-medium text-fg">RAG 知识库</label>
                  <button type="button" onClick={onOpenRag} className="tile tint-teal w-full rounded-xl px-3 py-2.5 text-left">
                    <div className="flex items-center gap-2">
                      <BookOpen className="h-4 w-4 flex-none text-teal" />
                      <span className="text-sm font-medium text-fg">管理知识库</span>
                    </div>
                    <p className="mt-1 text-xs text-fg-3">知识库创建、文档导入与检索测试</p>
                  </button>
                </div>

                <div>
                  <label className="mb-2 block text-sm font-medium text-fg">长期记忆</label>
                  <button type="button" onClick={onOpenMemory} className="tile tint-purple w-full rounded-xl px-3 py-2.5 text-left">
                    <div className="flex items-center gap-2">
                      <Brain className="h-4 w-4 flex-none text-purple" />
                      <span className="text-sm font-medium text-fg">管理记忆</span>
                    </div>
                    <p className="mt-1 text-xs text-fg-3">查看 / 添加 / 删除长期记忆条目</p>
                  </button>
                </div>

                <div>
                  <label className="mb-2 block text-sm font-medium text-fg">会话历史</label>
                  <button type="button" onClick={onOpenHistory} className="tile tint-accent w-full rounded-xl px-3 py-2.5 text-left">
                    <div className="flex items-center gap-2">
                      <HardDrive className="h-4 w-4 flex-none text-accent" />
                      <span className="text-sm font-medium text-fg">管理历史与回收站</span>
                    </div>
                    <p className="mt-1 text-xs text-fg-3">搜索、批量清理、恢复或永久删除 Chat 会话</p>
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      </div>
    </Modal>
  );
}

// 插件能力弹窗: 分类列出全部能力, 每项独立启停 (双层模型: 能力生效 = 插件启用 ∧ 独立启用)
export function PluginCapabilitiesModal({
  plugin,
  onClose,
  onToggleCapability,
}: {
  plugin: ChatPlugin | null;
  onClose: () => void;
  onToggleCapability: (pluginName: string, kind: CapabilityKind, capName: string, enabled: boolean) => void;
}) {
  if (!plugin) return null;
  const descriptions = Object.fromEntries(Object.entries(plugin.capabilities).map(([kind, items]) => [kind, Object.fromEntries(items.map((item) => [item.name, item.description]))]));
  const values = Object.fromEntries(Object.entries(plugin.capabilities).map(([kind, items]) => [kind, Object.fromEntries(items.map((item) => [item.name, item.requested_enabled ?? item.enabled]))]));

  return (
    <Modal open={plugin !== null} onClose={onClose} title={`${plugin.name} 能力`} size="md"
      footer={<Button variant="primary" onClick={onClose}>完成</Button>}>
      <div className="space-y-5">
        {/* 插件概要 */}
        <div className="flex items-center gap-2 text-xs text-fg-3">
          <span className="num">v{plugin.version}</span>
          <span>·</span>
          <span className={plugin.enabled ? 'text-green' : 'text-fg-3'}>
            {plugin.enabled ? '插件已启用' : '插件已停用 (能力不生效)'}
          </span>
        </div>

        <Link className="text-sm text-accent hover:underline" target="_blank" rel="noopener noreferrer" to={`/plugins/${encodeURIComponent(plugin.name)}`}>打开插件详情</Link>
        <PluginCapabilities capabilities={descriptions} values={values} active={plugin.enabled} effective={plugin.capabilities}
          onChange={(kind, name, enabled) => onToggleCapability(plugin.name, kind as CapabilityKind, name, enabled)} />
      </div>
    </Modal>
  );
}

// 插件配置弹窗: 按 config_schema 渲染表单, 保存到后端
export function PluginConfigModal({
  pluginName,
  onSessionConfig,
  onClose,
  onSaved,
}: {
  pluginName: string | null;
  onSessionConfig?: () => void;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [data, setData] = useState<GlobalPluginConfig | null>(null);
  const [runtime, setRuntime] = useState<PluginRuntimeResult[]>([]);
  const [form, setForm] = useState<Record<string, unknown>>({});
  const [knowledgeBases, setKnowledgeBases] = useState<ConfigOption[]>([]);
  const [modelOptions, setModelOptions] = useState<ModelOptions>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  // 加载配置
  useEffect(() => {
    if (!pluginName) { setData(null); return; }
    let cancelled = false;
    setData(null); setForm({}); setRuntime([]); setError('');
    (async () => {
      try {
        const [resp, options] = await Promise.all([controlApi.getGlobalPluginConfig(pluginName), controlApi.pluginModelOptions()]);
        if (!cancelled) setModelOptions(options.options);
        if (Object.values(resp.schema).some((field) => field.type.startsWith('knowledge_base'))) {
          const libraries = await ragApi.list({ platformId: 'local', via: 'control' });
          if (!cancelled) setKnowledgeBases(libraries.knowledge_bases.filter((item) => item.scope === 'global').map((item) => ({ value: item.id, label: item.name, scope: item.scope })));
        }
        if (!cancelled) {
          setData(resp);
          setForm({ ...resp.overrides });
          setRuntime([]);
          setError('');
        }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      }
    })();
    return () => { cancelled = true; };
  }, [pluginName]);

  const activePluginRef = useRef(pluginName);
  activePluginRef.current = pluginName;

  if (!pluginName) return null;

  const schema = data?.schema ?? {};
  const keys = Object.keys(schema);

  const handleSave = async () => {
    if (!data || saving) return;
    const savingPlugin = pluginName;
    setSaving(true);
    setError('');
    try {
      const result = await controlApi.saveGlobalPluginConfig(savingPlugin, form, data.revision);
      if (activePluginRef.current !== savingPlugin) return;
      setData(result);
      setRuntime(result.runtime || []);
      onSaved();
      if (result.runtime?.some((item) => item.status === 'error')) setError('全局参数已保存，部分运行实例应用失败');
      else onClose();
    } catch (err) {
      if (activePluginRef.current === savingPlugin) setError(pluginError(err));
    } finally {
      if (activePluginRef.current === savingPlugin) setSaving(false);
    }
  };

  return (
    <Modal open={pluginName !== null} onClose={() => { if (!saving) onClose(); }} title={`${pluginName} 配置`} size="md">
      <div className="space-y-4">
        {error && <p role="alert" className="rounded-lg border border-[rgb(var(--rgb-red)/0.3)] bg-[rgb(var(--rgb-red)/0.1)] px-3 py-2 text-sm text-red">{error}</p>}
        {keys.length === 0 && !data && !error && <p className="text-sm text-fg-3">加载中...</p>}
        {keys.length === 0 && data && <p className="text-sm text-fg-3">该插件无可配置项</p>}
        {onSessionConfig && <Button variant="subtle" disabled={saving} onClick={onSessionConfig}>配置当前会话参数</Button>}
        <Link className="block text-sm text-accent hover:underline" target="_blank" rel="noopener noreferrer" to={`/plugins/${encodeURIComponent(pluginName)}?tab=config`}>打开全局参数管理</Link>
        <PluginConfigFields schema={schema} values={form} modelOptions={modelOptions} knowledgeBases={knowledgeBases} disabled={saving}
          onChange={(key, value) => setForm((prev) => ({ ...prev, [key]: value }))} />
        {runtime.length > 0 && <PluginRuntimeStatus results={runtime} busy={saving} onRetry={() => {
          setSaving(true);
          controlApi.reconcilePlugins({ plugin_name: pluginName }).then((result) => { setRuntime(result.runtime); setError(result.runtime.some((item) => item.status === 'error') ? '部分运行实例应用失败' : ''); })
            .catch((err) => setError(pluginError(err))).finally(() => setSaving(false));
        }} />}
        <div className="flex justify-end gap-2 border-t border-line pt-3">
          <Button variant="ghost" disabled={saving} onClick={onClose}>取消</Button>
          <Button variant="primary" onClick={handleSave} disabled={saving || !data}>
            {saving ? '保存中...' : '保存'}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

// 记忆管理面板: 列出 / 添加 / 删除记忆
export function MemoryPanel({
  open,
  onClose,
  conversationId,
}: {
  open: boolean;
  onClose: () => void;
  conversationId: string;
}) {
  const [memories, setMemories] = useState<MemoryRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  // 新增表单
  const [newTitle, setNewTitle] = useState('');
  const [newContent, setNewContent] = useState('');
  const [newTags, setNewTags] = useState('');
  const [newImportance, setNewImportance] = useState(1);
  const [adding, setAdding] = useState(false);
  const memoryScope = conversationId ? `session:${conversationId}` : '';

  const loadMemories = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      if (!memoryScope) {
        setMemories([]);
        return;
      }
      const result = await chatApi.listMemories(memoryScope);
      setMemories(result.memories);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [memoryScope]);

  useEffect(() => {
    if (open) loadMemories();
  }, [open, loadMemories]);

  const handleAdd = async () => {
    if (!newTitle.trim() || !newContent.trim()) return;
    setAdding(true);
    setError('');
    try {
      await chatApi.addMemory(newTitle.trim(), newContent.trim(), newTags.trim(), newImportance, memoryScope);
      setNewTitle('');
      setNewContent('');
      setNewTags('');
      setNewImportance(1);
      await loadMemories();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setAdding(false);
    }
  };

  const handleDelete = async (m: MemoryRecord) => {
    try {
      await chatApi.deleteMemory(m.id, m.scope);
      setMemories((prev) => prev.filter((x) => x.id !== m.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const layeredGroups = useMemo(() => {
    const byScope = new Map<string, MemoryRecord[]>();
    for (const m of memories) {
      const list = byScope.get(m.scope) ?? [];
      list.push(m);
      byScope.set(m.scope, list);
    }
    return [...byScope.keys()].map((scope) => ({ scope, memories: byScope.get(scope) ?? [] }));
  }, [memories]);

  return (
    <Modal open={open} onClose={onClose} title="长期记忆管理" size="lg"
      footer={<Button variant="primary" onClick={onClose}>完成</Button>}>
      <div className="space-y-4">
        {error && <p role="alert" className="rounded-lg border border-[rgb(var(--rgb-red)/0.3)] bg-[rgb(var(--rgb-red)/0.1)] px-3 py-2 text-sm text-red">{error}</p>}

        {/* 新增记忆 */}
        <div className="surface space-y-2 p-3">
          <div className="text-sm font-medium text-fg">添加记忆</div>
          <input
            type="text"
            value={newTitle}
            onChange={(e) => setNewTitle(e.target.value)}
            placeholder="标题"
            aria-label="记忆标题"
            className="field"
          />
          <textarea
            value={newContent}
            onChange={(e) => setNewContent(e.target.value)}
            placeholder="内容"
            aria-label="记忆内容"
            rows={3}
            className="field w-full resize-y"
          />
          <div className="flex flex-wrap gap-2">
            <input
              type="text"
              value={newTags}
              onChange={(e) => setNewTags(e.target.value)}
              placeholder="标签 (逗号分隔)"
              aria-label="记忆标签"
              className="field min-w-0 flex-1"
            />
            <div className="w-28 flex-none">
              <Select
                value={String(newImportance)}
                onChange={(e) => setNewImportance(Number(e.target.value))}
                options={[1, 2, 3, 4, 5].map((n) => ({ value: String(n), label: `权重 ${n}` }))}
              />
            </div>
            <span className="chip self-center">当前会话</span>
          </div>
          <div className="flex justify-end">
            <Button variant="primary" onClick={handleAdd} disabled={adding || !memoryScope || !newTitle.trim() || !newContent.trim()}>
              {adding ? '添加中...' : '添加'}
            </Button>
          </div>
        </div>

        {/* 记忆列表 (按层分组: 全局 / 各项目) */}
        {loading ? (
          <p className="text-sm text-fg-3">加载中...</p>
        ) : memories.length === 0 ? (
          <p className="text-sm text-fg-3">暂无记忆</p>
        ) : (
          <div className="scroll fade-edges fade-edges-sm max-h-80 space-y-3 py-1.5 pr-1">
            {layeredGroups.map((g) => (
              <div key={g.scope} className="space-y-2">
                <div className="flex items-center gap-1.5 text-xs text-fg-3">
                  <Brain className="h-3.5 w-3.5" />
                  <span>当前会话 · {g.memories.length} 条</span>
                </div>
                {g.memories.map((m) => (
                  <div key={m.id} className="tile tint-purple rounded-xl px-3 py-2.5">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <span className="text-sm font-medium text-fg">{m.title}</span>
                          <span className="text-xs text-fg-4">权重 {m.importance}</span>
                        </div>
                        <p className="mt-1 line-clamp-3 text-xs text-fg-2">{m.content}</p>
                        {m.tags.length > 0 && (
                          <div className="mt-1.5 flex flex-wrap gap-1">
                            {m.tags.map((t) => (
                              <span key={t} className="chip !h-5 !px-1.5 !text-[11px]">
                                {t}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() => handleDelete(m)}
                        className="mt-0.5 flex-none rounded-md p-1 text-fg-3 transition-colors hover:bg-glass-hover hover:text-red"
                        title="删除记忆"
                        aria-label="删除记忆"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            ))}
          </div>
        )}
      </div>
    </Modal>
  );
}

export function ModelEditModal({ modelName, modelsDetail, onClose, onSaved }: {
  modelName: string | null;
  modelsDetail: Record<string, ModelConfigItem>;
  onClose: () => void;
  onSaved: () => void;
}) {
  const { isRunning, reloadConfig } = useBackendStore(useShallow((state) => ({ isRunning: state.isRunning, reloadConfig: state.reloadConfig })));
  const handleSave = async (config: ModelConfigItem) => {
    if (modelName === null) return false;
    const result = modelName === '' ? await chatApi.addModel(config) : await chatApi.updateModel(modelName, config);
    if (!result.ok) {
      throw new Error(result.error || '保存失败');
    }
    const platformReloaded = !isRunning || await reloadConfig();
    const refreshed = result.refreshed_conversations ?? 0;
    const deferred = result.deferred_conversations ?? 0;
    const chatStatus = deferred > 0
      ? `Chat 已更新 ${refreshed} 个会话, ${deferred} 个将在本轮结束后更新`
      : `Chat 已更新 ${refreshed} 个会话`;
    toast(platformReloaded ? 'success' : 'warning', platformReloaded ? `${chatStatus}, 平台配置已热加载` : `${chatStatus}, 平台热加载失败`);
    onSaved();
    return true;
  };
  if (modelName === null) return null;
  return <LLMConfigModal key={modelName} modelName={modelName} initialConfig={modelsDetail[modelName]} onClose={onClose} onSave={handleSave} />;
}
