import { ApprovalSettings } from './ApprovalSettings';
import { useApprovalMode, type ApprovalControl } from './useApprovalMode';
import { useConfirm } from '@/hooks/useConfirm';
import { useConfigWatch } from '@/hooks/useConfigWatch';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { useConfigStore } from '@/stores/useConfigStore';
import { useChatActivityStore } from '@/stores/useChatActivityStore';
import { startVisiblePoll } from '@/utils/visiblePoll';
import { conversationBoundaryReached, restoreConversation, sidebarConversationVisible } from './conversations';
import { MediaAttachment } from './MediaAttachment';
import { useChatScroll } from './useChatScroll';
import { interpolateTemplate, PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import { chatPluginFrontendApi } from '@/api/pluginFrontend';
import { lazy, memo, Suspense, useCallback, useEffect, useMemo, useRef, useState, type WheelEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import type { PluginFrontendPluginItem, PluginFrontendSlotName } from '@/api/types';
import { Button } from '@/components/ui/Button';
import { Modal } from '@/components/ui/Modal';
import { Select } from './Select';
import { toast } from '@/components/ui/Toast';
import { cn } from '@/utils/cn';
import {
  getThinkingOptions,
} from '@/utils/constants';
import { createAnimationFrameLimiter, MAX_UI_FRAME_RATE } from '@/utils/frameLimiter';
import { useTheme } from '@/hooks/useTheme';
import {
  ChatRequestError,
  chatApi,
  subscribeChat,
  type Attachment,
  type ApprovalMode,
  type CapabilityKind,
  type ChatEvent,
  type ChatDefaults,
  type ChatPreloadSettings,
  type ChatPlugin,
  type ChatTurnVariant,
  type ChatTurn,
  type ConversationItem as ChatConversationItem,
  type ModelConfigItem,
  type ProjectItem,
  type ShellJobSummaryItem,
  type SubagentSummaryItem,
  type ToolCall,
  type TurnInputItem,
} from '@/api/chat';
import type { PendingUserInput } from './AskUserPanel';
import { ChatDock } from './ChatDock';
import { ChatRightSidebar, type HostSidebarPanel } from './ChatRightSidebar';
import { ChatSubagentsPanel } from './ChatSubagentsPanel';
import { ChatWorkspaceChangesPanel } from './ChatWorkspaceChangesPanel';
import { ChatComposer, type ChatComposerHandle } from './ChatComposer';
import {
  applyStreamingDeltas,
  enqueueStreamingDelta,
  type LocalMessageSegment,
  type StreamingDelta,
} from './streaming';
import { ChatHeader } from './ChatHeader';
import { ChatSidebar } from './ChatSidebar';
import { ChatMessageList, EmptyWelcome } from './MessageView';
import {
  attachmentCapabilityBlocked,
  bindingFailureProblem,
  bindingProblemFromAuthoritative,
  modelBindingProblem,
  resolveModelReadiness,
  type ModelBindingProblem,
} from './readiness';
import { TemperatureSync } from './temperature';
import type { ChatMessage, ChatSettings, Conversation, LocalResponseVariant } from './types';
import {
  Bot,
  Settings2,
  MessageSquare,
  Brain,
  Folder,
  HardDrive,
  Loader2,
} from 'lucide-react';

const LazyChatSettingsModal = lazy(() => import('./ChatModals').then((m) => ({ default: m.ChatSettingsModal })));
const LazyModelEditModal = lazy(() => import('./ChatModals').then((m) => ({ default: m.ModelEditModal })));
const LazyPluginCapabilitiesModal = lazy(() => import('./ChatModals').then((m) => ({ default: m.PluginCapabilitiesModal })));
const LazyPluginConfigModal = lazy(() => import('./ChatModals').then((m) => ({ default: m.PluginConfigModal })));
const LazyMemoryPanel = lazy(() => import('./ChatModals').then((m) => ({ default: m.MemoryPanel })));
const LazyProjectDialog = lazy(() => import('./ChatModals').then((m) => ({ default: m.ProjectDialog })));
const LazySessionPluginSettingsModal = lazy(() => import('@/components/common/SessionPluginSettingsModal').then((m) => ({ default: m.SessionPluginSettingsModal })));
const LazyChatHistoryManager = lazy(() => import('./ChatHistoryManager').then((m) => ({ default: m.ChatHistoryManager })));
const LazyRagManager = lazy(() => import('@/components/common/RagManager').then((m) => ({ default: m.RagManager })));

const DEFAULT_SETTINGS: ChatSettings = {
  model: 'default',
  think: 'default',
  temperature: null,
  requestTemperature: undefined,
  commandHistoryEnabled: false,
  defaultAgentPromptEnabled: false,
  maxIterations: undefined,
  systemPrompt: '',
};

const CHAT_THINK_STORAGE_KEY = 'satrap.chat.think';

function loadPersistedThink(): string {
  try {
    return window.localStorage.getItem(CHAT_THINK_STORAGE_KEY)?.trim() || DEFAULT_SETTINGS.think;
  } catch {
    return DEFAULT_SETTINGS.think;
  }
}

// 生成唯一 id (本地消息用)
const genId = () => `${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;

// 根据首条用户消息生成会话标题
const deriveTitle = (content: string) => {
  const text = content.trim().replace(/\s+/g, ' ');
  return text.length > 24 ? `${text.slice(0, 24)}…` : text || '新对话';
};

function convertSegments(variant: ChatTurnVariant): LocalMessageSegment[] | undefined {
  const errorText = variant.response_metadata?.error_text;
  const errorSegments: LocalMessageSegment[] = errorText ? [{ type: 'content', content: `\n\n[错误] ${errorText}` }] : [];
  if (variant.segments && variant.segments.length > 0) {
    return [...variant.segments.map((segment) => {
      if (segment.type === 'thinking') {
        return { type: 'thinking' as const, content: segment.content ?? '' };
      }
      if (segment.type === 'tool' && segment.tool) {
        return { type: 'tool' as const, tool: segment.tool };
      }
      return { type: 'content' as const, content: segment.content ?? '' };
    }), ...errorSegments];
  }
  const fallback: LocalMessageSegment[] = [];
  if (variant.thinking) fallback.push({ type: 'thinking', content: variant.thinking });
  for (const tool of variant.tool_calls ?? []) fallback.push({ type: 'tool', tool });
  if (variant.answer) fallback.push({ type: 'content', content: variant.answer });
  return [...fallback, ...errorSegments];
}

function variantAnswer(variant: ChatTurnVariant): string {
  const error = variant.response_metadata?.error_text;
  return variant.answer + (error ? `\n\n[错误] ${error}` : '');
}

function convertVariant(variant: ChatTurnVariant): LocalResponseVariant {
  return {
    variantIndex: variant.variant_index,
    content: variantAnswer(variant),
    thinking: variant.thinking ?? undefined,
    toolCalls: variant.tool_calls ?? [],
    segments: convertSegments(variant),
    contextStats: variant.context_stats,
    outputFiles: variant.output_files,
    responseMetadata: variant.response_metadata,
  };
}

/** 服务端消息替换同一轮次的本地消息时沿用原渲染键, 气泡原地更新而不是卸载重建 */
function keepRenderKeys(previous: ChatMessage[], next: ChatMessage[]): ChatMessage[] {
  const keys = new Map<string, string>();
  for (const message of previous) {
    if (message.turnIndex !== undefined) keys.set(`${message.turnIndex}:${message.role}`, message.renderKey ?? message.id);
  }
  return next.map((message) => {
    const key = message.turnIndex === undefined ? undefined : keys.get(`${message.turnIndex}:${message.role}`);
    return key && key !== message.id ? { ...message, renderKey: key } : message;
  });
}

function turnsToMessages(turns: ChatTurn[]): ChatMessage[] {
  const messages: ChatMessage[] = [];
  for (const turn of turns) {
    messages.push({
      id: `${turn.id}-u`,
      role: 'user',
      content: turn.user_input,
      timestamp: turn.created_at * 1000,
      attachments: turn.attachments ?? undefined,
      turnIndex: turn.turn_index,
      turnId: turn.id,
      turnSource: turn.turn_source,
      worktreeId: turn.worktree_id ?? null,
      turnInputs: turn.turn_inputs,
    });
    const currentVariant: ChatTurnVariant = {
      response_metadata: turn.response_metadata,
      variant_index: turn.active_variant ?? 0,
      thinking: turn.thinking,
      answer: turn.answer,
      segments: turn.segments,
      created_at: turn.created_at,
      tool_calls: turn.tool_calls,
      context_stats: turn.context_stats,
      output_files: turn.output_files,
    };
    const segments = convertSegments(currentVariant);
    messages.push({
      id: `${turn.id}-a`,
      responseMetadata: turn.response_metadata,
      role: 'assistant',
      streaming: turn.generating ?? false,
      content: turn.interrupted ? (turn.answer || '[生成已中断]') : variantAnswer(currentVariant),
      thinking: turn.thinking ?? undefined,
      toolCalls: turn.tool_calls,
      timestamp: turn.created_at * 1000,
      turnIndex: turn.turn_index,
      segments,
      activeVariant: turn.active_variant ?? 0,
      variantCount: turn.variant_count ?? 1,
      variantIndices: turn.variant_indices,
      variants: (turn.variants?.length ? turn.variants : [currentVariant]).map(convertVariant),
      outputFiles: turn.output_files,
      contextStats: turn.context_stats,
    });
  }
  return messages;
}

export function Chat() {
  const confirm = useConfirm();
  const [listOpen, setListOpen] = useState(true);
  const [mobileList, setMobileList] = useState(false);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeId, setActiveId] = useState<string>('');
  const [search, setSearch] = useState('');
  const [generating, setGenerating] = useState(false);
  const [pendingUserInputs, setPendingUserInputs] = useState<Record<string, PendingUserInput[]>>({});
  const [pendingUserAnswers, setPendingUserAnswers] = useState<Record<string, string>>({});
  const [answeringRequestId, setAnsweringRequestId] = useState<string | null>(null);
  // 聊天设置与设置弹窗 / 折叠面板
  const [settings, setSettings] = useState<ChatSettings>(() => ({
    ...DEFAULT_SETTINGS,
    think: loadPersistedThink(),
  }));
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [defaults, setDefaults] = useState<ChatDefaults | null>(null);
  const [defaultsLoaded, setDefaultsLoaded] = useState(false);
  const [defaultSaving, setDefaultSaving] = useState(false);
  const [bindingPending, setBindingPending] = useState<Set<string>>(() => new Set());
  const [bindingProblem, setBindingProblem] = useState<ModelBindingProblem | null>(null);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const [draftApprovalMode, setDraftApprovalMode] = useState<ApprovalMode>('user');
  // 后端连接状态
  const [backendOk, setBackendOk] = useState<boolean | null>(null);
  const backendUnavailable = backendOk === false;
  // 可选模型列表(来自聊天服务)
  const [models, setModels] = useState<string[]>([]);
  const [modelsLoaded, setModelsLoaded] = useState(false);
  // 插件列表(来自聊天服务)
  const [plugins, setPlugins] = useState<ChatPlugin[]>([]);
  const [pluginsLoaded, setPluginsLoaded] = useState(false);
  // 插件配置保存后递增, 用于主动刷新空的预加载会话
  const [pluginConfigRevision, setPluginConfigRevision] = useState(0);
  // 插件声明式 chat-bar / chat-dock / chat-sidebar 渲染项
  const [chatBarItems, setChatBarItems] = useState<PluginFrontendPluginItem[]>([]);
  const [chatDockItems, setChatDockItems] = useState<PluginFrontendPluginItem[]>([]);
  const [chatSidebarItems, setChatSidebarItems] = useState<PluginFrontendPluginItem[]>([]);
  const [rightSidebarOpen, setRightSidebarOpen] = useState(false);
  const [activeSidebarPlugin, setActiveSidebarPlugin] = useState<string | null>(null);
  const [subagentSummary, setSubagentSummary] = useState<{
    agents: SubagentSummaryItem[];
    shellJobs: ShellJobSummaryItem[];
    loading: boolean;
  }>({ agents: [], shellJobs: [], loading: false });
  const [selectedSubagentId, setSelectedSubagentId] = useState<string | null>(null);
  const [workspaceMode, setWorkspaceMode] = useState<'shared' | 'worktree'>('shared');
  const workspaceModeRef = useRef<'shared' | 'worktree'>('shared');
  workspaceModeRef.current = workspaceMode;
  const [elapsedLabel, setElapsedLabel] = useState('');
  const turnStartedAtRef = useRef<number | null>(null);
  const refreshChatBarRef = useRef<() => void>(() => {});
  const refreshSubagentsRef = useRef<() => void>(() => {});
  // 能力弹窗当前查看的插件名 (null = 关闭)
  const [capabilityPlugin, setCapabilityPlugin] = useState<string | null>(null);
  // 配置弹窗当前查看的插件名 (null = 关闭)
  const [configPlugin, setConfigPlugin] = useState<string | null>(null);
  const [sessionConfigPlugin, setSessionConfigPlugin] = useState<string | null>(null);
  // 记忆面板开关
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [ragOpen, setRagOpen] = useState(false);
  // 历史管理面板开关
  const [historyOpen, setHistoryOpen] = useState(false);
  // 项目列表 (绑定的工作区文件夹)
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [nextConversations, setNextConversations] = useState<string | null>(null);
  const [sidebarProject, setSidebarProject] = useState('');
  const [listedConversations, setListedConversations] = useState<string[]>([]);
  const [directoryLoading, setDirectoryLoading] = useState(false);
  const directoryEpoch = useRef(0);
  const directoryPages = useRef(1);   // 同一筛选下刷新已展开的分页范围
  const directoryBoundary = useRef<ChatConversationItem | null>(null);
  const directoryFilters = useRef({ search: search.trim(), project_id: sidebarProject });
  directoryFilters.current = { search: search.trim(), project_id: sidebarProject };
  const [pagingError, setPagingError] = useState('');
  const [historyError, setHistoryError] = useState<{ conversationId: string; epoch: number; message: string } | null>(null);
  const pageBusy = useRef(false);
  const initialHistoryBusy = useRef(new Set<string>());
  const olderBusy = useRef(new Set<string>());
  // 项目组折叠状态 (project_id -> 是否折叠)
  const [collapsedProjects, setCollapsedProjects] = useState<Record<string, boolean>>({});
  // 新建项目对话框
  const [projectDialogOpen, setProjectDialogOpen] = useState(false);
  // 正在改绑项目的会话 id (null = 关闭对话框)
  const [movingConvId, setMovingConvId] = useState<string | null>(null);
  // 待发送附件 (记录所属会话 ID, 切换/新建/删除时自动隔离, 防止跨会话泄漏)
  const [pendingAttachments, setPendingAttachments] = useState<Attachment[]>([]);
  const pendingAttachmentsOwnerRef = useRef('');
  useConfigWatch(['llm']);
  const publishedModels = useConfigStore((state) => state.llmConfigs);
  const modelReadVersion = useRef(0);
  // 模型详情 (设置弹窗管理用)
  const [modelsDetail, setModelsDetail] = useState<Record<string, ModelConfigItem>>({});
  const modelDetailsSnapshot = useRef<Record<string, ModelConfigItem>>({});
  const initialModelRead = useRef<Promise<void> | null>(null);
  const initialPublishedModels = useRef(publishedModels);
  // 模型编辑弹窗: null=关闭, ''=新增, 否则为编辑的模型名
  const [editingModel, setEditingModel] = useState<string | null>(null);
  // 最新会话快照, 供异步预加载结果判断目标是否仍存在
  const conversationsRef = useRef<Conversation[]>([]);
  const projectsRef = useRef<ProjectItem[]>([]);
  projectsRef.current = projects;
  // 预加载请求序号与当前请求, 防止较慢的旧请求覆盖新设置
  const preloadVersionRef = useRef(0);
  // 预加载前或预加载重建期间, 保留用户对「命令写入上下文 / 最大工具迭代」的自定义设置 (后端 preload 接口不接受这两项)
  const draftRuntimeOverridesRef = useRef<{ commandHistoryEnabled?: boolean; maxIterations?: number | null }>({});
  const preloadRequestRef = useRef<{
    version: number;
    key: string;
    sourceId: string;
    promise: Promise<string | null>;
  } | null>(null);

  const navigate = useNavigate();
  const { theme, toggleTheme } = useTheme();
  const composerRef = useRef<ChatComposerHandle>(null);
  // WS 取消订阅函数
  const unsubscribeRef = useRef<(() => void) | null>(null);
  // 当前流式消息 id (assistant)
  const streamingMsgIdRef = useRef<string | null>(null);
  // 当前会话和生成设置快照, 供稳定的消息操作回调读取
  const activeIdRef = useRef('');
  const activeRef = useRef<Conversation | undefined>(undefined);
  const generatingRef = useRef(false);
  const mutationPendingRef = useRef<string | null>(null);
  const stopRequestedRef = useRef(false);
  const forkingRef = useRef(false);
  const variantBusyRef = useRef(false);
  const deletingIdsRef = useRef(new Set<string>());
  const maxIterSeqRef = useRef(0);
  const maxIterTimerRef = useRef<number | null>(null);
  const snapshotEpochRef = useRef<Record<string, number>>({});
  const currentHistoryError = historyError?.conversationId === activeId
    && historyError.epoch === (snapshotEpochRef.current[activeId] ?? 0) ? historyError.message : '';
  const visiblePagingError = pagingError || currentHistoryError;
  // 历史错误只属于发起请求的会话与快照, 不与目录错误共用失效条件
  const settingsThinkRef = useRef(DEFAULT_SETTINGS.think);
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  const modelsLoadedRef = useRef(false);
  modelsLoadedRef.current = modelsLoaded;
  const modelsDetailRef = useRef(modelsDetail);
  modelsDetailRef.current = modelsDetail;
  const pendingAttachmentsRef = useRef(pendingAttachments);
  pendingAttachmentsRef.current = pendingAttachments;
  const bindingPendingRef = useRef(bindingPending);
  bindingPendingRef.current = bindingPending;
  const bindingProblemRef = useRef(bindingProblem);
  bindingProblemRef.current = bindingProblem;
  const modelReadyRef = useRef(false);
  const pluginsRef = useRef(plugins);
  pluginsRef.current = plugins;
  const draftApprovalModeRef = useRef(draftApprovalMode);
  draftApprovalModeRef.current = draftApprovalMode;
  const bindingEpoch = useRef<Record<string, number>>({});
  const bindingMutations = useRef(new Set<string>());
  const preloadKeyRef = useRef<(projectId: string | null | undefined, model?: string) => string>(() => '');
  // 单帧内积累的流式增量和对应消息目标
  const streamingDeltasRef = useRef<StreamingDelta[]>([]);
  const streamingDeltaTargetRef = useRef<{ conversationId: string; messageId: string } | null>(null);
  const streamingFrameLimiter = useMemo(
    () => createAnimationFrameLimiter({ maxFps: MAX_UI_FRAME_RATE }),
    [],
  );
  // 温度 PATCH 按会话串行, 在途时只保留最新待发送值
  const temperatureSync = useMemo(() => new TemperatureSync({
    save: (conversationId, value) => chatApi.setGenerationSettings(conversationId, { temperature: value }),
    onApplied: (conversationId, result) => {
      if (activeIdRef.current === conversationId) {
        setSettings((previous) => ({
          ...previous,
          temperature: result.temperature,
          requestTemperature: result.request_temperature,
        }));
      }
    },
    onRestored: (conversationId, confirmed) => {
      if (activeIdRef.current !== conversationId) return;
      setSettings((previous) => ({
        ...previous,
        temperature: confirmed?.temperature ?? null,
        requestTemperature: confirmed?.request_temperature,
      }));
    },
    onError: (conversationId, error) => {
      if (activeIdRef.current === conversationId) toast('error', `温度保存失败: ${String(error)}`);
    },
  }), []);

  const active = useMemo(
    () => conversations.find((c) => c.id === activeId),
    [conversations, activeId]
  );
  const modelBusy = bindingPending.has(activeId);
  // 绑定确认通常在一次往返内完成, 只有确实较慢时才提示, 避免发送后提示闪现挤动输入区
  const [modelBusyVisible, setModelBusyVisible] = useState(false);
  useEffect(() => {
    if (!modelBusy) { setModelBusyVisible(false); return; }
    const timer = window.setTimeout(() => setModelBusyVisible(true), 400);
    return () => window.clearTimeout(timer);
  }, [modelBusy]);
  const modelReadiness = resolveModelReadiness({
    isDraft: !active || active.id === '__draft__',
    hasDefaults: Boolean(defaults),
    model: settings.model,
    modelsLoaded,
    models,
    bindingPending: modelBusy,
    bindingProblem,
  });
  const modelReady = modelReadiness.ready;
  modelReadyRef.current = modelReady;
  const modelProblem = modelReadiness.problem;
  const approval = useApprovalMode(
    !backendUnavailable && active && active.id !== '__draft__' && !active.preloaded ? active.id : '',
    !active || active.id === '__draft__' || active.preloaded ? {
      mode: draftApprovalMode,
      available: plugins.some((plugin) => plugin.name === 'permissions' && plugin.enabled),
      pending: generating,
      onChange: setDraftApprovalMode,
    } : undefined,
    false,
  );
  const refreshApproval = approval.refresh;
  const approvalLoadedRef = useRef(false);
  approvalLoadedRef.current = approval.state !== null;
  useEffect(() => {
    if (!(optionsOpen || settingsOpen)) return;
    if (generating && approvalLoadedRef.current) return;
    const controller = new AbortController();
    void refreshApproval(controller.signal);
    return () => controller.abort();
  }, [optionsOpen, settingsOpen, generating, active?.messages.length, plugins, pluginConfigRevision, refreshApproval]);
  // 打开面板, 完成命令或更新插件后重新读实际模式, 两个入口共用同一状态
  const messageScroll = useChatScroll(`${backendOk}:${activeId}`, active?.messages, Boolean(active?.loaded));
  const dockOverlayRef = useRef<HTMLDivElement>(null);
  const [dockOverlayHeight, setDockOverlayHeight] = useState(148);
  useScrollEdges(messageScroll.containerRef, [activeId, active?.messages.length, generating, dockOverlayHeight]);
  const activePendingUserInput = pendingUserInputs[activeId]?.[0];

  useEffect(() => {
    const el = dockOverlayRef.current;
    if (!el) return;
    const measure = () => {
      const next = Math.ceil(el.getBoundingClientRect().height);
      if (next > 0) setDockOverlayHeight((prev) => (prev === next ? prev : next));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [activePendingUserInput, generating, optionsOpen, pendingAttachments.length, rightSidebarOpen]);

  const handleDockOverlayWheel = useCallback((event: WheelEvent<HTMLDivElement>) => {
    if (event.deltaY === 0) return;
    let node = event.target as HTMLElement | null;
    while (node && node !== event.currentTarget) {
      const style = window.getComputedStyle(node);
      if ((style.overflowY === 'auto' || style.overflowY === 'scroll') && node.scrollHeight > node.clientHeight + 1) {
        const canScrollDown = event.deltaY > 0 && node.scrollTop + node.clientHeight < node.scrollHeight - 1;
        const canScrollUp = event.deltaY < 0 && node.scrollTop > 1;
        if (canScrollDown || canScrollUp) return;
      }
      node = node.parentElement;
    }
    const scroller = messageScroll.containerRef.current;
    if (scroller) scroller.scrollTop += event.deltaY;
  }, [messageScroll.containerRef]);
  const activePendingUserAnswer = activePendingUserInput
    ? pendingUserAnswers[activePendingUserInput.requestId] ?? ''
    : '';
  conversationsRef.current = conversations;
  activeIdRef.current = activeId;
  activeRef.current = active;
  generatingRef.current = generating;
  settingsThinkRef.current = settings.think;

  const mergeHistoryItems = useCallback((items: ChatConversationItem[]) => {
    useChatActivityStore.getState().seedFromConversations(items, {
      activeId: activeIdRef.current,
      isHidden: typeof document !== 'undefined' && document.hidden,
    });
    setConversations((current) => {
      const existing = new Map(current.map((conversation) => [conversation.id, conversation]));
      const restored = items.map((item) => (
        restoreConversation(item, existing.get(item.conversation_id))
      ));
      const drafts = current.filter((conversation) => (
        conversation.id === '__draft__' || conversation.preloaded
      ));
      const next = [...drafts, ...restored, ...current.filter((conversation) => !drafts.includes(conversation) && !items.some((item) => item.conversation_id === conversation.id))];
      return next;
    });
  }, []);

  const refreshHistorySidebar = useCallback(async (removedIds: string[] = []) => {
    if (removedIds.length) {
      setConversations((current) => current.filter((item) => !removedIds.includes(item.id)));
      setActiveId((current) => removedIds.includes(current) ? '' : current);
    }
    if (backendOk === false) return;
    const filters = directoryFilters.current;
    const epoch = ++directoryEpoch.current;
    const pageCount = directoryPages.current;
    const boundary = directoryBoundary.current;
    const isCurrent = () => epoch === directoryEpoch.current && JSON.stringify(filters) === JSON.stringify(directoryFilters.current);
    setDirectoryLoading(true);
    try {
      const items: ChatConversationItem[] = [];
      let cursor: string | null | undefined;
      let loadedPages = 0;
      do {
        const page = await chatApi.listConversationPage(cursor ?? undefined, filters);
        if (!isCurrent()) return;
        items.push(...page.conversations);
        cursor = page.next_cursor;
        loadedPages += 1;
      } while (cursor && (loadedPages < pageCount || !conversationBoundaryReached(items[items.length - 1], boundary)));
      const refreshed = [...new Map(items.map((item) => [item.conversation_id, item])).values()];
      mergeHistoryItems(refreshed);
      setListedConversations(refreshed.map((item) => item.conversation_id));
      setNextConversations(cursor ?? null);
      directoryPages.current = loadedPages;
      directoryBoundary.current = refreshed[refreshed.length - 1] ?? null;
      const selected = activeIdRef.current;
      if (selected && selected !== '__draft__' && !conversationsRef.current.find((item) => item.id === selected)?.preloaded
        && !refreshed.some((item) => item.conversation_id === selected)) {
        const exact = await chatApi.getConversation(selected);
        if (isCurrent() && !exact.conversations.length) {
          setConversations((current) => current.filter((item) => item.id !== selected));
          setActiveId((current) => current === selected ? refreshed[0]?.conversation_id ?? '' : current);
        }
      }
      if (isCurrent()) setPagingError('');
    } catch (error) {
      if (isCurrent()) throw error;
    } finally {
      if (isCurrent()) setDirectoryLoading(false);
    }
  }, [backendOk, mergeHistoryItems]);

  useEffect(() => {
    if (backendUnavailable) return;
    let cancelled = false;
    const controller = new AbortController();
    const filters = directoryFilters.current;
    const epoch = ++directoryEpoch.current;
    const isCurrent = () => !cancelled && epoch === directoryEpoch.current && JSON.stringify(filters) === JSON.stringify(directoryFilters.current);
    setDirectoryLoading(true);
    directoryPages.current = 1;
    directoryBoundary.current = null;
    setListedConversations([]);
    setNextConversations(null);
    const runLoad = () => {
      void chatApi.listConversationPage(undefined, filters, controller.signal).then((page) => {
        if (!isCurrent()) return;
        mergeHistoryItems(page.conversations);
        setListedConversations(page.conversations.map((item) => item.conversation_id));
        directoryBoundary.current = page.conversations[page.conversations.length - 1] ?? null;
        setNextConversations(page.next_cursor);
        setPagingError('');
      }).catch((error: unknown) => {
        if (isCurrent()) setPagingError(error instanceof Error ? error.message : '对话加载失败');
      }).finally(() => {
        if (isCurrent()) setDirectoryLoading(false);
      });
    };
    if (!search.trim()) {
      runLoad();
      return () => { cancelled = true; controller.abort(); };
    }
    const timer = setTimeout(runLoad, 250);
    return () => { cancelled = true; controller.abort(); clearTimeout(timer); };
  }, [backendUnavailable, search, sidebarProject, mergeHistoryItems]);

  // 更新指定会话
  const updateConversation = useCallback((id: string, updater: (c: Conversation) => Conversation) => {
    setConversations((prev) => prev.map((c) => (c.id === id ? updater(c) : c)));
  }, []);

  const applyModelBinding = useCallback((id: string, model: string) => {
    updateConversation(id, (conversation) => ({ ...conversation, model }));
    if (activeIdRef.current === id) setSettings((previous) => ({ ...previous, model }));
  }, [updateConversation]);

  // 会话绑定读取可在切换或手动重试时复用, 只有当前代次和当前会话才回写错误
  const refreshModelBinding = useCallback((id: string) => {
    const epoch = (bindingEpoch.current[id] ?? 0) + 1;
    bindingEpoch.current[id] = epoch;
    setBindingPending((current) => new Set(current).add(id));
    if (activeIdRef.current === id) setBindingProblem(null);
    return chatApi.getModel(id).then((result) => {
      if (bindingEpoch.current[id] !== epoch) return;
      if (!result.ok || typeof result.model !== 'string') throw new Error(result.error || '会话模型响应无效');
      applyModelBinding(id, result.model);
      if (activeIdRef.current === id) setBindingProblem(modelBindingProblem(result));
    }).catch((error: unknown) => {
      if (bindingEpoch.current[id] === epoch && activeIdRef.current === id) {
        setBindingProblem(bindingFailureProblem(error));
      }
    }).finally(() => {
      if (bindingEpoch.current[id] === epoch) {
        setBindingPending((current) => { const next = new Set(current); next.delete(id); return next; });
      }
    });
  }, [applyModelBinding]);

  // 更新当前流式消息
  const updateStreamingMessage = useCallback(
    (updater: (m: ChatMessage) => ChatMessage, conversationId = activeIdRef.current) => {
      const msgId = streamingMsgIdRef.current;
      if (!msgId || !conversationId) return;
      updateConversation(conversationId, (c) => ({
        ...c,
        messages: c.messages.map((m) => (m.id === msgId ? updater(m) : m)),
        updatedAt: Math.round(Date.now() / 1000),
      }));
    },
    [updateConversation]
  );

  const commitStreamingDeltas = useCallback(() => {
    const deltas = streamingDeltasRef.current;
    const target = streamingDeltaTargetRef.current;
    streamingDeltasRef.current = [];
    streamingDeltaTargetRef.current = null;
    if (!target || deltas.length === 0) return;
    updateConversation(target.conversationId, (conversation) => ({
      ...conversation,
      messages: conversation.messages.map((message) => (
        message.id === target.messageId ? applyStreamingDeltas(message, deltas) : message
      )),
    }));
  }, [updateConversation]);

  const flushStreamingDeltas = useCallback(() => {
    streamingFrameLimiter.flush();
  }, [streamingFrameLimiter]);

  const queueStreamingDelta = useCallback((delta: StreamingDelta, conversationId = activeIdRef.current) => {
    const target = {
      conversationId,
      messageId: streamingMsgIdRef.current ?? '',
    };
    if (!target.conversationId || !target.messageId) return;
    const currentTarget = streamingDeltaTargetRef.current;
    if (
      currentTarget
      && (
        currentTarget.conversationId !== target.conversationId
        || currentTarget.messageId !== target.messageId
      )
    ) {
      flushStreamingDeltas();
    }
    streamingDeltaTargetRef.current = target;
    enqueueStreamingDelta(streamingDeltasRef.current, delta);
    streamingFrameLimiter.schedule(commitStreamingDeltas);
  }, [commitStreamingDeltas, flushStreamingDeltas, streamingFrameLimiter]);

  useEffect(() => () => {
    streamingFrameLimiter.cancel();
    streamingDeltasRef.current = [];
    streamingDeltaTargetRef.current = null;
  }, [streamingFrameLimiter]);

  // 处理 WS 事件
  const handleEvent = useCallback(
    (conversationId: string, event: ChatEvent) => {
      switch (event.type) {
        case 'model_changed':
          bindingEpoch.current[conversationId] = (bindingEpoch.current[conversationId] ?? 0) + 1;
          applyModelBinding(conversationId, event.model);
          if (activeIdRef.current === conversationId) {
            setBindingProblem((current) => bindingProblemFromAuthoritative(event.model, event.available, current));
          }
          if (!bindingMutations.current.has(conversationId)) setBindingPending((current) => { const next = new Set(current); next.delete(conversationId); return next; });
          break;
        case 'snapshot': {
          if (event.model) {
            applyModelBinding(conversationId, event.model);
            if (activeIdRef.current === conversationId) {
              setBindingProblem((current) => bindingProblemFromAuthoritative(event.model, undefined, current));
            }
          }
          flushStreamingDeltas();
          snapshotEpochRef.current[conversationId] = (snapshotEpochRef.current[conversationId] ?? 0) + 1;
          const preservePending = mutationPendingRef.current === conversationId && event.state === 'idle';
          updateConversation(conversationId, (conversation) => {
            let messages = keepRenderKeys(conversation.messages, turnsToMessages(event.turns));
            if (preservePending) {
              const pending = conversation.messages.find((message) => message.streaming);
              if (pending) {
                const localTurn = conversation.messages.filter((message) => message.turnIndex === pending.turnIndex);
                messages = [...messages.filter((message) => message.turnIndex !== pending.turnIndex), ...localTurn];
              }
            }
            if (event.has_more !== undefined) {
              const lower = event.turns[0]?.turn_index;
              const overlapping = lower !== undefined && conversation.messages.some((message) => message.turnIndex !== undefined && message.turnIndex >= lower);
              const earlier = event.has_more && overlapping ? conversation.messages.filter((message) => message.turnIndex !== undefined && message.turnIndex < lower!) : [];
              return { ...conversation, messages: [...earlier, ...messages], loaded: true,
                hasOlder: earlier.length ? conversation.hasOlder : event.has_more,
                olderBefore: earlier.length ? conversation.olderBefore : event.next_before };
            }
            return { ...conversation, messages, loaded: true };
          });
          if (!preservePending) {
            streamingMsgIdRef.current = event.active_turn_id === null ? null : `${event.active_turn_id}-a`;
            generatingRef.current = event.state !== 'idle';
            setGenerating(event.state !== 'idle');
          }
          {
            const activity = useChatActivityStore.getState();
            if (event.state !== 'idle') {
              activity.markGenerating(conversationId);
            } else {
              activity.markIdle(conversationId, { notifyUnread: false });
            }
            activity.setWaitingUser(conversationId, event.pending_user_inputs.length > 0);
          }
          setPendingUserInputs((previous) => ({
            ...previous,
            [conversationId]: event.pending_user_inputs.map((item) => ({
              requestId: item.request_id, question: item.question, options: item.options, approval: item.approval,
            })),
          }));
          break;
        }
        case 'turn_start':
          flushStreamingDeltas();
          if (!streamingMsgIdRef.current) {
            streamingMsgIdRef.current = `${event.turn_id}-a`;
            updateConversation(conversationId, (conversation) => {
              const previous = conversation.messages.find((message) => message.role === 'assistant' && message.turnIndex === event.turn_index);
              const messages = conversation.messages.filter((message) => message.turnIndex !== event.turn_index);
              return { ...conversation, messages: [...messages, ...keepRenderKeys(conversation.messages, [{
                id: `${event.turn_id}-u`, role: 'user', content: event.user_input, timestamp: Date.now(),
                turnIndex: event.turn_index, turnId: event.turn_id, turnSource: event.turn_source,
                worktreeId: event.worktree_id ?? null,
              }, {
                id: `${event.turn_id}-a`, role: 'assistant', content: '', timestamp: Date.now(), turnIndex: event.turn_index,
                activeVariant: event.variant_index, streaming: true, variants: previous?.variants,
              }])] };
            });
          }
          generatingRef.current = true;
          setGenerating(true);
          useChatActivityStore.getState().markGenerating(conversationId);
          updateStreamingMessage((message) => ({
            ...message,
            turnIndex: event.turn_index,
            activeVariant: event.variant_index,
          }), conversationId);
          updateConversation(conversationId, (conversation) => {
            const messages = [...conversation.messages];
            const assistantIndex = messages.findIndex(
              (message) => message.id === streamingMsgIdRef.current,
            );
            if (assistantIndex > 0 && messages[assistantIndex - 1].role === 'user') {
              messages[assistantIndex - 1] = {
                ...messages[assistantIndex - 1],
                turnIndex: event.turn_index,
                turnId: event.turn_id,
                turnSource: event.turn_source ?? messages[assistantIndex - 1].turnSource,
                worktreeId: event.worktree_id ?? messages[assistantIndex - 1].worktreeId ?? null,
              };
            }
            return { ...conversation, messages };
          });
          break;
        case 'turn_input_update':
          updateConversation(conversationId, (conversation) => {
            const nextInput: TurnInputItem = {
              input_id: event.input_id,
              turn_id: event.turn_id,
              variant_index: event.variant_index,
              kind: event.kind,
              text: event.text,
              status: event.status,
            };
            const messages = [...conversation.messages];
            let targetIndex = messages.findIndex(
              (message) => message.role === 'user' && message.turnId === event.turn_id,
            );
            if (targetIndex < 0) {
              for (let i = messages.length - 1; i >= 0; i -= 1) {
                if (messages[i].role === 'user') {
                  targetIndex = i;
                  break;
                }
              }
            }
            if (targetIndex >= 0) {
              const target = messages[targetIndex];
              const prevInputs = target.turnInputs ?? [];
              const existingIdx = prevInputs.findIndex((item) => item.input_id === nextInput.input_id);
              const updatedInputs = existingIdx >= 0
                ? prevInputs.map((item, idx) => (idx === existingIdx ? nextInput : item))
                : [...prevInputs, nextInput];
              messages[targetIndex] = { ...target, turnId: target.turnId ?? event.turn_id, turnInputs: updatedInputs };
            }
            return { ...conversation, messages };
          });
          break;
        case 'subagent_job_update':
        case 'background_job_update':
          refreshSubagentsRef.current();
          break;
        case 'thinking_delta':
          queueStreamingDelta({ type: 'thinking', delta: event.delta }, conversationId);
          break;
        case 'content_delta':
          queueStreamingDelta({ type: 'content', delta: event.delta }, conversationId);
          break;
        case 'tool_start':
          flushStreamingDeltas();
          updateStreamingMessage((m) => {
            const newTool: ToolCall = {
              seq: (m.toolCalls ?? []).length,
              name: event.name,
              arguments: typeof event.arguments === 'string' ? event.arguments : JSON.stringify(event.arguments),
              success: null,
              call_id: event.call_id,
              created_at: Date.now() / 1000,
            };
            const segments = [...(m.segments ?? []), { type: 'tool' as const, tool: newTool }];
            return {
              ...m,
              toolCalls: [...(m.toolCalls ?? []), newTool],
              segments,
            };
          }, conversationId);
          if (event.name === 'subagent' || event.name === 'subagent_control' || event.name === 'shell' || event.name === 'shell_control') {
            refreshSubagentsRef.current();
          }
          break;
        case 'tool_end':
          flushStreamingDeltas();
          updateStreamingMessage((m) => {
            const updatedTools = (m.toolCalls ?? []).map((t) =>
              t.call_id === event.call_id ? { ...t, success: event.success } : t
            );
            // 同步更新 segments 中的 tool 状态
            const segments = (m.segments ?? []).map((seg) =>
              seg.type === 'tool' && seg.tool.call_id === event.call_id
                ? { ...seg, tool: { ...seg.tool, success: event.success } }
                : seg
            );
            return { ...m, toolCalls: updatedTools, segments };
          }, conversationId);
          if (event.name === 'subagent' || event.name === 'subagent_control' || event.name === 'shell' || event.name === 'shell_control') {
            refreshSubagentsRef.current();
          }
          break;
        case 'ask_user':
          generatingRef.current = true;
          setGenerating(true);
          useChatActivityStore.getState().setWaitingUser(event.conversation_id, true);
          setPendingUserInputs((prev) => {
            const current = prev[event.conversation_id] ?? [];
            if (current.some((item) => item.requestId === event.request_id)) return prev;
            return {
              ...prev,
              [event.conversation_id]: [
                ...current,
                {
                  requestId: event.request_id,
                  question: event.question,
                  options: event.options ?? [],
                  approval: event.approval,
                },
              ],
            };
          });
          break;
        case 'ask_user_end': {
          const remainingInputs = (pendingUserInputsRef.current[event.conversation_id] ?? []).filter(
            (item) => item.requestId !== event.request_id
          );
          useChatActivityStore.getState().setWaitingUser(event.conversation_id, remainingInputs.length > 0);
          setPendingUserInputs((prev) => ({
            ...prev,
            [event.conversation_id]: (prev[event.conversation_id] ?? []).filter(
              (item) => item.requestId !== event.request_id
            ),
          }));
          setPendingUserAnswers((prev) => {
            const next = { ...prev };
            delete next[event.request_id];
            return next;
          });
          break;
        }
        case 'plugin_frontend_update': {
          const targetId = event.conversation_id ?? conversationId;
          if (activeRef.current && activeRef.current.id !== targetId) break;
          const applySlotUpdate = (prev: PluginFrontendPluginItem[]) => {
            if (!event.item) return prev.filter((item) => item.plugin !== event.plugin);
            const idx = prev.findIndex((item) => item.plugin === event.plugin);
            if (idx < 0) return [...prev, event.item];
            const next = prev.slice();
            next[idx] = event.item;
            return next;
          };
          if (event.slot === 'chat-bar') setChatBarItems(applySlotUpdate);
          else if (event.slot === 'chat-dock') setChatDockItems(applySlotUpdate);
          else if (event.slot === 'chat-sidebar') setChatSidebarItems(applySlotUpdate);
          break;
        }
        case 'turn_done': {
          flushStreamingDeltas();
          updateStreamingMessage((message) => {
            const content = event.answer || message.content;
            const completedVariant: LocalResponseVariant = {
              variantIndex: event.variant_index,
              content,
              thinking: message.thinking,
              toolCalls: message.toolCalls ?? [],
              segments: message.segments,
              contextStats: event.context_stats,
              outputFiles: event.output_files,
              responseMetadata: event.response_metadata,
            };
            const variants = [
              ...(message.variants ?? []).filter(
                (variant) => variant.variantIndex !== event.variant_index,
              ),
              completedVariant,
            ].sort((left, right) => left.variantIndex - right.variantIndex);
            return {
              ...message,
              content,
              streaming: false,
              turnIndex: event.turn_index,
              activeVariant: event.variant_index,
              variantCount: event.variant_count,
              variants,
              outputFiles: event.output_files,
              responseMetadata: event.response_metadata,
              contextStats: event.context_stats,
            };
          }, conversationId);
          setPendingUserInputs((prev) => ({ ...prev, [conversationId]: [] }));
          streamingMsgIdRef.current = null;
          generatingRef.current = false;
          setGenerating(false);
          useChatActivityStore.getState().markIdle(conversationId, {
            notifyUnread: conversationId !== activeIdRef.current || (typeof document !== 'undefined' && document.hidden),
          });
          refreshChatBarRef.current();
          refreshSubagentsRef.current();
          break;
        }
        case 'error': {
          flushStreamingDeltas();
          const errorText = `\n\n[错误] ${event.error ?? event.message ?? '未知错误'}`;
          updateStreamingMessage((m) => ({
            ...m,
            content: m.content + errorText,
            segments: m.segments?.length ? [...m.segments, { type: 'content', content: errorText }] : undefined,
            responseMetadata: event.response_metadata,
            streaming: false,
            turnIndex: event.turn_index ?? m.turnIndex,
            activeVariant: event.variant_index ?? m.activeVariant,
            variantCount: event.variant_count ?? m.variantCount,
            contextStats: event.context_stats ?? m.contextStats,
            outputFiles: event.output_files ?? m.outputFiles,
          }), conversationId);
          setPendingUserInputs((prev) => ({ ...prev, [conversationId]: [] }));
          streamingMsgIdRef.current = null;
          generatingRef.current = false;
          setGenerating(false);
          useChatActivityStore.getState().markIdle(conversationId, {
            notifyUnread: conversationId !== activeIdRef.current || (typeof document !== 'undefined' && document.hidden),
          });
          refreshChatBarRef.current();
          refreshSubagentsRef.current();
          break;
        }
        case 'variant_selected':
          break;
      }
    },
    [flushStreamingDeltas, queueStreamingDelta, updateConversation, updateStreamingMessage, applyModelBinding]
  );

  // 加载会话历史消息
  const loadTurns = useCallback(
    async (conversationId: string) => {
      if (initialHistoryBusy.current.has(conversationId)) return;
      const epoch = snapshotEpochRef.current[conversationId] ?? 0;
      initialHistoryBusy.current.add(conversationId);
      try {
        const { turns, has_more, next_before } = await chatApi.listTurnPage(conversationId);
        if ((snapshotEpochRef.current[conversationId] ?? 0) !== epoch) return;
        const messages = turnsToMessages(turns);
        updateConversation(conversationId, (c) => ({ ...c, messages, loaded: true, hasOlder: has_more, olderBefore: next_before }));
      } catch (err) {
        if ((snapshotEpochRef.current[conversationId] ?? 0) !== epoch || activeIdRef.current !== conversationId) return;
        console.error('[Chat] 加载历史失败:', err);
        setHistoryError({ conversationId, epoch, message: err instanceof Error ? err.message : '历史加载失败' });
        updateConversation(conversationId, (c) => ({ ...c, loaded: true }));
      } finally {
        initialHistoryBusy.current.delete(conversationId);
      }
    },
    [updateConversation]
  );

  const loadOlder = useCallback(async (conversation: Conversation) => {
    if (!conversation.hasOlder || conversation.olderBefore == null || olderBusy.current.has(conversation.id)) return;
    const before = conversation.olderBefore;
    const epoch = snapshotEpochRef.current[conversation.id] ?? 0;
    olderBusy.current.add(conversation.id);
    try {
      const page = await chatApi.listTurnPage(conversation.id, before);
      if ((snapshotEpochRef.current[conversation.id] ?? 0) !== epoch) return;
      const messages = turnsToMessages(page.turns);
      updateConversation(conversation.id, (current) => current.olderBefore !== before ? current : {
        ...current, messages: [...messages.filter((message) => !current.messages.some((item) => item.id === message.id)), ...current.messages],
        hasOlder: page.has_more, olderBefore: page.next_before,
      });
      setHistoryError((current) => current?.conversationId === conversation.id && current.epoch === epoch ? null : current);
    } catch (error) {
      if ((snapshotEpochRef.current[conversation.id] ?? 0) !== epoch || activeIdRef.current !== conversation.id) return;
      setHistoryError({ conversationId: conversation.id, epoch, message: error instanceof Error ? error.message : '历史加载失败' });
    }
    finally { olderBusy.current.delete(conversation.id); }
  }, [updateConversation]);

  const loadConversationPage = async () => {
    if (!nextConversations || pageBusy.current) return;
    pageBusy.current = true;
    const epoch = directoryEpoch.current;
    const filters = directoryFilters.current;
    const isCurrent = () => epoch === directoryEpoch.current && JSON.stringify(filters) === JSON.stringify(directoryFilters.current);
    try {
      const page = await chatApi.listConversationPage(nextConversations, filters);
      if (!isCurrent()) return;
      directoryPages.current += 1;
      directoryBoundary.current = page.conversations[page.conversations.length - 1] ?? directoryBoundary.current;
      setListedConversations((current) => [...new Set([...current, ...page.conversations.map((item) => item.conversation_id)])]);
      setConversations((current) => [...current, ...page.conversations.filter((item) => !current.some((entry) => entry.id === item.conversation_id)).map((item) => restoreConversation<ChatMessage>(item))]);
      setNextConversations(page.next_cursor);
      setPagingError('');
    } catch (error) { if (isCurrent()) setPagingError(error instanceof Error ? error.message : '对话加载失败'); }
    finally { pageBusy.current = false; }
  };

  // 订阅当前会话 WS (草稿态不订阅); 切换会话时重置不属于目标会话的生成态与待发送附件
  useEffect(() => {
    if (pendingAttachmentsOwnerRef.current && pendingAttachmentsOwnerRef.current !== activeId) {
      pendingAttachmentsOwnerRef.current = '';
      setPendingAttachments([]);
    }
    if (mutationPendingRef.current !== activeId) {
      streamingMsgIdRef.current = null;
      generatingRef.current = false;
      setGenerating(false);
    }
    if (!activeId || activeId === '__draft__') return;
    unsubscribeRef.current?.();
    unsubscribeRef.current = subscribeChat(activeId, (event) => handleEvent(activeId, event));
    return () => {
      unsubscribeRef.current?.();
      unsubscribeRef.current = null;
    };
  }, [activeId, handleEvent]);

  const handleModelSaved = useCallback(async (signal?: AbortSignal) => {
    const version = ++modelReadVersion.current;
    try {
      const { models: detail } = await chatApi.listModelsDetail(signal);
      if (signal?.aborted || version !== modelReadVersion.current) return;
      const names = Object.keys(detail);
      setModels(names);
      setModelsLoaded(true);
      setModelsDetail(detail);
      modelDetailsSnapshot.current = detail;
    } catch (error) {
      if (!signal?.aborted) console.error('[Chat] 刷新模型列表失败:', error);
    }
  }, []);

  // 初始化: 健康检查 + 加载模型/插件/会话列表
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        void chatApi.health().then(() => { if (!cancelled) setBackendOk(true); }).catch((error) => {
          console.error('[Chat] 健康检查失败:', error);
          if (!cancelled) setBackendOk(false);
        });
        void chatApi.listPlugins()
          .then(({ plugins }) => { if (!cancelled) setPlugins(plugins); })
          .catch((error) => console.error('[Chat] 插件读取失败:', error))
          .finally(() => { if (!cancelled) setPluginsLoaded(true); });
        void chatApi.listProjects().then(({ projects }) => { if (!cancelled) setProjects(projects); }).catch((error) => console.error('[Chat] 项目读取失败:', error));
        initialModelRead.current = handleModelSaved();
        void chatApi.getSettings().then((value) => {
          if (!value || typeof value.default_model !== 'string' || typeof value.revision !== 'string') throw new Error('Chat 默认设置响应无效');
          if (!cancelled) {
            setDefaults(value);
            if (!activeIdRef.current) setSettings((previous) => ({ ...previous, model: value.default_model }));
          }
        }).catch((error: unknown) => {
          if (!cancelled) toast('error', `读取 Chat 默认模型失败: ${String(error)}`);
        }).finally(() => {
          if (!cancelled) setDefaultsLoaded(true);
        });

      } catch (err) {
        console.error('[Chat] 后端连接失败:', err);
        if (!cancelled) setBackendOk(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleModelSaved]);

  useEffect(() => {
    const publishedCount = Object.keys(publishedModels).length;
    if (!publishedCount && publishedModels === initialPublishedModels.current && (!settingsOpen || modelsLoadedRef.current)) return;
    const controller = new AbortController();
    void (async () => {
      await initialModelRead.current;
      if (controller.signal.aborted) return;
      if (!modelsLoadedRef.current) {
        await handleModelSaved(controller.signal);
        return;
      }
      if (!publishedCount && publishedModels === initialPublishedModels.current) return;
      const details = modelDetailsSnapshot.current;
      const matching = Object.keys(details).length === publishedCount && Object.entries(publishedModels).every(([name, config]) => {
        const actual = details[name] as unknown as Record<string, unknown> | undefined;
        return actual && Object.entries(config).every(([key, value]) => JSON.stringify(actual[key]) === JSON.stringify(value));
      });
      if (!matching) await handleModelSaved(controller.signal);
    })();
    return () => controller.abort();
  }, [publishedModels, settingsOpen, handleModelSaved]);
  // 等待首次详情后比较实际配置, 初始化期间来源变化仍会刷新, 不盲目忽略首次发布

  const activeHistoryId = active?.id;
  const activeHistoryLoaded = active?.loaded;
  useEffect(() => {
    if (activeHistoryId && !activeHistoryLoaded) {
      void loadTurns(activeHistoryId);
    }
  }, [activeHistoryId, activeHistoryLoaded, loadTurns]);
  // 仅会话身份或加载状态变化时读取历史, 模型与目录元数据回填不重新触发

  // 模型下拉选项(保证当前选中项总在选项中)
  const modelOptions = useMemo(() => {
    const list = models.length > 0 ? models : [DEFAULT_SETTINGS.model];
    const all = list.includes(settings.model) ? list : [settings.model, ...list];
    return all.map((name) => ({ value: name, label: models.includes(name) ? name : `${name} (不可用, 请重选)` }));
  }, [models, settings.model]);

  const thinkingOptions = useMemo(
    () => getThinkingOptions(modelsDetail[settings.model]),
    [modelsDetail, settings.model]
  );

  useEffect(() => {
    if (!Object.prototype.hasOwnProperty.call(modelsDetail, settings.model)) return;
    if (thinkingOptions.some((option) => option.value === settings.think)) return;
    setSettings((current) => ({ ...current, think: 'default' }));
  }, [modelsDetail, settings.model, settings.think, thinkingOptions]);

  useEffect(() => {
    try {
      window.localStorage.setItem(CHAT_THINK_STORAGE_KEY, settings.think);
    } catch {
      // 浏览器禁用本地存储时继续使用当前页面状态
    }
  }, [settings.think]);

  useEffect(() => {
    const handleStorage = (event: StorageEvent) => {
      if (event.key !== CHAT_THINK_STORAGE_KEY) return;
      setSettings((current) => ({
        ...current,
        think: event.newValue?.trim() || DEFAULT_SETTINGS.think,
      }));
    };
    window.addEventListener('storage', handleStorage);
    return () => window.removeEventListener('storage', handleStorage);
  }, []);

  // 更新单项设置
  const updateSettings = useCallback(<K extends keyof ChatSettings>(key: K, value: ChatSettings[K]) => {
    if (key === 'model') {
      const model = String(value);
      const id = activeId;
      if (generatingRef.current || bindingMutations.current.has(id)) return;
      if (!id || id === '__draft__') {
        preloadVersionRef.current += 1;
        if (id) applyModelBinding(id, model);
        else {
          setConversations((previous) => [{ id: '__draft__', title: '新对话', model, messages: [], updatedAt: Math.round(Date.now() / 1000), loaded: true }, ...previous]);
          setActiveId('__draft__');
          setSettings((previous) => ({ ...previous, model }));
        }
        return;
      }
      bindingEpoch.current[id] = (bindingEpoch.current[id] ?? 0) + 1;
      bindingMutations.current.add(id);
      setBindingPending((current) => new Set(current).add(id));
      const expected = conversationsRef.current.find((conversation) => conversation.id === id)?.model;
      void chatApi.setModel(id, model, expected).then((result) => {
        if (!result.ok) throw new Error(result.error || '模型切换失败');
        applyModelBinding(id, result.model);
        updateConversation(id, (conversation) => ({ ...conversation,
          preloadKey: conversation.preloaded ? preloadKeyRef.current(conversation.projectId, result.model) : conversation.preloadKey }));
        if (activeIdRef.current === id) setBindingProblem(null);
      }).catch(async (error: unknown) => {
        await refreshModelBinding(id);
        toast('error', `模型切换失败: ${String(error)}`);
      }).finally(() => {
        bindingMutations.current.delete(id);
        setBindingPending((current) => { const next = new Set(current); next.delete(id); return next; });
      });
      return;
    }
    if (key === 'defaultAgentPromptEnabled' && activeId && activeId !== '__draft__') {
      void chatApi.setDefaultAgentPrompt(activeId, value === true).then((result) => {
        if (!result.ok) throw new Error(result.error || '保存失败');
        if (activeIdRef.current === activeId) setSettings((prev) => ({ ...prev, defaultAgentPromptEnabled: result.default_agent_prompt_enabled }));
      }).catch((error: unknown) => toast('error', String(error)));
      return;
    }
    if (key === 'commandHistoryEnabled') {
      const enabled = value === true;
      if (activeId === '__draft__' || activeRef.current?.preloaded) {
        draftRuntimeOverridesRef.current = { ...draftRuntimeOverridesRef.current, commandHistoryEnabled: enabled };
      }
      if (activeId && activeId !== '__draft__') {
        void chatApi.setCommandHistory(activeId, enabled).then((result) => {
          if (!result.ok) throw new Error(result.error || '保存失败');
          if (activeIdRef.current === activeId) setSettings((prev) => ({ ...prev, commandHistoryEnabled: result.command_history_enabled }));
        }).catch((error: unknown) => toast('error', String(error)));
        return;
      }
    }
    if (key === 'temperature' && activeId && activeId !== '__draft__') {
      setSettings((prev) => ({ ...prev, temperature: value as number | null }));
      temperatureSync.set(
        activeId,
        value as number | null,
        {
          temperature: settingsRef.current.temperature,
          request_temperature: settingsRef.current.requestTemperature ?? null,
        },
      );
      return;
    }
    if (key === 'maxIterations') {
      const nextMax = typeof value === 'number' ? value : null;
      if (activeId === '__draft__' || activeRef.current?.preloaded) {
        draftRuntimeOverridesRef.current = { ...draftRuntimeOverridesRef.current, maxIterations: nextMax };
      }
      setSettings((prev) => ({ ...prev, maxIterations: nextMax ?? undefined }));
      if (activeId && activeId !== '__draft__') {
        const targetId = activeId;
        const seq = ++maxIterSeqRef.current;
        if (maxIterTimerRef.current !== null) window.clearTimeout(maxIterTimerRef.current);
        maxIterTimerRef.current = window.setTimeout(() => {
          maxIterTimerRef.current = null;
          void chatApi.setMaxIterations(targetId, nextMax).then((result) => {
            if (!result.ok) throw new Error(result.error || '保存失败');
            if (maxIterSeqRef.current === seq && activeIdRef.current === targetId) {
              setSettings((prev) => ({ ...prev, maxIterations: result.max_iterations }));
            }
          }).catch((error: unknown) => toast('error', String(error)));
        }, 250);
      }
      return;
    }
    setSettings((prev) => ({ ...prev, [key]: value }));
  }, [activeId, applyModelBinding, refreshModelBinding, temperatureSync, updateConversation]);

  useEffect(() => {
    setBindingProblem(null);
    const cached = conversationsRef.current.find((conversation) => conversation.id === activeId);
    if (cached?.model) setSettings((previous) => ({ ...previous, model: cached.model! }));
    if (!activeId || activeId === '__draft__') return;
    void refreshModelBinding(activeId);
  }, [activeId, refreshModelBinding]);

  const saveDefaultModel = useCallback(async (model: string) => {
    if (!defaults || defaultSaving) return;
    setDefaultSaving(true);
    try {
      const result = await chatApi.saveSettings(model, defaults.revision);
      setDefaults(result);
      if (!activeIdRef.current) setSettings((previous) => ({ ...previous, model: result.default_model }));
      toast('success', '整体默认模型已保存, 仅影响之后创建的会话');
    } catch (error) { toast('error', `保存整体默认模型失败: ${String(error)}`); }
    finally { setDefaultSaving(false); }
  }, [defaults, defaultSaving]);

  useEffect(() => {
    if (!settingsOpen) return;
    let cancelled = false;
    void chatApi.getSettings().then((value) => {
      if (typeof value.default_model !== 'string' || typeof value.revision !== 'string') throw new Error('Chat 默认设置响应无效');
      if (!cancelled) setDefaults(value);
    }).catch((error: unknown) => { if (!cancelled) toast('error', `读取整体默认失败: ${String(error)}`); });
    return () => { cancelled = true; };
  }, [settingsOpen]);

  useEffect(() => {
    if (maxIterTimerRef.current !== null) {
      window.clearTimeout(maxIterTimerRef.current);
      maxIterTimerRef.current = null;
    }
    maxIterSeqRef.current += 1;
    if (activeId === '__draft__') {
      setSettings((prev) => ({ ...prev, temperature: null, requestTemperature: undefined }));
      return;
    }
    if (!activeId) return;
    if (!conversationsRef.current.find((conv) => conv.id === activeId)?.preloaded) {
      draftRuntimeOverridesRef.current = {};
      setSettings((prev) => ({
        ...prev,
        temperature: null,
        requestTemperature: undefined,
        commandHistoryEnabled: DEFAULT_SETTINGS.commandHistoryEnabled,
        defaultAgentPromptEnabled: DEFAULT_SETTINGS.defaultAgentPromptEnabled,
        maxIterations: DEFAULT_SETTINGS.maxIterations,
      }));
    }
  }, [activeId]);

  useEffect(() => {
    if (!settingsOpen || !activeId || activeId === '__draft__') return;
    let cancelled = false;
    void chatApi.getDefaultAgentPrompt(activeId).then((result) => {
      if (!cancelled) setSettings((prev) => ({ ...prev, defaultAgentPromptEnabled: result.default_agent_prompt_enabled === true }));
    }).catch((error: unknown) => { if (!cancelled) toast('error', String(error)); });
    void chatApi.getCommandHistory(activeId).then((result) => {
      if (!cancelled) setSettings((prev) => ({ ...prev, commandHistoryEnabled: result.command_history_enabled }));
    }).catch((error: unknown) => { if (!cancelled) toast('error', String(error)); });
    void chatApi.getMaxIterations(activeId).then((result) => {
      if (!cancelled) setSettings((prev) => ({ ...prev, maxIterations: result.max_iterations }));
    }).catch((error: unknown) => { if (!cancelled) toast('error', String(error)); });
    void chatApi.getGenerationSettings(activeId).then((result) => {
      // 用户在读取期间已经修改温度时, 不用较旧的读取结果覆盖在途修改
      if (!cancelled && !temperatureSync.isBusy(activeId)) {
        temperatureSync.seed(activeId, result);
        setSettings((prev) => ({ ...prev, temperature: result.temperature, requestTemperature: result.request_temperature }));
      }
    }).catch((error: unknown) => { if (!cancelled) toast('error', String(error)); });
    return () => {
      cancelled = true;
      if (maxIterTimerRef.current !== null) {
        window.clearTimeout(maxIterTimerRef.current);
        maxIterTimerRef.current = null;
      }
    };
  }, [activeId, settingsOpen, temperatureSync]);

  // 生成会影响 Session, 模型或插件安装结果的前端设置键
  // 注意: commandHistoryEnabled 与 maxIterations 通过独立接口原地更新, 不纳入预加载键, 避免 250ms 后重建会话导致回弹
  const preloadBaseKey = useMemo(() => JSON.stringify({
    temperature: settings.temperature,
    defaultAgentPromptEnabled: settings.defaultAgentPromptEnabled,
    systemPrompt: settings.systemPrompt,
    plugins,
    pluginConfigRevision,
  }), [settings.temperature, settings.systemPrompt, settings.defaultAgentPromptEnabled, plugins, pluginConfigRevision]);

  const preloadKeyFor = useCallback(
    (projectId: string | null | undefined, model = settings.model) => `${preloadBaseKey}:${JSON.stringify({ model, config: modelsDetail[model] ?? null })}:${projectId ?? ''}`,
    [preloadBaseKey, settings.model, modelsDetail]
  );
  preloadKeyRef.current = preloadKeyFor;

  const preloadSettingsFor = useCallback(
    (projectId: string | null | undefined, model = settings.model): ChatPreloadSettings => ({
      model,
      think: settings.think,
      temperature: settings.temperature,
      commandHistoryEnabled: settings.commandHistoryEnabled,
      defaultAgentPromptEnabled: settings.defaultAgentPromptEnabled,
      maxIterations: settings.maxIterations,
      systemPrompt: settings.systemPrompt,
      projectId: projectId ?? null,
    }),
    [settings.model, settings.think, settings.temperature, settings.systemPrompt, settings.commandHistoryEnabled, settings.defaultAgentPromptEnabled, settings.maxIterations]
  );

  // 启动或复用当前设置对应的预加载请求
  const startPreload = useCallback((target: Conversation, key: string): Promise<string | null> => {
    const running = preloadRequestRef.current;
    if (
      running
      && running.version === preloadVersionRef.current
      && running.sourceId === target.id
      && running.key === key
    ) {
      return running.promise;
    }

    const version = preloadVersionRef.current + 1;
    preloadVersionRef.current = version;
    const sourceId = target.id;
    const oldPreloadedId = target.preloaded ? target.id : null;
    const request = chatApi.preloadConversation(preloadSettingsFor(target.projectId, target.model))
      .then(async ({ conversation_id: conversationId }) => {
        if (preloadVersionRef.current !== version) {
          await chatApi.deleteConversation(conversationId).catch(() => undefined);
          return null;
        }
        const latest = conversationsRef.current.find((conv) => conv.id === sourceId);
        if (!latest) {
          await chatApi.deleteConversation(conversationId).catch(() => undefined);
          return null;
        }
        // 同步草稿或预加载重建前用户已调整的运行时设置, 避免切到新会话 ID 后被服务端默认值覆盖
        const runtimeOverrides = draftRuntimeOverridesRef.current;
        if (runtimeOverrides.commandHistoryEnabled !== undefined) {
          await chatApi.setCommandHistory(conversationId, runtimeOverrides.commandHistoryEnabled).catch(() => undefined);
        }
        if (runtimeOverrides.maxIterations !== undefined) {
          await chatApi.setMaxIterations(conversationId, runtimeOverrides.maxIterations).catch(() => undefined);
        }
        if (preloadVersionRef.current !== version) {
          await chatApi.deleteConversation(conversationId).catch(() => undefined);
          return null;
        }
        setConversations((prev) => prev.map((conv) => (
          conv.id === sourceId
            ? { ...conv, id: conversationId, preloaded: true, preloadKey: key, loaded: true }
            : conv
        )));
        setActiveId((current) => (current === sourceId ? conversationId : current));
        if (oldPreloadedId && oldPreloadedId !== conversationId) {
          await chatApi.deleteConversation(oldPreloadedId).catch((err) => {
            console.error('[Chat] 释放旧预加载会话失败:', err);
          });
        }
        return conversationId;
      })
      .catch((err) => {
        if (preloadVersionRef.current === version) {
          console.error('[Chat] 预加载会话失败:', err);
        }
        return null;
      });
    preloadRequestRef.current = { version, key, sourceId, promise: request };
    void request.finally(() => {
      if (preloadRequestRef.current?.version === version) {
        preloadRequestRef.current = null;
      }
    });
    return request;
  }, [preloadSettingsFor]);

  const sidebarConversationsRef = useRef<Conversation[]>([]);
  const sidebarConversations = useMemo(() => {
    const previous = sidebarConversationsRef.current;
    if (
      previous.length === conversations.length
      && previous.every((item, index) => {
        const next = conversations[index];
        return item.id === next.id
          && item.title === next.title
          && item.updatedAt === next.updatedAt
          && item.projectId === next.projectId
          && item.preloaded === next.preloaded
          && item.locallyOpened === next.locallyOpened;
      })
    ) {
      return previous;
    }
    sidebarConversationsRef.current = conversations;
    return conversations;
  }, [conversations]);

  // 过滤 + 分组会话列表 (项目分组 + 最近区; 颜色按全局排序位置稳定分配)
  const grouped = useMemo(() => {
    const visible = new Set(listedConversations);
    const sorted = sidebarConversations.filter((c) => sidebarConversationVisible(c, visible, activeId, search, sidebarProject)).sort((a, b) => b.updatedAt - a.updatedAt);
    const kw = search.trim().toLowerCase();
    const matched = sorted;
    const colorIndex = new Map<string, number>();
    matched.forEach((c, i) => colorIndex.set(c.id, i));
    const knownProject = new Set(projects.map((p) => p.project_id));
    const byProject = new Map<string, Conversation[]>();
    const recent: Conversation[] = [];
    for (const c of matched) {
      // 项目已删除但会话未解绑的兜底: 归入最近
      if (c.projectId && knownProject.has(c.projectId)) {
        const list = byProject.get(c.projectId) ?? [];
        list.push(c);
        byProject.set(c.projectId, list);
      } else {
        recent.push(c);
      }
    }
    // 搜索时只展示有匹配的分组; 非搜索时展示全部项目 (含空项目, 便于新建)
    const groups = projects
      .map((p) => ({ project: p, conversations: byProject.get(p.project_id) ?? [] }))
      .filter((g) => (!sidebarProject || g.project.project_id === sidebarProject) && (g.conversations.length > 0 || !kw));
    return { groups, recent, colorIndex, total: matched.length };
  }, [sidebarConversations, search, projects, listedConversations, sidebarProject, activeId]);

  // 创建本地草稿会话 (不切换选中, 供自动创建场景复用); projectId = 在项目下新建
  const createDraft = useCallback((projectId?: string): Conversation => {
    const existing = conversationsRef.current.find(
      (conversation) => conversation.id === '__draft__'
        && conversation.messages.length === 0
        && (conversation.projectId ?? null) === (projectId ?? null),
    );
    if (existing) return existing;
    const draft: Conversation = {
      id: '__draft__',
      title: '新对话',
      model: defaults?.default_model ?? DEFAULT_SETTINGS.model,
      messages: [],
      updatedAt: Math.round(Date.now() / 1000),
      loaded: true,
      projectId: projectId ?? null,
    };
    setConversations((prev) => {
      const prevDraft = prev.find((c) => c.id === '__draft__');
      // 仅复用同项目且不含报错消息的空草稿; 预加载失败残留消息时重新建立干净草稿
      if (prevDraft && prevDraft.messages.length === 0 && (prevDraft.projectId ?? null) === (projectId ?? null)) return prev;
      return [draft, ...prev.filter((c) => c.id !== '__draft__')];
    });
    return draft;
  }, [defaults]);

  // 新建会话并触发后端预加载; projectId = 在项目下新建
  const handleNew = useCallback((projectId?: string) => {
    if (!defaults) { toast('error', '整体默认模型尚未读取完成'); return; }
    const currentConversations = conversationsRef.current;
    const existing = currentConversations.find((conv) => (
      conv.preloaded
      && conv.messages.length === 0
      && (conv.projectId ?? null) === (projectId ?? null)
    ));
    if (existing) {
      pendingAttachmentsOwnerRef.current = '';
      setPendingAttachments([]);
      setActiveId(existing.id);
      composerRef.current?.clear();
      composerRef.current?.focus();
      return;
    }

    const abandoned = currentConversations.filter((conv) => conv.preloaded && conv.messages.length === 0);
    preloadVersionRef.current += 1;
    for (const conv of abandoned) {
      void chatApi.deleteConversation(conv.id).catch((err) => {
        console.error('[Chat] 释放未使用预加载会话失败:', err);
      });
    }
    if (abandoned.length > 0) {
      const abandonedIds = new Set(abandoned.map((conv) => conv.id));
      setConversations((prev) => prev.filter((conv) => !abandonedIds.has(conv.id)));
    }
    setDraftApprovalMode('user');
    draftRuntimeOverridesRef.current = {};
    pendingAttachmentsOwnerRef.current = '';
    setPendingAttachments([]);
    // 重置会话级草稿参数, 避免上一个会话的系统提示词或迭代设置串味带入新对话
    setSettings((prev) => ({
      ...prev,
      model: defaults.default_model,
      temperature: null,
      requestTemperature: undefined,
      commandHistoryEnabled: DEFAULT_SETTINGS.commandHistoryEnabled,
      defaultAgentPromptEnabled: DEFAULT_SETTINGS.defaultAgentPromptEnabled,
      maxIterations: DEFAULT_SETTINGS.maxIterations,
      systemPrompt: '',
    }));
    const draft = createDraft(projectId);
    setActiveId(draft.id);
    composerRef.current?.clear();
    composerRef.current?.focus();
  }, [createDraft, defaults]);

  // 草稿立即预加载; 未发送前变更构建设置时防抖刷新
  useEffect(() => {
    if (!active || active.messages.length > 0) return;
    if (active.id !== '__draft__' && !active.preloaded) return;
    const key = preloadKeyFor(active.projectId, active.model);
    if (active.preloaded && active.preloadKey === key) return;
    // 已上传附件时保留同一 ID 和文件, 首次发送由后端按指纹原地重建
    if (active.preloaded && pendingAttachments.length > 0) return;

    const delay = active.id === '__draft__' ? 0 : 250;
    const timer = window.setTimeout(() => {
      void startPreload(active, key);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [active, pendingAttachments.length, preloadKeyFor, startPreload]);

  // 删除会话 (调后端删除 + 本地移除)
  const handleDelete = useCallback(
    async (id: string) => {
      if (deletingIdsRef.current.has(id)) return;
      const conv = conversationsRef.current.find((c) => c.id === id);
      const title = conv?.title || id;
      if (!(await confirm(`确定删除会话 "${title}" 吗？`))) return;
      deletingIdsRef.current.add(id);
      try {
        if (id !== '__draft__') {
          try {
            await chatApi.deleteConversation(id);
          } catch (err) {
            toast('error', `删除会话失败: ${err instanceof Error ? err.message : String(err)}`);
            return;
          }
        }
        if (id === activeIdRef.current) {
          streamingMsgIdRef.current = null;
          generatingRef.current = false;
          setGenerating(false);
          if (mutationPendingRef.current === id) mutationPendingRef.current = null;
          pendingAttachmentsOwnerRef.current = '';
          setPendingAttachments([]);
        }
        setConversations((prev) => {
          const next = prev.filter((c) => c.id !== id);
          if (id === activeIdRef.current) {
            setActiveId(next[0]?.id ?? '');
          }
          return next;
        });
        useChatActivityStore.getState().removeConversation(id);
        setPendingUserInputs((prev) => {
          const next = { ...prev };
          delete next[id];
          return next;
        });
      } finally {
        deletingIdsRef.current.delete(id);
      }
    },
    [confirm]
  );

  // 新建项目 (绑定工作区文件夹, 后端校验路径存在且是目录)
  const handleCreateProject = useCallback(async (name: string, rootPath: string) => {
    const result = await chatApi.createProject(name, rootPath);
    if (!result.ok || !result.project) {
      throw new Error(result.error || '创建项目失败');
    }
    setProjects((prev) => [...prev, result.project as ProjectItem]);
  }, []);

  // 删除项目 (仅解绑会话归入"最近", 磁盘文件不动)
  const handleDeleteProject = useCallback(async (projectId: string) => {
    const project = projectsRef.current.find((p) => p.project_id === projectId);
    if (!(await confirm(`确定删除项目 "${project?.name ?? projectId}" 吗？\n其下会话将移入"最近", 磁盘文件不受影响。`))) return;
    try {
      const result = await chatApi.deleteProject(projectId);
      if (!result.ok) throw new Error(result.error || '服务拒绝删除项目');
    }
    catch (err) {
      toast('error', `删除项目失败: ${err instanceof Error ? err.message : String(err)}`);
      return;
    }
    setProjects((prev) => prev.filter((p) => p.project_id !== projectId));
    setConversations((prev) => prev.map((c) => (c.projectId === projectId ? { ...c, projectId: null } : c)));
    if (directoryFilters.current.project_id === projectId) {
      setSidebarProject('');
    } else {
      try { await refreshHistorySidebar(); }
      catch (error) { setPagingError(`项目已删除, 侧栏刷新失败: ${error instanceof Error ? error.message : String(error)}`); }
    }
  }, [confirm, refreshHistorySidebar]);

  // 会话改绑项目 (null = 移出项目归入"最近"; 仅影响之后的工具调用)
  const handleMoveConversation = useCallback(async (projectId: string | null) => {
    const cid = movingConvId;
    if (!cid) return;
    setMovingConvId(null);
    try {
      const result = await chatApi.setConversationProject(cid, projectId);
      if (!result.ok) throw new Error(result.error || '服务拒绝移动会话');
      updateConversation(cid, (c) => ({ ...c, projectId }));
    } catch (err) {
      console.error('[Chat] 会话改绑项目失败:', err);
      toast('error', `移动会话失败: ${err instanceof Error ? err.message : String(err)}`);
      return;
    }
    try { await refreshHistorySidebar(); }
    catch (error) { setPagingError(`会话已移动, 侧栏刷新失败: ${error instanceof Error ? error.message : String(error)}`); }
  }, [movingConvId, updateConversation, refreshHistorySidebar]);

  // 发送消息
  const handleSend = useCallback(async (rawContent: string) => {
    const content = rawContent.trim();
    const currentAttachments = pendingAttachmentsRef.current;
    const currentSettings = settingsRef.current;
    const currentModelsDetail = modelsDetailRef.current;
    if ((!content && currentAttachments.length === 0) || generatingRef.current || !modelReadyRef.current || bindingMutations.current.has(activeIdRef.current)) return;
    if (currentAttachments.some((attachment) => attachmentCapabilityBlocked(attachment.type, currentModelsDetail[currentSettings.model]))) {
      toast('warning', '当前模型未启用图像与视频输入, 请切换模型或移除媒体附件');
      return;
    }

    // 无选中会话时自动创建草稿
    let targetConv = activeRef.current;
    if (!targetConv) {
      targetConv = createDraft();
      setActiveId(targetConv.id);
    }

    const atts = currentAttachments.length > 0 ? [...currentAttachments] : undefined;
    const nextTurnIndex = targetConv.messages.reduce(
      (maximum, message) => Math.max(maximum, message.turnIndex ?? -1),
      -1,
    ) + 1;
    const userMsg: ChatMessage = {
      id: genId(),
      role: 'user',
      content,
      timestamp: Date.now(),
      attachments: atts,
      turnIndex: nextTurnIndex,
    };
    const assistantId = genId();
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      timestamp: Date.now(),
      streaming: true,
      turnIndex: nextTurnIndex,
      activeVariant: 0,
      variantCount: 0,
    };

    // 乐观更新: 先写入用户消息 + 占位 assistant 消息, 并立即滚回底部跟随
    const isDraft = targetConv.id === '__draft__';
    const convId = isDraft ? '__draft__' : targetConv.id;
    stopRequestedRef.current = false;
    mutationPendingRef.current = convId;
    updateConversation(convId, (c) => ({
      ...c,
      title: c.messages.length === 0 ? deriveTitle(content) : c.title,
      messages: [...c.messages, userMsg, assistantMsg],
      updatedAt: Math.round(Date.now() / 1000),
    }));
    composerRef.current?.clear();
    pendingAttachmentsOwnerRef.current = '';
    setPendingAttachments([]);
    generatingRef.current = true;
    setGenerating(true);
    useChatActivityStore.getState().markGenerating(convId);
    streamingMsgIdRef.current = assistantId;
    messageScroll.scrollToBottom();

    // 草稿或设置已变化的空会话: 等待对应预加载完成
    let realConvId = convId;
    const preloadKey = preloadKeyFor(targetConv.projectId, targetConv.model);
    const shouldRefreshPreload = isDraft || (
      targetConv.preloaded
      && targetConv.preloadKey !== preloadKey
      && !atts
    );
    if (shouldRefreshPreload) {
      try {
        const preloadedId = await startPreload(targetConv, preloadKey);
        if (!preloadedId) throw new Error('后端未能完成会话预加载');
        realConvId = preloadedId;
        useChatActivityStore.getState().migrateId(convId, realConvId);
        if (mutationPendingRef.current === convId) mutationPendingRef.current = realConvId;
      } catch (err) {
        console.error('[Chat] 预加载会话失败:', err);
        updateConversation(convId, (c) => ({
          ...c,
          messages: c.messages.map((m) =>
            m.id === assistantId
              ? { ...m, content: `[预加载会话失败] ${err instanceof Error ? err.message : String(err)}`, streaming: false }
              : m
          ),
        }));
        if (activeIdRef.current === convId) {
          streamingMsgIdRef.current = null;
          generatingRef.current = false;
          setGenerating(false);
        }
        useChatActivityStore.getState().markIdle(convId, { notifyUnread: false });
        if (mutationPendingRef.current === convId) mutationPendingRef.current = null;
        return;
      }
    }

    if (stopRequestedRef.current) {
      if (mutationPendingRef.current === realConvId || mutationPendingRef.current === convId) {
        mutationPendingRef.current = null;
      }
      return;
    }

    try {
      const currentApprovalMode = draftApprovalModeRef.current;
      const requestedWorkspaceMode =
        targetConv.projectId && workspaceModeRef.current === 'worktree' ? 'worktree' : 'shared';
      if (requestedWorkspaceMode === 'worktree') {
        setWorkspaceMode('shared');
      }
      const sendResult = await chatApi.send(
        realConvId,
        content,
        settingsThinkRef.current,
        atts,
        {
          ...preloadSettingsFor(targetConv.projectId, targetConv.model),
          ...(isDraft || targetConv.preloaded ? {} : { temperature: undefined }),
          ...((isDraft || targetConv.preloaded)
            && (currentApprovalMode !== 'user' || pluginsRef.current.some((plugin) => plugin.name === 'permissions' && plugin.enabled))
            ? { approvalMode: currentApprovalMode } : {}),
        },
        targetConv.model ?? currentSettings.model,
        requestedWorkspaceMode === 'worktree' ? { workspace_mode: 'worktree' } : undefined,
      );
      updateConversation(realConvId, (conversation) => ({
        ...conversation,
        preloaded: false,
        locallyOpened: true,
        preloadKey: undefined,
        messages: conversation.messages.map((message) => (
          message.id === assistantId || message.id === userMsg.id
            ? {
                ...message,
                turnIndex: sendResult.turn_index,
                turnId: sendResult.turn_id,
                ...(message.id === userMsg.id && sendResult.worktree_id
                  ? { worktreeId: sendResult.worktree_id }
                  : {}),
              }
            : message
        )),
      }));
      // 流式内容经 WS 推送, 此处仅等待发送确认
    } catch (err) {
      console.error('[Chat] 发送失败:', err);
      void chatApi.getModel(realConvId).then((binding) => applyModelBinding(realConvId, binding.model)).catch(() => undefined);
      updateConversation(realConvId, (c) => ({
        ...c,
        messages: c.messages.map((m) =>
          m.id === assistantId
            ? { ...m, content: `[发送失败] ${err instanceof Error ? err.message : String(err)}`, streaming: false }
            : m
        ),
      }));
      if (activeIdRef.current === realConvId) {
        streamingMsgIdRef.current = null;
        generatingRef.current = false;
        setGenerating(false);
      }
      useChatActivityStore.getState().markIdle(realConvId, { notifyUnread: false });
    } finally {
      if (mutationPendingRef.current === realConvId || mutationPendingRef.current === convId) {
        mutationPendingRef.current = null;
      }
    }
  }, [updateConversation, createDraft, preloadKeyFor, preloadSettingsFor, startPreload, applyModelBinding, messageScroll]);

  // 选择文件
  const handleFileSelect = useCallback(async (e: React.ChangeEvent<HTMLInputElement>) => {
    const inputEl = e.target;
    const files = inputEl.files ? Array.from(inputEl.files) : [];
    // 无论前置校验是否通过, 都立即清空 input.value, 避免无法重选同名文件
    inputEl.value = '';
    if (!files.length) return;
    if (!modelReady || bindingMutations.current.has(activeIdRef.current)) {
      toast('warning', '会话模型尚未就绪, 请稍后再上传附件');
      return;
    }

    // 上传需要预分配的真实 ID, 但此时仍不持久化正式会话
    let targetConv = active;
    if (!targetConv) {
      targetConv = createDraft();
      setActiveId(targetConv.id);
    }
    const preloadKey = preloadKeyFor(targetConv.projectId, targetConv.model);
    const needsPreload = targetConv.id === '__draft__' || (
      targetConv.preloaded
      && targetConv.preloadKey !== preloadKey
      && pendingAttachments.length === 0
    );
    if (needsPreload) {
      try {
        const conversationId = await startPreload(targetConv, preloadKey);
        if (!conversationId) throw new Error('后端未能完成会话预加载');
        targetConv = {
          ...targetConv,
          id: conversationId,
          preloaded: true,
          preloadKey,
        };
      } catch (err) {
        console.error('[Chat] 预加载会话失败:', err);
        toast('error', '预加载会话失败, 无法上传文件');
        return;
      }
    }

    const uploadTargetId = targetConv.id;
    for (const file of files) {
      if (activeIdRef.current !== uploadTargetId) break;
      if (attachmentCapabilityBlocked(file.type, modelsDetail[settings.model])) {
        toast('warning', `当前模型未启用图像与视频输入 (${file.name})`);
        continue;
      }
      const limitMiB = /^(image|video)\//.test(file.type) ? 32 : 10;
      if (file.size > limitMiB * 1024 * 1024) {
        toast('warning', `文件 ${file.name} 超过 ${limitMiB} MiB 限制`);
        continue;
      }
      try {
        const reader = new FileReader();
        const base64 = await new Promise<string>((resolve, reject) => {
          reader.onload = () => resolve((reader.result as string).split(',')[1]);
          reader.onerror = () => reject(new Error(`无法读取 ${file.name}`));
          reader.onabort = () => reject(new Error(`已取消读取 ${file.name}`));
          reader.readAsDataURL(file);
        });
        const result = await chatApi.uploadFile(uploadTargetId, file.name, base64);
        if (!result.ok) throw new Error(result.error || '上传失败');
        if (activeIdRef.current !== uploadTargetId) break;
        pendingAttachmentsOwnerRef.current = uploadTargetId;
        setPendingAttachments((prev) => [...prev, {
          name: result.file_name,
          url: result.file_url,
          type: result.file_type,
        }]);
      } catch (err) {
        console.error('[Chat] 上传失败:', err);
        toast('error', `上传 ${file.name} 失败: ${err instanceof Error ? err.message : String(err)}`);
      }
    }
  }, [active, pendingAttachments.length, createDraft, preloadKeyFor, startPreload, modelsDetail, settings.model, modelReady]);

  // 移除待发送附件
  const removeAttachment = useCallback((index: number) => {
    setPendingAttachments((prev) => prev.filter((_, i) => i !== index));
  }, []);

  // Retry: 重试最后一轮
  const handleRetry = useCallback(async () => {
    const currentActive = activeRef.current;
    if (!currentActive || currentActive.id === '__draft__' || currentActive.preloaded || generatingRef.current || bindingMutations.current.has(currentActive.id) || bindingPendingRef.current.has(currentActive.id) || bindingProblemRef.current) return;
    const previousAssistant = currentActive.messages[currentActive.messages.length - 1];
    if (!previousAssistant || previousAssistant.role !== 'assistant') return;
    flushStreamingDeltas();
    const preservedVariants = previousAssistant.variants?.length
      ? previousAssistant.variants
      : [{
        variantIndex: previousAssistant.activeVariant ?? 0,
        content: previousAssistant.content,
        thinking: previousAssistant.thinking,
        toolCalls: previousAssistant.toolCalls ?? [],
        segments: previousAssistant.segments,
        contextStats: previousAssistant.contextStats,
        outputFiles: previousAssistant.outputFiles,
        responseMetadata: previousAssistant.responseMetadata,
      }];
    const assistantId = genId();
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      timestamp: Date.now(),
      streaming: true,
      turnIndex: previousAssistant.turnIndex,
      variants: preservedVariants,
      activeVariant: previousAssistant.activeVariant,
      variantCount: previousAssistant.variantCount ?? preservedVariants.length,
    };
    updateConversation(currentActive.id, (conversation) => ({
      ...conversation,
      messages: [...conversation.messages.slice(0, -1), assistantMsg],
      updatedAt: Math.round(Date.now() / 1000),
    }));
    streamingMsgIdRef.current = assistantId;
    generatingRef.current = true;
    setGenerating(true);
    useChatActivityStore.getState().markGenerating(currentActive.id);
    mutationPendingRef.current = currentActive.id;
    try {
      const result = await chatApi.retry(currentActive.id, settingsThinkRef.current, currentActive.model);
      if (result.ok) {
        updateStreamingMessage((message) => ({
          ...message,
          turnIndex: result.turn_index,
          activeVariant: result.variant_index,
        }), currentActive.id);
      } else {
        throw new Error(result.error || '重试失败');
      }
    } catch (err) {
      console.error('[Chat] 重试失败:', err);
      void chatApi.getModel(currentActive.id).then((binding) => applyModelBinding(currentActive.id, binding.model)).catch(() => undefined);
      updateConversation(currentActive.id, (conversation) => ({
        ...conversation,
        messages: [...conversation.messages.slice(0, -1), previousAssistant],
      }));
      if (activeIdRef.current === currentActive.id) {
        streamingMsgIdRef.current = null;
        generatingRef.current = false;
        setGenerating(false);
      }
      useChatActivityStore.getState().markIdle(currentActive.id, { notifyUnread: false });
      toast('error', `重试失败: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      if (mutationPendingRef.current === currentActive.id) mutationPendingRef.current = null;
    }
  }, [flushStreamingDeltas, updateConversation, updateStreamingMessage, applyModelBinding]);

  const handleSelectVariant = useCallback(async (turnIndex: number, variantIndex: number) => {
    const currentActive = activeRef.current;
    if (!currentActive || currentActive.id === '__draft__' || currentActive.preloaded || generatingRef.current || variantBusyRef.current) return;
    variantBusyRef.current = true;
    try {
      const result = await chatApi.selectVariant(currentActive.id, turnIndex, variantIndex);
      const turn = result.turn;
      const selected = turn.variants.find(
        (variant) => variant.variant_index === turn.active_variant,
      );
      if (!selected) throw new Error('后端未返回选中的回复版本');
      updateConversation(currentActive.id, (conversation) => ({
        ...conversation,
        messages: conversation.messages.map((message) => (
          message.role === 'assistant' && message.turnIndex === turnIndex
            ? {
              ...message,
              content: variantAnswer(selected),
              thinking: selected.thinking ?? undefined,
              toolCalls: selected.tool_calls,
              segments: convertSegments(selected),
              activeVariant: turn.active_variant,
              variantCount: turn.variant_count,
              variantIndices: turn.variants.map((variant) => variant.variant_index),
              variants: turn.variants.map(convertVariant),
              contextStats: selected.context_stats,
              outputFiles: selected.output_files,
              responseMetadata: selected.response_metadata,
            }
            : message
        )),
      }));
    } catch (err) {
      console.error('[Chat] 切换回复版本失败:', err);
      toast('error', `切换回复版本失败: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      variantBusyRef.current = false;
    }
  }, [updateConversation]);

  // Fork: 从指定轮次创建新会话
  const handleFork = useCallback(async (turnIndex: number) => {
    const currentActive = activeRef.current;
    if (!currentActive || currentActive.id === '__draft__' || currentActive.preloaded || forkingRef.current) return;
    forkingRef.current = true;
    try {
      let result: Awaited<ReturnType<typeof chatApi.fork>>;
      try {
        result = await chatApi.fork(currentActive.id, turnIndex);
        if (!result.ok || !result.conversation_id) throw new Error('服务未返回新分支');
      } catch (err) {
        toast('error', `Fork 失败: ${err instanceof Error ? err.message : String(err)}`);
        return;
      }
      const id = result.conversation_id;
      pendingAttachmentsOwnerRef.current = '';
      setPendingAttachments([]);
      setConversations((current) => [{ ...currentActive, id, title: `${currentActive.title} (分支)`,
        messages: [], loaded: false, locallyOpened: true, updatedAt: Date.now() / 1000 }, ...current.filter((item) => item.id !== id)]);
      setActiveId(id);
      try {
        const { conversations: items } = await chatApi.getConversation(id);
        if (!items.some((item) => item.conversation_id === id)) throw new Error('新分支暂时不可读取');
        mergeHistoryItems(items);
      } catch (error) { setPagingError(`分支已创建 (${id}), 读取失败: ${error instanceof Error ? error.message : String(error)}`); }
      try { await refreshHistorySidebar(); }
      catch (error) { setPagingError(`分支已创建 (${id}), 侧栏刷新失败: ${error instanceof Error ? error.message : String(error)}`); }
    } finally {
      forkingRef.current = false;
    }
  }, [refreshHistorySidebar, mergeHistoryItems]);

  // 删除模型配置
  const handleDeleteModel = useCallback(async (name: string) => {
    if (!(await confirm(`确定删除模型配置 "${name}" 吗？`))) return;
    try {
      const result = await chatApi.deleteModel(name);
      if (result.ok) {
        await handleModelSaved();
      } else {
        toast('error', result.error || '删除失败');
      }
    } catch (err) {
      console.error('[Chat] 删除模型失败:', err);
      toast('error', `删除模型失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }, [handleModelSaved, confirm]);

  // 停止生成 (调用后端取消 + 解除前端流式标记)
  const handleAnswerUserInput = useCallback(async (answerValue: string) => {
    const answer = answerValue.trim();
    if (!active || !activePendingUserInput || !answer || answeringRequestId) return;
    const requestId = activePendingUserInput.requestId;
    setAnsweringRequestId(requestId);
    try {
      await chatApi.answerAskUser(active.id, requestId, answer);
      const remainingInputs = (pendingUserInputsRef.current[active.id] ?? []).filter(
        (item) => item.requestId !== requestId,
      );
      useChatActivityStore.getState().setWaitingUser(active.id, remainingInputs.length > 0);
      setPendingUserInputs((prev) => ({
        ...prev,
        [active.id]: (prev[active.id] ?? []).filter((item) => item.requestId !== requestId),
      }));
      setPendingUserAnswers((prev) => {
        const next = { ...prev };
        delete next[requestId];
        return next;
      });
    } catch (err) {
      console.error('[Chat] 提交工具回答失败:', err);
      toast('error', `提交回答失败: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setAnsweringRequestId(null);
    }
  }, [active, activePendingUserInput, answeringRequestId]);

  const pendingUserInputsRef = useRef(pendingUserInputs);
  pendingUserInputsRef.current = pendingUserInputs;

  const handleStop = useCallback(async () => {
    const currentActive = activeRef.current;
    stopRequestedRef.current = true;
    flushStreamingDeltas();
    if (currentActive && currentActive.id !== '__draft__') {
      try {
        await chatApi.cancel(currentActive.id);
      } catch (err) {
        console.error('[Chat] 取消生成失败:', err);
      }
    }
    generatingRef.current = false;
    setGenerating(false);
    if (currentActive) {
      useChatActivityStore.getState().markIdle(currentActive.id, { notifyUnread: false });
    }
    if (currentActive) {
      const pendingIds = new Set(
        (pendingUserInputsRef.current[currentActive.id] ?? []).map((item) => item.requestId),
      );
      setPendingUserAnswers((answers) => Object.fromEntries(
        Object.entries(answers).filter(([requestId]) => !pendingIds.has(requestId)),
      ));
      setPendingUserInputs((prev) => ({ ...prev, [currentActive.id]: [] }));
    }
    streamingMsgIdRef.current = null;
    if (currentActive) {
      updateConversation(currentActive.id, (c) => ({
        ...c,
        messages: c.messages.map((m) => (m.streaming ? { ...m, streaming: false } : m)),
      }));
    }
  }, [flushStreamingDeltas, updateConversation]);

  // 切换插件聚合启停
  const togglePlugin = useCallback(async (name: string, enabled: boolean) => {
    try {
      const result = await chatApi.setPluginEnabled(name, enabled);
      setPlugins((prev) => prev.map((p) => (p.name === name ? { ...p, enabled } : p)));
      if (result.applied === false) {
        toast('warning', `插件配置已保存, 但有 ${result.failed || 0} 个活跃会话应用失败`);
      }
    } catch (err) {
      console.error('[Chat] 切换插件失败:', err);
      toast('error', `切换插件失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }, []);

  // 切换插件内单项能力独立启停 (双层模型: 能力生效 = 插件启用 ∧ 独立启用)
  const toggleCapability = useCallback(
    async (pluginName: string, kind: CapabilityKind, capName: string, enabled: boolean) => {
      try {
        const result = await chatApi.setPluginCapability(pluginName, kind, capName, enabled);
        setPlugins((prev) =>
          prev.map((p) =>
            p.name === pluginName
              ? {
                  ...p,
                  capabilities: {
                    ...p.capabilities,
                    [kind]: p.capabilities[kind].map((c) => (c.name === capName ? { ...c, enabled } : c)),
                  },
                }
              : p
          )
        );
        if (result.applied === false) {
          toast('warning', `能力配置已保存, 但有 ${result.failed || 0} 个活跃会话应用失败`);
        }
      } catch (err) {
        console.error('[Chat] 切换能力失败:', err);
        toast('error', `切换能力失败: ${err instanceof Error ? err.message : String(err)}`);
      }
    },
    []
  );

  const handlePluginConfigSaved = useCallback(() => {
    setPluginConfigRevision((revision) => revision + 1);
  }, []);

  useEffect(() => {
    if (!generating) {
      turnStartedAtRef.current = null;
      setElapsedLabel('');
      return;
    }
    const startedAt = turnStartedAtRef.current ?? Date.now();
    turnStartedAtRef.current = startedAt;
    const formatElapsed = (ms: number) => {
      const secs = Math.max(1, Math.floor(ms / 1000));
      if (secs < 60) return `${secs}秒`;
      return `${Math.floor(secs / 60)}分钟`;
    };
    setElapsedLabel(formatElapsed(Date.now() - startedAt));
    const timer = window.setInterval(() => {
      setElapsedLabel(formatElapsed(Date.now() - startedAt));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [generating]);

  const hasBackgroundActivity = useChatActivityStore((state) => (
    Object.keys(state.generatingIds).some((id) => id !== '__draft__' && id !== activeId)
    || Object.keys(state.waitingUserIds).some((id) => id !== '__draft__' && id !== activeId)
  ));

  const applyServerStates = useCallback((states: { generating: string[]; waiting_user: string[] }) => {
    const pendingId = mutationPendingRef.current;
    const storeState = useChatActivityStore.getState();
    // 刚发送的消息若还在等待 POST /api/chat/send 落盘, 避免 immediate 轮询抢先判为结束
    const generating = (
      pendingId
      && pendingId !== '__draft__'
      && storeState.generatingIds[pendingId]
      && !states.generating.includes(pendingId)
    ) ? [...states.generating, pendingId] : states.generating;
    const isHidden = typeof document !== 'undefined' && document.hidden;
    const newlyCompleted = storeState.syncServerStates({
      generating,
      waiting_user: states.waiting_user,
    }, {
      activeId: activeIdRef.current,
      isHidden,
    });
    for (const cid of newlyCompleted) {
      if (cid !== activeIdRef.current) {
        const conv = conversationsRef.current.find((item) => item.id === cid);
        toast('info', `「${conv?.title || '后台对话'}」已回复完成`);
      }
    }
  }, []);

  // 服务可用时拉取一次全量正在回复/待确认状态, 补全非当前激活会话的指示器
  useEffect(() => {
    if (backendOk !== true) return;
    const controller = new AbortController();
    void chatApi.listConversationStates(controller.signal)
      .then((states) => {
        if (!controller.signal.aborted) applyServerStates(states);
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [backendOk, applyServerStates]);

  // 存在后台生成或待确认的会话时轻轮询状态端点, 及时切换完成提示点
  useEffect(() => {
    if (backendOk !== true || !hasBackgroundActivity) return;
    const poll = startVisiblePoll(
      (signal) => chatApi.listConversationStates(signal).then(applyServerStates),
      { interval: 2000, immediate: true },
    );
    return () => poll.stop();
  }, [backendOk, hasBackgroundActivity, applyServerStates]);

  // 切回页面或切到目标会话时清除当前会话的未读完成提示
  useEffect(() => {
    if (activeId && typeof document !== 'undefined' && !document.hidden) {
      useChatActivityStore.getState().clearUnread(activeId);
    }
    const onVisibilityChange = () => {
      if (!document.hidden && activeIdRef.current) {
        useChatActivityStore.getState().clearUnread(activeIdRef.current);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [activeId]);

  const refreshChatBar = useCallback(async (signal?: AbortSignal) => {
    try {
      const conversation = activeId && activeId !== '__draft__' ? activeId : '';
      const params = { conversation, model: settings.model };
      const [barRes, dockRes, sidebarRes] = await Promise.all([
        chatPluginFrontendApi.getSlot('chat-bar', params, signal),
        chatPluginFrontendApi.getSlot('chat-dock', params, signal),
        chatPluginFrontendApi.getSlot('chat-sidebar', params, signal),
      ]);
      if (!signal?.aborted) {
        setChatBarItems(barRes.items || []);
        setChatDockItems(dockRes.items || []);
        setChatSidebarItems(sidebarRes.items || []);
      }
    } catch (error) {
      if (!signal?.aborted) console.error('[Chat] 读取插件前端状态失败:', error);
    }
  }, [activeId, settings.model]);

  refreshChatBarRef.current = () => {
    void refreshChatBar();
  };

  const refreshSubagents = useCallback(async (targetId?: string) => {
    const cid = targetId ?? activeIdRef.current;
    const conv = conversationsRef.current.find((c) => c.id === cid);
    if (!cid || cid === '__draft__' || conv?.preloaded || backendOk === false) {
      setSubagentSummary({ agents: [], shellJobs: [], loading: false });
      return;
    }
    setSubagentSummary((prev) => ({ ...prev, loading: true }));
    try {
      const res = await chatApi.listSubagents(cid, 30);
      if (activeIdRef.current !== cid) return;
      setSubagentSummary({
        agents: res.agents || [],
        shellJobs: res.shell_jobs || [],
        loading: false,
      });
    } catch {
      if (activeIdRef.current === cid) {
        setSubagentSummary((prev) => ({ ...prev, loading: false }));
      }
    }
  }, [backendOk]);

  refreshSubagentsRef.current = () => {
    void refreshSubagents();
  };

  useEffect(() => {
    setSelectedSubagentId(null);
    setWorkspaceMode('shared');
    void refreshSubagents(activeId);
  }, [activeId, refreshSubagents]);

  const activeSubagentCount = useMemo(
    () =>
      subagentSummary.agents.filter(
        (a) => a.status === 'running' || a.status === 'queued' || a.status === 'cancelling',
      ).length,
    [subagentSummary.agents],
  );
  const attentionSubagentCount = useMemo(
    () => subagentSummary.agents.filter((a) => a.status === 'needs_attention').length,
    [subagentSummary.agents],
  );

  useEffect(() => {
    const cid = activeId;
    if (!cid || cid === '__draft__' || active?.preloaded || backendOk === false) return;
    const panelOpen = rightSidebarOpen && activeSidebarPlugin === '__host__:subagents';
    if (!panelOpen && activeSubagentCount === 0) return;
    const timer = window.setInterval(() => {
      void refreshSubagents(cid);
    }, 2500);
    return () => window.clearInterval(timer);
  }, [activeId, active?.preloaded, backendOk, rightSidebarOpen, activeSidebarPlugin, activeSubagentCount, refreshSubagents]);

  useEffect(() => {
    if (backendUnavailable || !pluginsLoaded || (!defaultsLoaded && !activeId)) return;
    const controller = new AbortController();
    void refreshChatBar(controller.signal);
    return () => controller.abort();
  }, [backendUnavailable, pluginsLoaded, defaultsLoaded, activeId, refreshChatBar, plugins, pluginConfigRevision]);

  const handlePauseSubagent = useCallback(async (agentId: string) => {
    const cid = activeIdRef.current;
    if (!cid || cid === '__draft__') return;
    try {
      await chatApi.pauseSubagent(cid, agentId);
      toast('success', '已暂停子代理并通知主智能体');
      await refreshSubagents(cid);
    } catch (error) {
      toast('error', `暂停子代理失败: ${error instanceof Error ? error.message : String(error)}`);
    }
  }, [refreshSubagents]);

  const handleManageSubagentRun = useCallback(async (
    runId: string,
    action: 'resume' | 'authorize_retry',
    opts?: { stepId?: string; agentId?: string },
  ) => {
    const cid = activeIdRef.current;
    if (!cid || cid === '__draft__') return;
    try {
      await chatApi.manageRun(cid, runId, action, opts?.stepId, opts?.agentId);
      toast('success', action === 'authorize_retry' ? '已授权重试，可继续恢复执行' : '已触发子代理恢复');
      await refreshSubagents(cid);
    } catch (error) {
      toast('error', `操作失败: ${error instanceof Error ? error.message : String(error)}`);
    }
  }, [refreshSubagents]);

  const handleOpenSubagent = useCallback((agentId?: string) => {
    setSelectedSubagentId(agentId ?? null);
    setActiveSidebarPlugin('__host__:subagents');
    setRightSidebarOpen(true);
    void refreshSubagents();
  }, [refreshSubagents]);

  const activeTurnMeta = useMemo(() => {
    const msgs = active?.messages ?? [];
    for (let i = msgs.length - 1; i >= 0; i -= 1) {
      const msg = msgs[i];
      if (msg.turnId !== undefined) {
        return {
          turnId: msg.turnId,
          variantIndex: msg.activeVariant ?? 0,
        };
      }
    }
    return null;
  }, [active?.messages]);

  const handleSteer = useCallback(async (text: string) => {
    const cid = activeIdRef.current;
    if (!cid || cid === '__draft__' || !activeTurnMeta) {
      throw new Error('当前轮次尚未建立，无法补充指令');
    }
    const clientMessageId =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    try {
      const res = await chatApi.steer(cid, {
        expected_turn_id: activeTurnMeta.turnId,
        expected_variant_index: activeTurnMeta.variantIndex,
        client_message_id: clientMessageId,
        text,
      });
      const optimistic: TurnInputItem = {
        input_id: res.input_id,
        turn_id: res.turn_id,
        variant_index: res.variant_index,
        kind: res.kind,
        text: res.text,
        status: res.status,
      };
      updateConversation(cid, (conv) => {
        const messages = [...conv.messages];
        let targetIdx = messages.findIndex(
          (m) => m.role === 'user' && m.turnId === res.turn_id,
        );
        if (targetIdx < 0) {
          for (let i = messages.length - 1; i >= 0; i -= 1) {
            if (messages[i].role === 'user') {
              targetIdx = i;
              break;
            }
          }
        }
        if (targetIdx >= 0) {
          const prevInputs = messages[targetIdx].turnInputs ?? [];
          if (!prevInputs.some((inp) => inp.input_id === optimistic.input_id)) {
            messages[targetIdx] = {
              ...messages[targetIdx],
              turnInputs: [...prevInputs, optimistic],
            };
          }
        }
        return { ...conv, messages };
      });
      toast('success', '已向当前运行轮次发送补充指令');
    } catch (err) {
      if (err instanceof ChatRequestError && err.code === 'turn_conflict') {
        toast('warning', '当前轮次已结束，可直接发送新消息');
      } else {
        toast('error', `发送补充指令失败: ${err instanceof Error ? err.message : String(err)}`);
      }
      throw err;
    }
  }, [activeTurnMeta, updateConversation]);

  const hasRealConversation = Boolean(active && active.id !== '__draft__' && !active.preloaded);

  const hostPanels = useMemo<HostSidebarPanel[]>(() => {
    if (!hasRealConversation || !active) return [];
    const badgeCount = attentionSubagentCount || activeSubagentCount;
    const subagentsBadge = badgeCount > 0 ? String(badgeCount) : undefined;
    return [
      {
        id: '__host__:subagents',
        title: '子代理与后台任务',
        description: '查看上下文、步骤、人工授权与安全暂停',
        icon: 'bot',
        badge: subagentsBadge,
        badgeTone: attentionSubagentCount > 0 ? 'orange' : activeSubagentCount > 0 ? 'accent' : 'neutral',
        render: () => (
          <ChatSubagentsPanel
            conversationId={active.id}
            agents={subagentSummary.agents}
            shellJobs={subagentSummary.shellJobs}
            loading={subagentSummary.loading}
            selectedAgentId={selectedSubagentId}
            onSelectAgent={setSelectedSubagentId}
            onRefresh={() => refreshSubagents(active.id)}
            onPauseAgent={handlePauseSubagent}
            onManageRun={handleManageSubagentRun}
          />
        ),
      },
      {
        id: '__host__:changes',
        title: '文件变更与审查',
        description: '按任务查看改动、安全撤销、Git 差异与 Worktree',
        icon: 'git-compare',
        render: () => (
          <ChatWorkspaceChangesPanel
            conversationId={active.id}
            canUseWorktree={Boolean(active.projectId)}
            onToast={(message, tone = 'info') => toast(tone, message)}
          />
        ),
      },
    ];
  }, [
    hasRealConversation,
    active,
    attentionSubagentCount,
    activeSubagentCount,
    subagentSummary,
    selectedSubagentId,
    refreshSubagents,
    handlePauseSubagent,
    handleManageSubagentRun,
  ]);

  useEffect(() => {
    const validPluginKeys = new Set<string>();
    for (const item of chatSidebarItems) {
      if (item.sidebar_panels && item.sidebar_panels.length > 0) {
        item.sidebar_panels.forEach((panel, idx) => {
          validPluginKeys.add(`${item.plugin}:${panel.id || idx}`);
        });
      }
      validPluginKeys.add(item.plugin);
    }
    const validHostKeys = new Set(hostPanels.map((panel) => panel.id));
    if (hostPanels.length === 0 && chatSidebarItems.length === 0) {
      setRightSidebarOpen(false);
      setActiveSidebarPlugin(null);
    } else if (
      activeSidebarPlugin
      && !validHostKeys.has(activeSidebarPlugin)
      && !validPluginKeys.has(activeSidebarPlugin)
    ) {
      setActiveSidebarPlugin(null);
    }
  }, [hostPanels, chatSidebarItems, activeSidebarPlugin]);

  const handlePluginFrontendAction = useCallback(
    async (
      pluginName: string,
      action: string,
      params: Record<string, unknown>,
      slot: PluginFrontendSlotName = 'chat-bar',
    ) => {
      try {
        const conversation = activeId && activeId !== '__draft__' ? activeId : '';
        const res = await chatPluginFrontendApi.invokeAction(pluginName, {
          action,
          params,
          slot,
          conversation,
          model: settings.model,
        });
        const updateSlotState = (prev: PluginFrontendPluginItem[]) =>
          prev.map((item) => (item.plugin === pluginName ? { ...item, data: res.data, error: res.data_error } : item));
        if (slot === 'chat-bar') setChatBarItems(updateSlotState);
        else if (slot === 'chat-dock') setChatDockItems(updateSlotState);
        else if (slot === 'chat-sidebar') setChatSidebarItems(updateSlotState);
        if (res.message) toast('success', res.message);
        void refreshChatBar();
      } catch (err) {
        toast('error', `执行插件操作失败: ${err instanceof Error ? err.message : String(err)}`);
      }
    },
    [activeId, settings.model, refreshChatBar],
  );

  const handleBack = useCallback(() => navigate('/'), [navigate]);
  const openSettings = useCallback(() => setSettingsOpen(true), []);
  const noop = useCallback(() => undefined, []);
  const toggleSidebar = useCallback(() => {
    const mobile = typeof window !== 'undefined' && window.matchMedia('(max-width: 767px)').matches;
    if (mobile) setMobileList((value) => !value);
    else setListOpen((value) => !value);
  }, []);
  const selectConversation = useCallback((id: string) => {
    useChatActivityStore.getState().clearUnread(id);
    setActiveId(id);
    setMobileList(false);
  }, []);
  const startNewConversation = useCallback((projectId?: string) => {
    handleNew(projectId);
    setMobileList(false);
  }, [handleNew]);
  const handleNewDefault = useCallback(() => startNewConversation(), [startNewConversation]);
  const loadConversationPageRef = useRef(loadConversationPage);
  loadConversationPageRef.current = loadConversationPage;
  const handleLoadMore = useCallback(() => { void loadConversationPageRef.current(); }, []);
  const handleToggleProject = useCallback((projectId: string) => {
    setCollapsedProjects((prev) => ({ ...prev, [projectId]: !prev[projectId] }));
  }, []);
  const openProjectDialog = useCallback(() => setProjectDialogOpen(true), []);
  const handleDeleteProjectAction = useCallback((projectId: string) => void handleDeleteProject(projectId), [handleDeleteProject]);
  const handleDeleteConversation = useCallback((id: string) => void handleDelete(id), [handleDelete]);
  const handleMoveOpen = useCallback((id: string) => setMovingConvId(id), []);
  const handlePromptClick = useCallback((text: string) => {
    composerRef.current?.setText(text);
    composerRef.current?.focus();
  }, []);
  const handleLoadOlder = useCallback(() => {
    if (activeRef.current) void loadOlder(activeRef.current);
  }, [loadOlder]);
  const scrollOnScroll = messageScroll.onScroll;
  const scrollContainerRef = messageScroll.containerRef;
  const handleMessageScroll = useCallback(() => {
    scrollOnScroll();
    const currentActive = activeRef.current;
    if ((scrollContainerRef.current?.scrollTop ?? 100) < 80 && currentActive) void loadOlder(currentActive);
  }, [scrollOnScroll, scrollContainerRef, loadOlder]);
  const handleThinkChange = useCallback((v: string) => updateSettings('think', v), [updateSettings]);
  const handleModelChange = useCallback((v: string) => updateSettings('model', v), [updateSettings]);
  const handleComposerPluginAction = useCallback(
    (pluginName: string, action: string, params: Record<string, unknown>) => handlePluginFrontendAction(pluginName, action, params, 'chat-bar'),
    [handlePluginFrontendAction],
  );
  const handleDockPluginAction = useCallback(
    (pluginName: string, action: string, params: Record<string, unknown>) => handlePluginFrontendAction(pluginName, action, params, 'chat-dock'),
    [handlePluginFrontendAction],
  );
  const handleSidebarPluginAction = useCallback(
    (pluginName: string, action: string, params: Record<string, unknown>) => handlePluginFrontendAction(pluginName, action, params, 'chat-sidebar'),
    [handlePluginFrontendAction],
  );
  const handleToggleRightSidebar = useCallback(() => {
    setRightSidebarOpen((prev) => !prev);
  }, []);
  const handleOpenRightSidebarPlugin = useCallback((pluginName: string) => {
    setActiveSidebarPlugin(pluginName);
    setRightSidebarOpen(true);
  }, []);
  const handleCloseRightSidebar = useCallback(() => {
    setRightSidebarOpen(false);
  }, []);
  const rightSidebarBadge = useMemo(() => {
    const subCount = attentionSubagentCount || activeSubagentCount;
    if (subCount > 0) return String(subCount);
    for (const item of chatSidebarItems) {
      const tpl = item.sidebar?.badge;
      if (!tpl) continue;
      const text = interpolateTemplate(tpl, item.data).trim();
      if (text) return text;
    }
    return undefined;
  }, [attentionSubagentCount, activeSubagentCount, chatSidebarItems]);
  const handleToggleOptions = useCallback(() => setOptionsOpen((v) => !v), []);
  const handleStopAction = useCallback(() => void handleStop(), [handleStop]);

  // 能力弹窗当前插件对象
  const activeCapabilityPlugin = plugins.find((p) => p.name === capabilityPlugin) ?? null;

  // 后端未连接提示
  if (backendOk === false) {
    return (
      <div className="flex h-screen flex-col gap-2 overflow-hidden p-2">
        <ChatHeader
          theme={theme}
          title="Satrap 对话"
          subtitle="聊天服务未连接"
          listOpen={false}
          onToggleList={noop}
          onToggleTheme={toggleTheme}
          onBack={handleBack}
          onSettings={openSettings}
        />
        <div className="surface flex min-h-0 flex-1 flex-col items-center justify-center gap-3 !rounded-[20px] p-6 text-center">
          <div className="tint-orange grid h-14 w-14 place-items-center rounded-2xl bg-[rgb(var(--rgb-orange)/0.12)] text-orange">
            <Bot className="h-7 w-7" />
          </div>
          <p className="text-base font-semibold text-fg">聊天服务未连接</p>
          <p className="text-sm text-fg-3">请先启动聊天服务: python -m satrap.display.server</p>
          <Button variant="default" title="对话设置" onClick={openSettings}>
            <Settings2 className="mr-2 h-4 w-4" />对话设置
          </Button>
        </div>
        {settingsOpen && (
          <Modal open={settingsOpen} onClose={() => setSettingsOpen(false)} title="对话设置" size="md">
            <button
              onClick={() => setHistoryOpen(true)}
              className="tile tint-accent w-full rounded-xl px-4 py-3 text-left"
            >
              <div className="flex items-center gap-2">
                <HardDrive className="h-4 w-4 shrink-0 text-accent" />
                <span className="text-sm font-medium text-fg">管理会话历史</span>
              </div>
              <p className="mt-1 text-xs text-fg-3">Chat 服务停止时使用冷管理读取历史和回收站</p>
            </button>
          </Modal>
        )}
        {historyOpen && (
          <Suspense fallback={null}>
            <LazyChatHistoryManager
              open={historyOpen}
              onClose={() => setHistoryOpen(false)}
              projects={projects}
              models={models}
              activeConversationId={activeId}
              preferCold
              onOpenConversation={noop}
              onChanged={noop}
            />
          </Suspense>
        )}
      </div>
    );
  }

  const showWelcome = !active || (active.loaded && active.messages.length === 0);
  const loadingHistory = Boolean(active && !active.loaded && active.messages.length === 0);
  const rounds = active ? Math.ceil(active.messages.length / 2) : 0;
  const activeProject = projects.find((project) => project.project_id === active?.projectId);
  const headerTitle = !active
    ? 'Satrap 对话'
    : active.messages.length === 0
      ? (active.id === '__draft__' ? '新对话' : active.title)
      : active.title;
  const headerSubtitle = active
    ? `${activeProject?.name ?? '最近'} · ${settings.model}`
    : 'Satrap';
  const composerAccept = (modelsDetail[settings.model]?.supports_visual_input !== false
    ? 'image/*,video/*,'
    : modelsDetail[settings.model]?.supports_native_video_input !== false ? 'video/*,' : '') + '.txt,.md,.pdf';
  const attachmentDisabled = Boolean(activePendingUserInput) || !modelReady || bindingMutations.current.has(activeId);
  const attachmentTitle = modelReady ? '附件' : '等待模型就绪后可添加附件';

  return (
    <div className="flex h-screen flex-col gap-2 overflow-hidden p-2">
      <ChatHeader
        theme={theme}
        title={headerTitle}
        subtitle={headerSubtitle}
        rounds={rounds}
        listOpen={typeof window !== 'undefined' && window.matchMedia('(max-width: 767px)').matches ? mobileList : listOpen}
        onToggleList={toggleSidebar}
        rightSidebarAvailable={hostPanels.length > 0 || chatSidebarItems.length > 0}
        rightSidebarOpen={rightSidebarOpen}
        rightSidebarBadge={rightSidebarBadge}
        onToggleRightSidebar={handleToggleRightSidebar}
        onToggleTheme={toggleTheme}
        onBack={handleBack}
        onSettings={openSettings}
      />

      <div className="flex min-h-0 flex-1 gap-2">
        {mobileList && (
          <div
            className="fixed inset-0 z-30 bg-black/35 backdrop-blur-sm md:hidden"
            aria-hidden
            onClick={() => setMobileList(false)}
          />
        )}
        {/* 会话列表侧栏 */}
        <aside
          aria-label="会话列表"
          className={cn(
            'surface flex min-h-0 flex-none flex-col overflow-hidden !rounded-[20px] transition-all duration-500 [transition-timing-function:var(--ease-out)]',
            'fixed inset-y-2 left-2 z-40 w-[min(268px,calc(100vw-24px))] md:static md:inset-auto md:z-auto md:w-[268px]',
            mobileList ? 'flex opacity-100' : 'hidden md:flex',
            listOpen ? 'md:visible md:opacity-100' : 'md:invisible md:pointer-events-none md:w-0 md:border-0 md:opacity-0',
          )}
        >
          <div className="h-full min-h-0 w-[268px] max-w-full">
            <ChatSidebar
              search={search}
              onSearch={setSearch}
              projectFilter={sidebarProject}
              onProjectFilter={setSidebarProject}
              projects={projects}
              grouped={grouped}
              activeId={active?.id ?? ''}
              directoryLoading={directoryLoading}
              pagingError={visiblePagingError}
              conversationsCount={conversations.length}
              nextConversations={nextConversations}
              onLoadMore={handleLoadMore}
              collapsedProjects={collapsedProjects}
              onToggleProject={handleToggleProject}
              onCreateProject={openProjectDialog}
              onNew={handleNewDefault}
              onNewInProject={startNewConversation}
              onDeleteProject={handleDeleteProjectAction}
              onSelect={selectConversation}
              onDelete={handleDeleteConversation}
              onMove={handleMoveOpen}
            />
          </div>
        </aside>

        {/* 聊天主区: 底层玻璃背景拆成独立 z-0 兄弟层, 避免祖先 backdrop-filter 屏蔽悬浮磁贴的毛玻璃模糊 */}
        <main className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[20px] shadow-[var(--shadow-1)]">
          <div aria-hidden className="surface pointer-events-none absolute inset-0 z-0 !rounded-[inherit] !shadow-none" />
          {visiblePagingError && (
            <div role="alert" className="relative z-10 mx-3 mt-3 rounded-xl border border-[rgb(var(--rgb-red)/0.3)] bg-[rgb(var(--rgb-red)/0.1)] px-3 py-2 text-sm text-red">
              {visiblePagingError}
            </div>
          )}

          {/* 消息流 */}
          <div
            ref={messageScroll.containerRef}
            onScroll={handleMessageScroll}
            style={{ overflowAnchor: 'none' }}
            className="scroll fade-edges fade-edges-lg relative z-10 min-h-0 flex-1 overflow-y-auto custom-scrollbar"
          >
              <div
                ref={messageScroll.contentRef}
                style={{ paddingBottom: dockOverlayHeight + 20 }}
                className="mx-auto flex min-h-full w-full max-w-3xl flex-col px-3 pt-5 md:px-6 md:pt-7"
              >
                {showWelcome ? (
                  <EmptyWelcome onPromptClick={handlePromptClick} />
                ) : loadingHistory ? (
                  <div className="flex flex-1 items-center justify-center py-12 text-sm text-fg-3">
                    <Loader2 className="mr-2 h-4 w-4 animate-spin text-accent" />正在加载对话历史…
                  </div>
                ) : (
                  <ChatMessageList
                    messages={active.messages}
                    conversationId={active.id}
                    hasOlder={active.hasOlder}
                    onLoadOlder={handleLoadOlder}
                    onRetry={handleRetry}
                    onFork={handleFork}
                    onSelectVariant={handleSelectVariant}
                    onOpenSubagent={handleOpenSubagent}
                  />
                )}
              </div>
          </div>

          {/* 底部悬浮区: Dock 与输入框以半透明玻璃磁贴形式浮在完整消息流之上 */}
          <div
            ref={dockOverlayRef}
            onWheel={handleDockOverlayWheel}
            className="pointer-events-none absolute inset-x-0 bottom-0 z-20 px-3 pb-2.5 pt-2 md:px-6"
          >
            <div className="mx-auto w-full max-w-3xl">
              {modelBusyVisible && <p className="pointer-events-auto mb-2 px-1 text-xs text-fg-2">正在确认会话模型…</p>}
              {modelProblem && (
                <p role="alert" className="pointer-events-auto mb-2 px-1 text-xs text-red">
                  {modelProblem.message}
                  {modelProblem.kind === 'temporary' && activeId && activeId !== '__draft__' && (
                    <button
                      type="button"
                      className="ml-2 underline decoration-dotted underline-offset-2 hover:text-accent"
                      onClick={() => void refreshModelBinding(activeId)}
                    >
                      重试
                    </button>
                  )}
                </p>
              )}
              {optionsOpen && (
                <div className="mb-2 flex justify-end">
                  <div className="pointer-events-auto">
                    <OptionsPanel
                      modelDisabled={generating || modelBusy}
                      approval={approval}
                      think={settings.think}
                      model={settings.model}
                      modelOptions={modelOptions}
                      thinkingOptions={thinkingOptions}
                      onToggleThink={handleThinkChange}
                      onModelChange={handleModelChange}
                      pluginSlotItems={chatBarItems}
                      onInvokePluginAction={handleComposerPluginAction}
                    />
                  </div>
                </div>
              )}

              {pendingAttachments.length > 0 && (
                <div className="pointer-events-auto mb-2 flex flex-wrap gap-2">
                  {pendingAttachments.map((att, i) => (
                    <MediaAttachment key={att.url} attachment={att} conversationId={active?.id ?? ''}
                      onRemove={() => removeAttachment(i)} />
                  ))}
                </div>
              )}

              <div className="pointer-events-auto">
                <ChatDock
                  pendingUserInput={activePendingUserInput}
                  pendingAnswer={activePendingUserAnswer}
                  pendingQueueLength={pendingUserInputs[activeId]?.length ?? 1}
                  submittingAnswer={answeringRequestId === activePendingUserInput?.requestId}
                  onAnswerChange={(answer) => {
                    if (!activePendingUserInput) return;
                    setPendingUserAnswers((prev) => ({
                      ...prev,
                      [activePendingUserInput.requestId]: answer,
                    }));
                  }}
                  onSubmitAnswer={(answer) => void handleAnswerUserInput(answer)}
                  dockItems={chatDockItems}
                  sidebarItems={chatSidebarItems}
                  rightSidebarOpen={rightSidebarOpen}
                  activeSidebarPanel={activeSidebarPlugin}
                  elapsedLabel={elapsedLabel}
                  onOpenSidebar={handleOpenRightSidebarPlugin}
                  onInvokePluginAction={handleDockPluginAction}
                  subagents={subagentSummary.agents}
                  onOpenSubagent={handleOpenSubagent}
                  onPauseSubagent={handlePauseSubagent}
                />
              </div>

              <div className="pointer-events-auto">
                <ChatComposer
                  ref={composerRef}
                  accept={composerAccept}
                  onFileSelect={handleFileSelect}
                  hasPendingUserInput={Boolean(activePendingUserInput)}
                  attachmentDisabled={attachmentDisabled}
                  attachmentTitle={attachmentTitle}
                  pendingAttachmentsCount={pendingAttachments.length}
                  think={settings.think}
                  thinkingOptions={thinkingOptions}
                  onThinkChange={handleThinkChange}
                  modelName={settings.model}
                  chatBarItems={chatBarItems}
                  onPluginAction={handleComposerPluginAction}
                  optionsOpen={optionsOpen}
                  onToggleOptions={handleToggleOptions}
                  generating={generating}
                  modelReady={modelReady}
                  steerable={generating && Boolean(activeTurnMeta)}
                  onSteer={handleSteer}
                  canUseWorktree={Boolean(active?.projectId)}
                  workspaceMode={workspaceMode}
                  onWorkspaceModeChange={setWorkspaceMode}
                  onSend={handleSend}
                  onStop={handleStopAction}
                />
              </div>
              <p className="mt-1.5 text-center text-[11px] text-fg-4">
                内容由模型生成, 请注意甄别
              </p>
            </div>
          </div>
        </main>

        {/* 右侧插件工作区侧栏 */}
        <ChatRightSidebar
          open={rightSidebarOpen}
          items={chatSidebarItems}
          hostPanels={hostPanels}
          activePlugin={activeSidebarPlugin}
          elapsedLabel={elapsedLabel}
          onSelectPlugin={setActiveSidebarPlugin}
          onClose={handleCloseRightSidebar}
          onInvokeAction={handleSidebarPluginAction}
        />
      </div>

      {/* 聊天设置弹窗 */}
      {settingsOpen && (
        <Suspense fallback={null}>
          <LazyChatSettingsModal
            defaults={defaults}
            defaultSaving={defaultSaving}
            onDefaultModel={(model) => void saveDefaultModel(model)}
            modelDisabled={generating || modelBusy}
            canEditSystemPrompt={!active || active.id === '__draft__' || Boolean(active.preloaded)}
            approval={approval}
            open={settingsOpen}
            onClose={() => setSettingsOpen(false)}
            settings={settings}
            modelOptions={modelOptions}
            thinkingOptions={thinkingOptions}
            onChange={updateSettings}
            plugins={plugins}
            onTogglePlugin={togglePlugin}
            onViewCapabilities={(name) => setCapabilityPlugin(name)}
            onViewConfig={(name) => setConfigPlugin(name)}
            onOpenMemory={() => setMemoryOpen(true)}
            onOpenRag={() => setRagOpen(true)}
            onOpenHistory={() => setHistoryOpen(true)}
            modelsDetail={modelsDetail}
            onAddModel={() => setEditingModel('')}
            onEditModel={(name) => setEditingModel(name)}
            onDeleteModel={handleDeleteModel}
            conversationId={activeId && activeId !== '__draft__' ? activeId : ''}
            pluginConfigRevision={pluginConfigRevision}
            onPluginActionCompleted={() => void refreshChatBar()}
          />
        </Suspense>
      )}

      {/* 模型编辑弹窗 */}
      {editingModel !== null && (
        <Suspense fallback={null}>
          <LazyModelEditModal
            modelName={editingModel}
            modelsDetail={modelsDetail}
            onClose={() => setEditingModel(null)}
            onSaved={handleModelSaved}
          />
        </Suspense>
      )}

      {/* 插件能力弹窗 */}
      {activeCapabilityPlugin && (
        <Suspense fallback={null}>
          <LazyPluginCapabilitiesModal
            plugin={activeCapabilityPlugin}
            onClose={() => setCapabilityPlugin(null)}
            onToggleCapability={toggleCapability}
          />
        </Suspense>
      )}

      {/* 插件配置弹窗 */}
      {configPlugin !== null && (
        <Suspense fallback={null}>
          <LazyPluginConfigModal
            pluginName={configPlugin}
            onSessionConfig={activeId && activeId !== '__draft__' ? () => { setSessionConfigPlugin(configPlugin); setConfigPlugin(null); } : undefined}
            onClose={() => setConfigPlugin(null)}
            onSaved={handlePluginConfigSaved}
          />
        </Suspense>
      )}

      {/* 会话插件参数弹窗 */}
      {sessionConfigPlugin && activeId && activeId !== '__draft__' && (
        <Suspense fallback={null}>
          <LazySessionPluginSettingsModal
            context={{ platformId: 'chat', sessionId: activeId }}
            plugins={[sessionConfigPlugin]}
            onClose={() => setSessionConfigPlugin(null)}
          />
        </Suspense>
      )}

      {historyOpen && (
        <Suspense fallback={null}>
          <LazyChatHistoryManager
            open={historyOpen}
            onClose={() => setHistoryOpen(false)}
            projects={projects}
            models={models}
            activeConversationId={activeId}
            onOpenConversation={async (conversationId) => {
              if (!conversationsRef.current.some((item) => item.id === conversationId)) {
                const result = await chatApi.getConversation(conversationId);
                const item = result.conversations.find((entry) => entry.conversation_id === conversationId);
                if (!item) throw new Error('对话不存在或已移除');
                setConversations((current) => current.some((entry) => entry.id === conversationId) ? current : [...current, { ...restoreConversation<ChatMessage>(item), locallyOpened: true }]);
              }
              updateConversation(conversationId, (item) => ({ ...item, locallyOpened: true }));
              setActiveId(conversationId);
              setHistoryOpen(false);
              setSettingsOpen(false);
            }}
            onChanged={refreshHistorySidebar}
          />
        </Suspense>
      )}

      {ragOpen && (
        <Modal open={ragOpen} onClose={() => setRagOpen(false)} title="RAG 知识库" size="lg">
          <Suspense fallback={null}>
            <LazyRagManager key={activeId} context={{ platformId: 'chat', sessionId: activeId && activeId !== '__draft__' ? activeId : undefined }} />
          </Suspense>
        </Modal>
      )}

      {/* 记忆管理面板 */}
      {memoryOpen && (
        <Suspense fallback={null}>
          <LazyMemoryPanel
            open={memoryOpen}
            onClose={() => setMemoryOpen(false)}
            conversationId={activeId === '__draft__' || active?.preloaded ? '' : activeId}
          />
        </Suspense>
      )}

      {/* 新建项目对话框 */}
      {projectDialogOpen && (
        <Suspense fallback={null}>
          <LazyProjectDialog
            open={projectDialogOpen}
            onClose={() => setProjectDialogOpen(false)}
            onCreate={handleCreateProject}
          />
        </Suspense>
      )}

      {/* 会话改绑项目对话框 */}
      {movingConvId !== null && (
        <Modal
          open={movingConvId !== null}
          onClose={() => setMovingConvId(null)}
          title="移动会话到项目"
          size="sm"
        >
          <div className="space-y-2">
            <p className="text-xs text-fg-3">仅影响之后的工具调用可见范围, 历史消息不变</p>
            <button
              onClick={() => void handleMoveConversation(null)}
              className="tile w-full rounded-xl px-3 py-2.5 text-left"
            >
              <div className="flex items-center gap-2">
                <MessageSquare className="h-4 w-4 shrink-0 text-fg-3" />
                <span className="text-sm text-fg">最近 (无项目)</span>
              </div>
            </button>
            {projects.map((p) => (
              <button
                key={p.project_id}
                onClick={() => void handleMoveConversation(p.project_id)}
                className="tile tint-accent w-full rounded-xl px-3 py-2.5 text-left"
              >
                <div className="flex items-center gap-2">
                  <Folder className="h-4 w-4 shrink-0 text-accent" />
                  <span className="truncate text-[13px] text-fg">{p.name}</span>
                </div>
                <p className="mt-0.5 truncate text-xs text-fg-3">{p.root_path}</p>
              </button>
            ))}
            {projects.length === 0 && (
              <p className="text-xs text-fg-3">暂无项目, 可先在侧边栏新建</p>
            )}
          </div>
        </Modal>
      )}
    </div>
  );
}

// 折叠选项面板 (思考 / 模型 / 执行审批)
const OptionsPanel = memo(function OptionsPanel({
  modelDisabled,
  approval,
  think,
  model,
  modelOptions,
  thinkingOptions,
  onToggleThink,
  onModelChange,
  pluginSlotItems,
  onInvokePluginAction,
}: {
  modelDisabled: boolean;
  approval: ApprovalControl;
  think: string;
  model: string;
  modelOptions: { value: string; label: string }[];
  thinkingOptions: { value: string; label: string }[];
  onToggleThink: (v: string) => void;
  onModelChange: (v: string) => void;
  pluginSlotItems: PluginFrontendPluginItem[];
  onInvokePluginAction: (pluginName: string, action: string, params: Record<string, unknown>) => Promise<void>;
}) {
  const collapsedOnlyItems = pluginSlotItems.filter(
    (item) => !item.components.some((comp) => comp.display === 'inline'),
  );
  const hasCollapsedPlugins = collapsedOnlyItems.some((item) =>
    item.components.some((comp) => (comp.display || 'collapsed') === 'collapsed') || Boolean(item.error),
  );
  return (
    <div className="surface surface-strong tint-accent flex w-fit max-w-full flex-col gap-2.5 !rounded-2xl px-3 py-2 animate-pop">
      <div className="flex flex-wrap items-center gap-3">
      {/* think 选择 */}
      <div className="flex items-center gap-2">
        <Brain className={cn('h-4 w-4', think !== 'off' && think !== 'default' ? 'text-accent' : 'text-fg-4')} />
        <span className="text-sm text-fg-2">思考</span>
        <div className="w-28">
          <Select
            value={think}
            onChange={(e) => onToggleThink(e.target.value)}
            options={thinkingOptions}
          />
        </div>
      </div>

      <div className="hidden h-5 w-px bg-[var(--glass-border-strong)] sm:block" />

      {/* model 选择 */}
      <div className="flex items-center gap-2">
        <span className="text-sm text-fg-2">模型</span>
        <div className="w-40">
          <Select
            value={model}
            disabled={modelDisabled}
            onChange={(e) => onModelChange(e.target.value)}
            options={modelOptions}
          />
        </div>
      </div>
      <div className="hidden h-5 w-px bg-[var(--glass-border-strong)] sm:block" />
      <ApprovalSettings approval={approval} compact />
      </div>
      {hasCollapsedPlugins && (
        <div className="border-t border-[var(--glass-border-strong)] pt-2">
          <PluginFrontendSlot
            items={collapsedOnlyItems}
            displayFilter="collapsed"
            compact
            onInvokeAction={onInvokePluginAction}
          />
        </div>
      )}
    </div>
  );
});
