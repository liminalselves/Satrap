import type {
  LLMConfig,
  PluginCapabilityKind,
  PluginCapabilityState,
  PluginFrontendActionResponse,
  PluginFrontendSlotName,
  PluginFrontendSlotResponse,
} from './types';
import { getChatApiUrl } from '@/utils/constants';
import { ensureApiSession, establishApiSession } from './auth';
import type { SessionPluginSettings } from './pluginSettings';
import type { ModelOptions } from '@/components/common/PluginConfigFields';
import type { RagResult } from './rag';

// ==================== 类型 ====================

export type ApprovalMode = 'user' | 'auto' | 'full-access';

export interface ApprovalState {
  ok: boolean;
  available: boolean;
  mode: ApprovalMode;
  revision: number;
  plan_mode: boolean;
}

// 工具调用明细 (对齐 display_tool_calls)
export interface ToolCall {
  seq: number;
  name: string;
  arguments: string;   // JSON 字符串 (每值截断前 20 字符)
  success: boolean | null;   // null=进行中 / true=完成 / false=失败
  call_id: string;
  created_at: number;
}

// 附件信息
export interface Attachment {
  name: string;
  url: string;
  type: string;
}

export interface OutputFile {
  file_id: string;
  name: string;
  size: number;
  sha256: string;
  mime: string;
}

// 消息段 (按时间顺序)
export interface MessageSegment {
  type: 'thinking' | 'tool' | 'content';
  content?: string;
  tool?: ToolCall;
}

export interface ResponseMetadata {
  status?: 'completed' | 'failed';
  error_text?: string;
  error?: { code: string; message: string; status?: number | null; provider_code?: string | null; request_id?: string | null };
  model?: string;
  model_id?: string | null;
}

export interface ChatDefaults { default_model: string; revision: string }
export interface ConversationModel { ok: boolean; model: string; available: boolean; error?: string }

export interface ChatTurnVariant {
  response_metadata?: ResponseMetadata | null;
  output_files?: OutputFile[];
  variant_index: number;
  thinking: string | null;
  answer: string;
  segments: MessageSegment[] | null;
  created_at: number;
  tool_calls: ToolCall[];
  context_stats?: ContextTurnStats | null;
}

export interface ContextRequestStats {
  model?: string | null;
  strategy: 'sliding' | 'mid_truncate' | 'summarize';
  compressed: boolean;
  original_turns: number;
  prepared_turns: number;
  original_estimated_input_tokens: number;
  estimated_input_tokens: number;
  effective_input_tokens: number;
  preflight_token_source: 'tokenizer' | 'experience' | 'api_calibrated';
  history_budget: number;
  trigger_tokens: number;
  floor_tokens: number;
  api_input_tokens?: number | null;
  api_output_tokens?: number | null;
  api_total_tokens?: number | null;
  api_cached_tokens?: number | null;
}

export interface ContextTurnStats {
  request_count: number;
  last_request: ContextRequestStats;
  total_api_input_tokens?: number | null;
  total_api_output_tokens?: number | null;
  total_api_tokens?: number | null;
  total_api_cached_tokens?: number | null;
}

export interface TurnInputItem {
  input_id: string;
  turn_id?: number;
  variant_index?: number;
  kind: 'user_steer' | 'subagent_result' | 'shell_result' | string;
  text: string;
  status: 'queued' | 'applied' | 'discarded';
}

export interface SubagentMessageDelivery {
  message_id: string;
  status: 'queued' | 'applied' | 'discarded';
}

export interface SubagentSummaryItem {
  ok?: boolean;
  agent_id: string;
  run_id: string;
  dispatch?: string;
  position?: number;
  task: string;
  role: 'explore' | 'worker' | string;
  status: 'queued' | 'running' | 'cancelling' | 'completed' | 'failed' | 'timed_out' | 'cancelled' | 'interrupted' | 'needs_attention' | string;
  worktree_id?: string | null;
  background?: boolean;
  summary?: string;
  error?: string;
  step_id?: string;
  messages?: SubagentMessageDelivery[];
  step_count?: number;
  current_tool?: string;
  updated_at?: number;
}

export interface ShellJobSummaryItem {
  job_id: string;
  status: string;
  execution?: number;
  worktree_id?: string | null;
  task_id?: string | null;
  updated_at: number;
  exit_code?: number | null;
  error?: string;
  stdout?: string;
  stderr?: string;
}

export interface SubagentsListResponse {
  ok: boolean;
  agents: SubagentSummaryItem[];
  next_cursor: string | null;
  shell_jobs: ShellJobSummaryItem[];
}

export interface SubagentRunItem {
  run_id: string;
  status: string;
  has_result: boolean;
  error: string;
  created_at: number;
  updated_at: number;
}

export interface SubagentStepItem {
  step_key: string;
  kind: 'model' | 'tool' | string;
  status: string;
  recovery_policy: string;
  tool_name: string;
  arguments_preview: string;
  result_preview: string;
  result_truncated: boolean;
}

export interface SubagentMessageItem {
  id: number;
  role: 'system' | 'user' | 'assistant' | 'tool' | string;
  content: string;
  content_truncated: boolean;
  reasoning_content: string;
  reasoning_truncated: boolean;
  tool_call_id: string;
  tool_calls: { id: string; name: string; arguments: string }[];
}

export interface SubagentDetailResponse {
  ok: boolean;
  code?: string;
  error?: string;
  agent?: SubagentSummaryItem & {
    options?: {
      role?: string;
      tools?: string[];
      model?: string | null;
      background?: boolean;
      max_turns?: number;
      timeout_seconds?: number;
    };
  };
  runs?: SubagentRunItem[];
  steps?: SubagentStepItem[];
  messages?: SubagentMessageItem[];
  turn_inputs?: TurnInputItem[];
}

// 对话轮次 (对齐 display_turns)
export interface ChatTurn {
  response_metadata?: ResponseMetadata | null;
  output_files?: OutputFile[];
  generating?: boolean;
  interrupted?: boolean;
  turn_source?: 'user' | 'background';
  worktree_id?: string | null;
  turn_inputs?: TurnInputItem[];
  id: number;
  turn_index: number;
  user_input: string;
  thinking: string | null;
  answer: string;
  attachments: Attachment[] | null;
  segments: MessageSegment[] | null;
  created_at: number;
  tool_calls: ToolCall[];
  active_variant: number;
  variant_count: number;
  variant_indices?: number[];
  variants: ChatTurnVariant[];
  context_stats?: ContextTurnStats | null;
}

// 会话列表项
export interface ConversationItem {
  conversation_id: string;
  turn_count: number;
  last_at: number;
  title: string;
  project_id?: string | null;   // 所属项目 (无项目会话为 null/缺省)
  model?: string;
  think?: string;
  created_at?: number;
  generating?: boolean;
  waiting_user?: boolean;
}

export interface ChatHistoryItem extends ConversationItem {
  model: string;
  think: string;
  created_at: number;
  active: boolean;
  generating: boolean;
  waiting_user: boolean;
}

export interface ChatHistoryQuery {
  search?: string;
  project_id?: string;
  model?: string;
  turn_count?: 'all' | 'empty' | 'single';
  older_than_days?: number;
  page?: number;
  page_size?: number;
}

export interface ChatHistoryResult {
  items: ChatHistoryItem[];
  total: number;
  page: number;
  page_size: number;
  storage_size_bytes: number | null;
  storage_size_updated_at?: number | null;
  mode: 'hot' | 'cold';
}

export interface ChatHistoryArchive {
  archive_id: string;
  platform_id: string;
  session_id: string;
  deleted_at: number;
  size_bytes: number;
  has_files: boolean;
  tables: string[];
  title: string;
  model: string;
  think: string;
  project_id?: string | null;
  created_at: number;
  turn_count: number;
}

export interface ChatHistoryTrashResult {
  items: ChatHistoryArchive[];
  total: number;
  storage_size_bytes: number;
  mode: 'hot' | 'cold';
}

export interface ChatHistoryDeleteRequest {
  mode: 'selected' | 'empty' | 'single' | 'filtered';
  conversation_ids?: string[];
  filters?: ChatHistoryQuery;
  force?: boolean;
}

export interface ChatHistoryDeleteResult {
  ok: boolean;
  deleted_count: number;
  results: Array<{
    ok: boolean;
    conversation_id: string;
    archive_id?: string;
    error?: string;
  }>;
}

// 项目 (绑定的工作区文件夹)
export interface ProjectItem {
  project_id: string;
  name: string;
  root_path: string;
  created_at: number;
}

// 目录浏览项 (子目录; Windows 根视图为盘符)
export interface DirEntry {
  name: string;
  path: string;
}

// 模型配置项
export type ModelConfigItem = LLMConfig;

// 预加载及首次发送使用的会话构建设置
export interface ChatPreloadSettings {
  defaultAgentPromptEnabled?: boolean;
  commandHistoryEnabled?: boolean;
  maxIterations?: number;   // 最大工具迭代次数, 缺省沿用会话定义默认
  approvalMode?: ApprovalMode;   // 草稿首次发送时应用, 不改变已有会话的审批策略
  model: string;
  think: string;
  temperature?: number | null;   // null 跟随模型配置, undefined 不提交并保留会话当前值
  systemPrompt: string;
  projectId: string | null;
}

export interface ChatGenerationSettings {
  temperature: number | null;   // 会话覆盖值, null 表示跟随模型
  request_temperature: number | null;   // 下一轮拟发送值, null 表示不发送
}

// 能力项
export type CapabilityItem = PluginCapabilityState;

export type CapabilityKind = PluginCapabilityKind;

// 插件信息
export interface ChatPlugin {
  availability?: { allowed: boolean; reason_code: string; message: string; warnings: string[] };
  compatibility?: { satrap?: string };
  applicability?: { session_types?: string[]; platforms?: string[] | "*" };
  name: string;
  version: string;
  description: string;
  dir: string;
  enabled: boolean;
  capabilities: Record<CapabilityKind, CapabilityItem[]>;
}

// 插件配置字段 (对齐后端 ConfigField)
export interface PluginConfigField {
  type: string;
  default: unknown;
  description: string;
  options?: string[];
}

// 插件配置响应
export interface PluginConfigResponse {
  ok: boolean;
  schema: Record<string, PluginConfigField>;
  config: Record<string, unknown>;
}

// 记忆记录
export interface MemoryRecord {
  id: string;
  scope: string;
  title: string;
  content: string;
  tags: string[];
  importance: number;
  created_at: string;
  updated_at: string;
}

export interface ApprovalPresentation {
  tool: string;
  operation: string;
  description: string;
  action: Record<string, unknown>;
}

// 任务文件变更摘要
export interface WorkspaceTaskSummary {
  task_id: string;
  status: string;
  created_at?: number;
  file_count: number;
  files_preview: string[];
  undoable: boolean;
  undone: boolean;
}

// 单条任务文件变更回执
export interface WorkspaceTaskChangeItem {
  path: string;
  new_path: string | null;
  operation: 'create' | 'modify' | 'move' | 'delete';
  before_sha256: string | null;
  after_sha256: string | null;
  tool: string;
  actor: 'main' | 'subagent';
}

// Git / 任务变更查询返回
export interface WorkspaceChangesResponse {
  ok: boolean;
  scope: 'workspace' | 'task';
  base?: string;
  note?: string;
  path?: string;
  changes?: Array<{ path: string; status: string } | WorkspaceTaskChangeItem>;
  untracked?: string[];
  diff?: string;
  truncated?: boolean;
  task_id?: string;
  next_offset?: number | null;
  tasks?: WorkspaceTaskSummary[];
  undoable?: boolean;
  undone?: boolean;
  error?: string;
}

// 安全撤销预览 / 执行结果
export interface WorkspaceUndoResponse {
  ok: boolean;
  task_id?: string;
  preview_id?: string;
  status?: 'preview' | 'undone';
  changed?: boolean;
  files?: Array<{ path: string; operation?: string; summary?: string; diff?: string }>;
  summary?: string;
  error?: string;
  error_type?: string;
  code?: string;
}

// 受管 Worktree 状态条目
export interface WorktreeItem {
  worktree_id: string;
  repository: string;
  source: string;
  base_commit: string;
  ready: boolean;
  exists: boolean;
  dirty: boolean;
  changed_count: number;
  has_commits: boolean;
  in_use: boolean;
  updated_at?: number;
}

export interface WorktreesListResponse {
  ok: boolean;
  supported: boolean;
  worktrees: WorktreeItem[];
  error?: string;
}

export interface WorktreeDiffResponse {
  ok?: boolean;
  worktree_id?: string;
  repository?: string;
  source?: string;
  base_commit?: string;
  ready?: boolean;
  patch?: string;
  truncated?: boolean;
  untracked?: string[];
  omitted_paths?: string[];
  error?: string;
  code?: string;
}

// WS 推送事件
export type ChatEvent = (
  | { type: 'snapshot'; model?: string | null; has_more?: boolean; next_before?: number | null; conversation_id: string; seq: number; stream_id: string; state: 'idle' | 'preparing' | 'running' | 'cancelling'; active_turn_id: number | null; turns: ChatTurn[]; pending_user_inputs: { request_id: string; question: string; options: string[]; approval?: ApprovalPresentation | null }[] }
  | { type: 'model_changed'; model: string; available: boolean }
  | { type: 'resync_required' }
  | { type: 'subscribed'; conversation_id: string }
  | { type: 'turn_start'; user_input: string; turn_id: number; turn_index: number; variant_index: number; retry?: boolean; turn_source?: 'user' | 'background'; worktree_id?: string; base_commit?: string }
  | { type: 'turn_input_update'; conversation_id?: string; input_id: string; turn_id?: number; variant_index?: number; kind: string; text: string; status: 'queued' | 'applied' | 'discarded' }
  | { type: 'background_job_update'; conversation_id?: string; job_id: string; kind: string; status: string }
  | { type: 'subagent_job_update'; conversation_id?: string; job_id: string; agent_id?: string; status: string; paused_by_user?: boolean }
  | { type: 'thinking_delta'; delta: string }
  | { type: 'content_delta'; delta: string }
  | { type: 'tool_start'; name: string; arguments: unknown; call_id: string }
  | { type: 'tool_end'; name: string; call_id: string; success: boolean }
  | { type: 'ask_user'; conversation_id: string; request_id: string; question: string; options?: string[]; approval?: ApprovalPresentation | null }
  | { type: 'ask_user_end'; conversation_id: string; request_id: string; status: 'answered' | 'timeout' | 'cancelled' }
  | { type: 'plugin_frontend_update'; conversation_id?: string; plugin: string; slot: import('./types').PluginFrontendSlotName; item: import('./types').PluginFrontendPluginItem | null }
  | { type: 'turn_done'; response_metadata?: ResponseMetadata | null; answer: string; turn_id: number; turn_index: number; variant_index: number; variant_count: number; context_stats?: ContextTurnStats | null; output_files?: OutputFile[]; turn_source?: 'user' | 'background' }
  | { type: 'variant_selected'; turn_index: number; variant_index: number }
  | { type: 'error'; response_metadata?: ResponseMetadata | null; error?: string; message?: string; turn_id?: number; turn_index?: number; variant_index?: number; variant_count?: number; context_stats?: ContextTurnStats | null; output_files?: OutputFile[] }
) & { seq?: number; stream_id?: string };

export class ChatRequestError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'ChatRequestError';
    this.status = status;
    this.code = code;
  }
}

// ==================== HTTP 请求 ====================

async function request<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const baseUrl = getChatApiUrl();
  await ensureApiSession(baseUrl);
  const send = () => fetch(`${baseUrl}${path}`, {
    method,
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  let resp = await send();
  if (resp.status === 401) {
    await establishApiSession(baseUrl);
    resp = await send();
  }
  let data = {} as T & { error?: string; code?: string };
  try {
    data = (await resp.json()) as T & { error?: string; code?: string };
  } catch (error) {
    if (!resp.ok) {
      throw new ChatRequestError(`请求失败: ${resp.status}`, resp.status);
    }
    throw error;
  }
  if (!resp.ok) {
    throw new ChatRequestError(data.error || `请求失败: ${resp.status}`, resp.status, data.code);
  }
  return data;
}

let conversationStatesEndpointSupported = true;

/** 仅用于测试: 重置对话运行态接口 404 降级标记 */
export function resetConversationStatesEndpointCache(): void {
  conversationStatesEndpointSupported = true;
}

async function fetchConversationStatesFromHistory(
  signal?: AbortSignal,
): Promise<{ generating: string[]; waiting_user: string[] }> {
  const result = await request<ChatHistoryResult>('GET', '/api/chat/history?page=1&page_size=100', undefined, signal);
  const generating: string[] = [];
  const waiting_user: string[] = [];
  for (const item of result.items || []) {
    if (item.generating) generating.push(item.conversation_id);
    if (item.waiting_user) waiting_user.push(item.conversation_id);
  }
  return { generating, waiting_user };
}

function historyQueryString(query: ChatHistoryQuery = {}): string {
  const params = new URLSearchParams();
  Object.entries(query).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      params.set(key, String(value));
    }
  });
  const encoded = params.toString();
  return encoded ? `?${encoded}` : '';
}

export const chatApi = {
  downloadFile: async (conversationId: string, file: OutputFile) => {
    const baseUrl = getChatApiUrl();
    await ensureApiSession(baseUrl);
    const send = () => fetch(`${baseUrl}/api/chat/files/${encodeURIComponent(conversationId)}/${encodeURIComponent(file.file_id)}`, { credentials: 'include' });
    let response = await send();
    if (response.status === 401) {
      await establishApiSession(baseUrl);
      response = await send();
    }
    if (!response.ok) throw new Error('文件不存在、已回收或暂时无法下载');
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = file.name;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
  getApproval: (conversationId: string, signal?: AbortSignal) =>
    request<ApprovalState>('GET', '/api/chat/approval?' + new URLSearchParams({ conversation: conversationId }), undefined, signal),
  setApproval: (conversationId: string, mode: ApprovalMode, revision: number) =>
    request<ApprovalState>('PUT', '/api/chat/approval?' + new URLSearchParams({ conversation: conversationId }), { mode, expected_revision: revision }),
  refreshHistoryStorage: () => request<{ storage_size_bytes: number | null; storage_size_updated_at: number | null }>('POST', '/api/chat/history/storage'),
  ragList: (sessionId: string, kbId: string, signal?: AbortSignal) => request<RagResult>('GET', `/api/chat/rag?${new URLSearchParams({ session_id: sessionId, kb_id: kbId })}`, undefined, signal),
  ragAction: (sessionId: string, payload: Record<string, unknown>, signal?: AbortSignal) => request<Record<string, unknown>>('POST', `/api/chat/rag?${new URLSearchParams({ session_id: sessionId })}`, payload, signal),
  pluginModelOptions: () => request<{ options: ModelOptions }>('GET', '/api/chat/plugin-model-options'),
  getSessionPluginConfig: (conversationId: string, plugin: string) => request<SessionPluginSettings>('GET', `/api/chat/session-plugin-config?${new URLSearchParams({ conversation_id: conversationId, plugin })}`),
  saveSessionPluginConfig: (conversationId: string, plugin: string, overrides: Record<string, unknown>, revision: number, tools?: import('./pluginSettings').SessionToolOverrides) => request<SessionPluginSettings>('PUT', `/api/chat/session-plugin-config?${new URLSearchParams({ conversation_id: conversationId, plugin })}`, { overrides, expected_revision: revision, ...tools }),
  health: () => request<{ ok: boolean; conversations: number; preloaded: number }>('GET', '/api/chat/health'),

  listModels: () => request<{ models: string[] }>('GET', '/api/chat/models'),

  getSettings: () => request<ChatDefaults>('GET', '/api/chat/settings'),
  saveSettings: (defaultModel: string, revision: string) => request<ChatDefaults>('PUT', '/api/chat/settings', {
    default_model: defaultModel, expected_revision: revision,
  }),
  getModel: (conversation: string) => request<ConversationModel>('GET', `/api/chat/model?conversation=${encodeURIComponent(conversation)}`),
  setModel: (conversation: string, model: string, expectedModel?: string) => request<ConversationModel>('PUT',
    `/api/chat/model?conversation=${encodeURIComponent(conversation)}`, { model, expected_model: expectedModel }),

  createConversation: (model?: string, think = 'default', systemPrompt?: string, projectId?: string) =>
    request<{ ok: boolean; conversation_id: string }>('POST', '/api/chat/conversations', {
      model, think,
      ...(systemPrompt ? { system_prompt: systemPrompt } : {}),
      ...(projectId ? { project_id: projectId } : {}),
    }),

  preloadConversation: (settings: ChatPreloadSettings) =>
    request<{ ok: boolean; conversation_id: string }>('POST', '/api/chat/conversations/preload', {
      model: settings.model,
      think: settings.think,
      temperature: settings.temperature ?? null,
      system_prompt: settings.systemPrompt,
      default_agent_prompt_enabled: settings.defaultAgentPromptEnabled ?? false,
      project_id: settings.projectId,
    }),

  // 会话改绑项目 (null = 移出项目)
  setConversationProject: (conversationId: string, projectId: string | null) =>
    request<{ ok: boolean; error?: string }>(
      'POST', `/api/chat/conversations/${encodeURIComponent(conversationId)}/project`,
      { project_id: projectId },
    ),

  getDefaultAgentPrompt: (conversation: string) =>
    request<{ ok: boolean; default_agent_prompt_enabled: boolean }>('GET', `/api/chat/default-agent-prompt?conversation=${encodeURIComponent(conversation)}`),

  setDefaultAgentPrompt: (conversation: string, enabled: boolean) =>
    request<{ ok: boolean; default_agent_prompt_enabled: boolean; error?: string }>('PUT', `/api/chat/default-agent-prompt?conversation=${encodeURIComponent(conversation)}`, { default_agent_prompt_enabled: enabled }),

  getCommandHistory: (conversation: string) =>
    request<{ ok: boolean; command_history_enabled: boolean }>('GET', `/api/chat/command-history?conversation=${encodeURIComponent(conversation)}`),

  setCommandHistory: (conversation: string, enabled: boolean) =>
    request<{ ok: boolean; command_history_enabled: boolean; error?: string }>('PUT', `/api/chat/command-history?conversation=${encodeURIComponent(conversation)}`, { command_history_enabled: enabled }),

  getGenerationSettings: (conversation: string) =>
    request<ChatGenerationSettings>('GET', `/api/chat/conversations/${encodeURIComponent(conversation)}/settings`),

  setGenerationSettings: (conversation: string, settings: { temperature: number | null }) =>
    request<ChatGenerationSettings>('PATCH', `/api/chat/conversations/${encodeURIComponent(conversation)}/settings`, settings),

  getMaxIterations: (conversation: string) =>
    request<{ ok: boolean; max_iterations: number }>('GET', `/api/chat/max-iterations?conversation=${encodeURIComponent(conversation)}`),

  setMaxIterations: (conversation: string, value: number | null) =>
    request<{ ok: boolean; max_iterations: number; error?: string }>('PUT', `/api/chat/max-iterations?conversation=${encodeURIComponent(conversation)}`, { max_iterations: value }),

  // 项目管理
  listProjects: () => request<{ projects: ProjectItem[] }>('GET', '/api/projects'),

  createProject: (name: string, rootPath: string) =>
    request<{ ok: boolean; project?: ProjectItem; error?: string }>(
      'POST', '/api/projects', { name, root_path: rootPath },
    ),

  deleteProject: (projectId: string) =>
    request<{ ok: boolean; error?: string }>('DELETE', `/api/projects/${encodeURIComponent(projectId)}`),

  // 浏览服务器目录 (新建项目选择工作区; path 为空 = 根视图/盘符视图)
  browseDirs: (path = '') =>
    request<{ ok: boolean; path: string; parent: string | null; dirs: DirEntry[] }>(
      'GET', `/api/fs/browse?path=${encodeURIComponent(path)}`,
    ),

  listConversations: () => request<{ conversations: ConversationItem[] }>('GET', '/api/chat/conversations'),
  listConversationPage: (cursor?: string, filters: { search?: string; project_id?: string } = {}, signal?: AbortSignal) =>
    request<{ conversations: ConversationItem[]; has_more: boolean; next_cursor: string | null }>(
      'GET', '/api/chat/conversations/page?' + new URLSearchParams({ limit: '50', ...filters, ...(cursor ? { cursor } : {}) }), undefined, signal),
  listConversationStates: async (signal?: AbortSignal) => {
    if (!conversationStatesEndpointSupported) {
      return fetchConversationStatesFromHistory(signal);
    }
    try {
      return await request<{ generating: string[]; waiting_user: string[] }>(
        'GET', '/api/chat/conversations/states', undefined, signal,
      );
    } catch (error) {
      if (error instanceof ChatRequestError && (error.status === 404 || error.status === 405)) {
        conversationStatesEndpointSupported = false;
        return fetchConversationStatesFromHistory(signal);
      }
      throw error;
    }
  },
  getConversation: (id: string) => request<{ conversations: ConversationItem[] }>('GET', '/api/chat/conversations/page?' + new URLSearchParams({ conversation_id: id })),

  queryHistory: (query: ChatHistoryQuery = {}) =>
    request<ChatHistoryResult>('GET', `/api/chat/history${historyQueryString(query)}`),

  deleteHistory: (data: ChatHistoryDeleteRequest) =>
    request<ChatHistoryDeleteResult>('POST', '/api/chat/history/delete', data),

  listHistoryTrash: () =>
    request<ChatHistoryTrashResult>('GET', '/api/chat/history/trash'),

  restoreHistory: (archiveId: string) =>
    request<{ ok: boolean; session_id: string; archive_id: string }>(
      'POST', '/api/chat/history/trash/restore', { archive_id: archiveId },
    ),

  purgeHistory: (archiveId: string) =>
    request<{ ok: boolean; archive_id: string }>(
      'POST', '/api/chat/history/trash/purge', { archive_id: archiveId },
    ),

  deleteConversation: (conversationId: string) =>
    request<{ ok: boolean }>('DELETE', `/api/chat/conversations/${encodeURIComponent(conversationId)}`),

  listTurns: (conversation: string) =>
    request<{ turns: ChatTurn[] }>('GET', `/api/chat/turns?conversation=${encodeURIComponent(conversation)}`),
  listTurnPage: (conversation: string, before?: number) =>
    request<{ turns: ChatTurn[]; has_more: boolean; next_before: number | null }>('GET', '/api/chat/turns/page?' + new URLSearchParams({ conversation, limit: '50', ...(before !== undefined ? { before: String(before) } : {}) })),

  send: (
    conversation: string,
    text: string,
    think = 'default',
    attachments?: Attachment[],
    preloadSettings?: ChatPreloadSettings,
    expectedModel?: string,
    worktree?: { workspace_mode?: 'shared' | 'worktree'; base_ref?: string },
  ) =>
    request<{
      ok: boolean;
      conversation_id: string;
      turn_id: number;
      turn_index: number;
      variant_index: number;
      worktree_id?: string;
      base_commit?: string;
      error?: string;
    }>('POST', '/api/chat/send', {
      conversation,
      text,
      think,
      attachments,
      expected_model: expectedModel,
      ...(worktree?.workspace_mode ? { workspace_mode: worktree.workspace_mode } : {}),
      ...(worktree?.base_ref ? { base_ref: worktree.base_ref } : {}),
      ...(preloadSettings ? {
        model: preloadSettings.model,
        ...(preloadSettings.temperature !== undefined ? { temperature: preloadSettings.temperature } : {}),
        system_prompt: preloadSettings.systemPrompt,
        project_id: preloadSettings.projectId,
        approval_mode: preloadSettings.approvalMode,
        command_history_enabled: preloadSettings.commandHistoryEnabled,
        default_agent_prompt_enabled: preloadSettings.defaultAgentPromptEnabled ?? false,
        max_iterations: preloadSettings.maxIterations,
      } : {}),
    }),

  steer: (
    conversation: string,
    body: {
      expected_turn_id: number;
      expected_variant_index: number;
      client_message_id: string;
      text: string;
    },
  ) =>
    request<{
      ok: boolean;
      input_id: string;
      turn_id: number;
      variant_index: number;
      kind: string;
      text: string;
      status: 'queued' | 'applied' | 'discarded';
      error?: string;
      code?: string;
    }>('POST', '/api/chat/steer', { conversation, ...body }),

  answerAskUser: (conversation: string, requestId: string, answer: string) =>
    request<{ ok: boolean; error?: string }>('POST', '/api/chat/ask-user/answer', {
      conversation,
      request_id: requestId,
      answer,
    }),

  // 模型配置管理
  listModelsDetail: (signal?: AbortSignal) =>
    request<{ ok: boolean; models: Record<string, ModelConfigItem> }>('GET', '/api/chat/models/detail', undefined, signal),

  addModel: (config: ModelConfigItem) =>
    request<{ ok: boolean; error?: string; refreshed_conversations?: number; deferred_conversations?: number }>('POST', '/api/chat/models', config),

  updateModel: (name: string, config: Partial<ModelConfigItem>) =>
    request<{ ok: boolean; error?: string; refreshed_conversations?: number; deferred_conversations?: number }>('PUT', `/api/chat/models/${encodeURIComponent(name)}`, config),

  deleteModel: (name: string) =>
    request<{ ok: boolean; error?: string }>('DELETE', `/api/chat/models/${encodeURIComponent(name)}`),

  // 文件上传
  previewMedia: (conversation: string, source: string, signal?: AbortSignal) =>
    request<{ data_url: string }>('GET', `/api/chat/media?conversation=${encodeURIComponent(conversation)}&source=${encodeURIComponent(source)}`, undefined, signal),

  uploadFile: (conversation: string, fileName: string, fileDataBase64: string) =>
    request<{ ok: boolean; file_name: string; file_url: string; file_type: string; error?: string }>(
      'POST', '/api/chat/upload',
      { conversation, file_name: fileName, file_data: fileDataBase64 },
    ),

  // Retry / Fork / Runs / Subagents / Workspace
  listRuns: (conversation: string, cursor?: string, unfinished = false) =>
    request<{ ok: boolean; runs: AgentRun[]; next_cursor: string | null }>('GET', `/api/chat/runs?conversation=${encodeURIComponent(conversation)}&limit=20&unfinished=${unfinished}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`),

  manageRun: (conversation: string, runId: string, action: string, stepId?: string, agentId?: string) =>
    request<{ ok: boolean; error?: string; code?: string }>(
      'POST',
      '/api/chat/runs/action',
      { conversation, run_id: runId, action, step_id: stepId, ...(agentId ? { agent_id: agentId } : {}) },
    ),

  listSubagents: (conversation: string, limit = 30, cursor?: string) => {
    const query = new URLSearchParams({ conversation, limit: String(limit) });
    if (cursor) query.set('cursor', cursor);
    return request<SubagentsListResponse>('GET', `/api/chat/subagents?${query.toString()}`);
  },

  getSubagentDetail: (conversation: string, agentId: string, runId?: string) => {
    const query = new URLSearchParams({ conversation });
    if (runId) query.set('run_id', runId);
    return request<SubagentDetailResponse>(
      'GET',
      `/api/chat/subagents/${encodeURIComponent(agentId)}?${query.toString()}`,
    );
  },

  pauseSubagent: (conversation: string, agentId: string) =>
    request<{
      ok: boolean;
      agent_id: string;
      run_id?: string;
      job_id?: string;
      status: string;
      paused_by_user: boolean;
      error?: string;
      code?: string;
    }>('POST', '/api/chat/subagents/pause', { conversation, agent_id: agentId }),

  getWorkspaceChanges: (
    conversation: string,
    opts?: { scope?: 'workspace' | 'task'; taskId?: string; path?: string; offset?: number },
  ) => {
    const query = new URLSearchParams({ conversation, scope: opts?.scope ?? 'workspace' });
    if (opts?.taskId) query.set('task_id', opts.taskId);
    if (opts?.path) query.set('path', opts.path);
    if (opts?.offset !== undefined) query.set('offset', String(opts.offset));
    return request<WorkspaceChangesResponse>('GET', `/api/chat/workspace/changes?${query.toString()}`);
  },

  undoWorkspaceTask: (
    conversation: string,
    body: { task_id: string; operation: 'preview' | 'apply'; preview_id?: string },
  ) =>
    request<WorkspaceUndoResponse>('POST', '/api/chat/workspace/undo', { conversation, ...body }),

  listWorktrees: (conversation: string) =>
    request<WorktreesListResponse>('GET', `/api/chat/worktrees?conversation=${encodeURIComponent(conversation)}`),

  manageWorktree: (conversation: string, worktreeId: string, operation: 'diff' | 'release') =>
    request<WorktreeDiffResponse & { ok: boolean; worktree_id?: string }>(
      'POST',
      '/api/chat/worktree',
      { conversation, worktree_id: worktreeId, operation },
    ),
  retry: (conversation: string, think?: string, expectedModel?: string) =>
    request<{ ok: boolean; turn_id: number; turn_index: number; variant_index: number; error?: string }>(
      'POST', '/api/chat/retry', { conversation, think, expected_model: expectedModel },
    ),

  selectVariant: (conversation: string, turnIndex: number, variantIndex: number) =>
    request<{ ok: boolean; turn: ChatTurn; error?: string }>(
      'POST', '/api/chat/turns/variant',
      { conversation, turn_index: turnIndex, variant_index: variantIndex },
    ),

  fork: (conversation: string, turnIndex: number) =>
    request<{ ok: boolean; conversation_id: string; copied_turns: number; error?: string }>(
      'POST', '/api/chat/fork',
      { conversation, turn_index: turnIndex },
    ),

  // 取消生成
  cancel: (conversation: string) =>
    request<{ ok: boolean; error?: string }>('POST', '/api/chat/cancel', { conversation }),

  listPlugins: () => request<{ plugins: ChatPlugin[] }>('GET', '/api/chat/plugins'),

  setPluginEnabled: (name: string, enabled: boolean) =>
    request<{ ok: boolean; applied?: boolean; failed?: number; error?: string }>(
      'POST',
      `/api/chat/plugins/${encodeURIComponent(name)}/${enabled ? 'enable' : 'disable'}`
    ),

  setPluginCapability: (name: string, kind: CapabilityKind, cap: string, enabled: boolean) =>
    request<{ ok: boolean; applied?: boolean; failed?: number; error?: string }>(
      'POST',
      `/api/chat/plugins/${encodeURIComponent(name)}/capability`,
      { kind, cap, enabled }
    ),

  // 插件配置
  getPluginConfig: (name: string) =>
    request<PluginConfigResponse>('GET', `/api/chat/plugins/${encodeURIComponent(name)}/config`),

  savePluginConfig: (name: string, config: Record<string, unknown>) =>
    request<{ ok: boolean; error?: string }>(
      'PUT',
      `/api/chat/plugins/${encodeURIComponent(name)}/config`,
      { config }
    ),

  getPluginFrontendSlot: (
    slot: PluginFrontendSlotName,
    params?: { conversation?: string; model?: string; plugin?: string },
    signal?: AbortSignal,
  ) => {
    const query = new URLSearchParams({ slot });
    if (params?.conversation) query.set('conversation', params.conversation);
    if (params?.model) query.set('model', params.model);
    if (params?.plugin) query.set('plugin', params.plugin);
    return request<PluginFrontendSlotResponse>('GET', `/api/chat/plugins/frontend?${query.toString()}`, undefined, signal);
  },

  invokePluginFrontendAction: (
    name: string,
    body: {
      action: string;
      params?: Record<string, unknown>;
      slot?: PluginFrontendSlotName;
      conversation?: string;
      model?: string;
    },
  ) =>
    request<PluginFrontendActionResponse>(
      'POST',
      `/api/chat/plugins/${encodeURIComponent(name)}/frontend/action`,
      body,
    ),

  // 记忆管理
  listMemories: (scope: string) =>
    request<{ ok: boolean; memories: MemoryRecord[] }>('GET', `/api/chat/memories?scope=${encodeURIComponent(scope)}`),

  addMemory: (title: string, content: string, tags: string, importance: number, scope: string) =>
    request<{ ok: boolean; memory: MemoryRecord }>('POST', '/api/chat/memories', {
      title, content, tags, importance, scope,
    }),

  updateMemory: (id: string, fields: Partial<Pick<MemoryRecord, 'title' | 'content' | 'tags' | 'importance'>>, scope: string) =>
    request<{ ok: boolean; memory: MemoryRecord }>('PUT', `/api/chat/memories/${encodeURIComponent(id)}`, {
      ...fields, scope,
    }),

  deleteMemory: (id: string, scope: string) =>
    request<{ ok: boolean }>('DELETE', `/api/chat/memories/${encodeURIComponent(id)}?scope=${encodeURIComponent(scope)}`),
};

// ==================== WebSocket ====================

export type ChatEventHandler = (event: ChatEvent) => void;

// 订阅会话实时事件; 返回取消订阅函数
export function subscribeChat(conversationId: string, onEvent: ChatEventHandler): () => void {
  const baseUrl = getChatApiUrl();
  const wsUrl = `${baseUrl.replace(/^http/, 'ws')}/ws/chat?conversation=${encodeURIComponent(conversationId)}&history_limit=50`;
  let ws: WebSocket;
  let stopped = false;
  let retry = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const connect = async () => {
    if (stopped) return;
    try { await ensureApiSession(baseUrl); }
    catch (error) {
      if (!stopped) {
        console.error('[ChatWS] 认证失败:', error);
        timer = setTimeout(() => void connect(), Math.min(1000 * 2 ** retry++, 10000));
      }
      return;
    }
    if (stopped) return;
    ws = new WebSocket(wsUrl);
    const current = ws;
    let sequence: number | undefined;
    let streamId: string | undefined;
    ws.onmessage = (e) => {
      if (stopped || current !== ws) return;
      try {
        const event = JSON.parse(e.data) as ChatEvent;
        if (event.type === 'snapshot') {
          sequence = event.seq;
          streamId = event.stream_id;
          retry = 0;
        } else if (event.type === 'resync_required') {
          current.close(1000, 'resync');
          return;
        } else if (event.seq !== undefined) {
          if (sequence === undefined || event.stream_id !== streamId || event.seq > sequence + 1) {
            current.close(1000, 'sequence gap');
            return;
          }
          if (event.seq <= sequence) return;
          sequence = event.seq;
        }
        onEvent(event);
      } catch (err) {
        console.error('[ChatWS] 解析消息失败:', err);
        current.close(1000, 'invalid event');
      }
    };
    ws.onclose = () => {
      if (!stopped && current === ws) {
        timer = setTimeout(connect, Math.min(1000 * 2 ** retry++, 10000));
      }
    };
  };
  void connect();
  return () => {
    stopped = true;
    clearTimeout(timer);
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      ws.close(1000, 'unsubscribe');
    }
  };
}

export interface AgentRun {
  id: string; status: string; created_at: number; updated_at: number; error?: string;
  steps: { step_key: string; kind: string; status: string; recovery_policy: string }[];
}
