import axios from 'axios';
import { savePluginConfigOnly, type PluginSaveOptions } from './pluginApplications';
import type { GroupChatSummary, GroupChatSummaryPage } from './types';
import type { SessionPluginSettings } from './pluginSettings';
import type { ModelOptions } from '@/components/common/PluginConfigFields';
import type { RagResult } from './rag';
import { getControlApiUrl } from '@/utils/constants';
import { configureServiceAuth } from './serviceAuth';
import type {
  DiscoveredSessionClass,
  EdictumSessionConfig,
  EdictumAvailablePlugin,
  EdictumTypeDefinition,
  FlowDefinitionJSON,
  FlowRuntimeStatus,
  FlowValidateResult,
  PluginFlowNodeDefaults,
  ModelConfig,
  ModelType,
  PlatformConfig,
  RuntimeSession,
  SessionClassConfig,
  ConversationCatalog,
  ConversationPlatform,
  PlatformArchiveCatalog,
  PlatformArchiveMessage,
  PlatformArchiveIdentity,
  PlatformArchiveSnapshot,
  PlatformArchiveMutation,
  ConversationDataSnapshot,
  ConversationUser,
  ConversationUserCatalog,
} from './types';
import type { StorageAuditResult } from './storage';
import type {
  ChatHistoryDeleteRequest,
  ChatHistoryDeleteResult,
  ChatHistoryQuery,
  ChatHistoryResult,
  ChatHistoryTrashResult,
} from './chat';

// 唤醒策略试算 (POST /config/wake-dry-run)
export interface WakeDryRunStep {
  text?: string;
  actor?: string;
  advance_seconds?: number;
  at_self?: boolean;
  submit?: boolean;
}

export interface WakeDryRunRequest {
  settings: Record<string, unknown>;
  group_id?: string;
  local_time?: string;
  steps?: WakeDryRunStep[];
  probe?: { text: string; at_self?: boolean; quote_self?: boolean };
}

export interface WakeDryRunDecision {
  triggered: boolean | null;
  rule: string;
  reason: string;
  matched?: string;
  score?: number | null;
}

export interface WakeThresholdPreview {
  applicable?: boolean;
  // 关闭时为 null: 有效来源是 wake_talk_value=0
  value: number | null;
  source: 'explicit' | 'talk_value' | 'default' | 'not_applicable';
  label: string;
  talk_value: number | null;
  // talk_value 是否真的生效; false 且设置了 talk_value 表示被显式阈值覆盖
  talk_value_effective: boolean;
  closed: boolean;
  overridden: boolean;
  hint: string;
}

export interface WakePolicySource {
  value?: unknown;
  source: 'platform' | 'time_rule' | 'group' | 'builtin_default';
  source_index: number | null;
  source_label: string;
}

export interface WakeDryRunResult {
  ok: boolean;
  error?: string;
  resolved?: Record<string, unknown>;
  sources?: Record<string, WakePolicySource>;
  defaults?: Record<string, unknown>;
  explicit?: WakeDryRunDecision;
  automatic?: {
    mode: string;
    observed: number;
    steps: Array<{ index: number; kind: string; observed?: number; claimed?: number; decision?: WakeDryRunDecision }>;
    decision: WakeDryRunDecision;
    deadline_decision: WakeDryRunDecision;
    cooldown_remaining: number;
    threshold?: WakeThresholdPreview;
  };
}

// 后端控制 API 客户端(独立于主后端)
export const controlClient = axios.create({
  timeout: 30000,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
});

configureServiceAuth(controlClient, { currentService: getControlApiUrl });

export interface BackendStatus {
  running: boolean;
  managed: boolean;
  health?: {
    running: boolean;
    adapters?: Record<string, unknown>;
    sessions?: number;
    users?: number;
  };
  probe?: {
    target_service?: 'backend';
    measured_at?: number;
    latency_ms?: number | null;
    state?: string;
  };
}

export interface ControlResult {
  ok: boolean;
  message?: string;
  error?: string;
}

export interface ConfigResult {
  revision?: string;
  ok: boolean;
  config?: Record<string, unknown>;
  path?: string;
  exists?: boolean;
  message?: string;
  error?: string;
}

export interface PlatformConfigResult extends ControlResult {
  revision?: string;
  platforms?: PlatformConfig[];
  adapter_types?: import('./types').AdapterDeclaration[];
  default_session_type?: string;
  exists?: boolean;
}


export interface AsrTestResult extends ControlResult {
  text?: string;
  model?: string;
  language?: string;
  duration?: number;
  elapsed_ms?: number;
  converted_from?: string;
}

export interface SessionClassConfigPayload {
  name: string;
  class_path: string;
  is_async?: boolean;
  enabled?: boolean;
  context_key?: string;
  model_key?: string;
  description?: string;
  params?: Record<string, unknown>;
}

export interface EdictumConfigPayload {
  name: string;
  edictum_type: string;
  enabled?: boolean;
  description?: string;
  model_name?: string;
  params?: Record<string, unknown>;
  plugins?: EdictumSessionConfig['plugins'];
}

export interface EdictumConfigResult extends ControlResult {
  name?: string;
  config?: EdictumSessionConfig;
  /** 保存后的配置修订, 下次更新作为 expected_revision */
  revision?: string;
}

/** 命名配置或插件节点默认已被别处修改; revision 为后端当前修订, 用于"覆盖"重试 */
export class RevisionConflictError extends Error {
  constructor(message: string, public revision: string | null) {
    super(message);
    this.name = 'RevisionConflictError';
  }
}

function revisionConflict(error: unknown): RevisionConflictError | null {
  if (!axios.isAxiosError(error) || error.response?.status !== 409) return null;
  const body = error.response.data as { error?: unknown; revision?: unknown } | undefined;
  const message = typeof body?.error === 'string' && body.error ? body.error : '配置已被其他操作修改';
  return new RevisionConflictError(message, typeof body?.revision === 'string' ? body.revision : null);
}

export function parseModelConfigs(data: unknown): Record<string, ModelConfig> {
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    throw new TypeError('模型配置接口返回了无效数据');
  }

  for (const config of Object.values(data)) {
    if (typeof config !== 'object' || config === null || Array.isArray(config)) {
      throw new TypeError('模型配置接口返回了无效配置项');
    }
  }

  return data as Record<string, ModelConfig>;
}

export interface ImgTestResult {
  ok: boolean;
  error?: string;
  model?: string;
  elapsed_ms?: number;
  images?: Array<{ data_url: string; mime_type: string; width: number; height: number; seed?: number | null }>;
}

export function parseSessionClassConfigs(data: unknown): Record<string, SessionClassConfig> {
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    throw new TypeError('会话类配置接口返回了无效数据');
  }

  for (const config of Object.values(data)) {
    if (typeof config !== 'object' || config === null || Array.isArray(config)) {
      throw new TypeError('会话类配置接口返回了无效配置项');
    }
  }

  return data as Record<string, SessionClassConfig>;
}

export function parseEdictumTypes(data: unknown): EdictumTypeDefinition[] {
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    throw new TypeError('Edictum 类型接口返回了无效数据');
  }
  const types = (data as { types?: unknown }).types;
  if (!Array.isArray(types)) {
    throw new TypeError('Edictum 类型接口缺少 types 数组');
  }
  for (const item of types) {
    if (typeof item !== 'object' || item === null || Array.isArray(item)) {
      throw new TypeError('Edictum 类型接口返回了无效类型项');
    }
  }
  return types as EdictumTypeDefinition[];
}

export function parseEdictumConfigs(data: unknown): Record<string, EdictumSessionConfig> {
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    throw new TypeError('Edictum 配置接口返回了无效数据');
  }
  for (const config of Object.values(data)) {
    if (typeof config !== 'object' || config === null || Array.isArray(config)) {
      throw new TypeError('Edictum 配置接口返回了无效配置项');
    }
  }
  return data as Record<string, EdictumSessionConfig>;
}

export const controlApi = {
  listStickers: async (options: { keyword?: string; cursor?: string; limit?: number } = {}): Promise<import('./types').GroupChatStickerPage> => (await controlClient.get('/api/group-chat/stickers', { params: options })).data,
  uploadSticker: async (file: File, metadata: { name: string; tags: string[]; collection: string; idempotency_key: string }): Promise<{ ok: boolean; sticker: import('./types').GroupChatSticker }> => {
    const form = new FormData();
    form.append('file', file);
    form.append('name', metadata.name);
    form.append('tags', JSON.stringify(metadata.tags));
    form.append('collection', metadata.collection);
    form.append('idempotency_key', metadata.idempotency_key);
    return (await controlClient.post('/api/group-chat/stickers/upload', form, { headers: { 'Content-Type': undefined }, timeout: 60000 })).data;
  },
  nativeStickerCatalog: async (platformId: string): Promise<{ adapter_type: string; items: Array<{ key: string; name: string }> }> => (await controlClient.get('/api/group-chat/native-stickers', { params: { platform_id: platformId } })).data,
  addNativeSticker: async (payload: { platform_id: string; native_key: string; name: string; tags: string[]; collection: string; idempotency_key: string }): Promise<{ ok: boolean; sticker: import('./types').GroupChatSticker }> => (await controlClient.post('/api/group-chat/stickers/native', payload)).data,
  stickerPreview: async (id: string): Promise<{ preview: string | null; name?: string }> => (await controlClient.get(`/api/group-chat/stickers/${encodeURIComponent(id)}/preview`)).data,
  updateSticker: async (id: string, payload: { name: string; tags: string[]; collection: string; enabled: boolean; expected_revision: number; idempotency_key: string }): Promise<{ ok: boolean; sticker: import('./types').GroupChatSticker }> => (await controlClient.patch(`/api/group-chat/stickers/${encodeURIComponent(id)}`, payload)).data,
  deleteSticker: async (id: string, revision: number, key: string): Promise<{ ok: boolean; deleted: boolean }> => (await controlClient.delete(`/api/group-chat/stickers/${encodeURIComponent(id)}`, { data: { expected_revision: revision, idempotency_key: key } })).data,
  groupStickerSettings: async (record: PlatformArchiveIdentity): Promise<import('./types').GroupChatStickerSettings> => (await controlClient.get(`/api/platforms/${encodeURIComponent(record.platform_id)}/group-chat/sticker-settings`, { params: { self_id: record.self_id, chat_id: record.chat_id, conversation_kind: record.conversation_kind } })).data,
  saveGroupStickerSettings: async (record: PlatformArchiveIdentity, collections: string[], revision: number, key: string): Promise<import('./types').GroupChatStickerSettings> => (await controlClient.put(`/api/platforms/${encodeURIComponent(record.platform_id)}/group-chat/sticker-settings`, { collections, expected_revision: revision, idempotency_key: key }, { params: { self_id: record.self_id, chat_id: record.chat_id, conversation_kind: record.conversation_kind } })).data,
  listConversationUsers: async (platformId: string, query = '', offset = 0, type = ''): Promise<ConversationUserCatalog> => (await controlClient.get<ConversationUserCatalog>('/config/conversations/users', { params: { platform_id: platformId || undefined, platform_type: type || undefined, q: query, offset, limit: 40 } })).data,
  getConversationUser: async (platformId: string, userId: string): Promise<{ user: ConversationUser | null }> => (await controlClient.get<{ user: ConversationUser | null }>('/config/conversations/users', { params: { platform_id: platformId, user_id: userId } })).data,
  mutateConversationUser: async (platformId: string, userId: string, data: Record<string, unknown>): Promise<{ ok: boolean; user: ConversationUser | null }> => {
    const result = (await controlClient.post<{ ok: boolean; user: ConversationUser | null; error?: string }>('/config/conversations/users', { ...data, platform_id: platformId, user_id: userId })).data;
    if (!result.ok) throw new Error(result.error || '用户资料修改失败');
    return result;
  },
  listConversationPlatforms: async (): Promise<{ platforms: string[]; items?: ConversationPlatform[] }> => (await controlClient.get<{ platforms: string[]; items?: ConversationPlatform[] }>('/config/conversations/platforms')).data,
  listPlatformArchives: async (query: Record<string, string | number> = {}): Promise<PlatformArchiveCatalog> => (await controlClient.get<PlatformArchiveCatalog>('/config/conversations/archive', { params: query })).data,
  listGroupSummaries: async (record: PlatformArchiveIdentity, query: Record<string, unknown> = {}): Promise<GroupChatSummaryPage> => (await controlClient.get<GroupChatSummaryPage>(`/api/platforms/${encodeURIComponent(record.platform_id)}/group-chat/summaries`, { params: { self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id, ...query }, timeout: 20000 })).data,
  groupSummary: async (record: PlatformArchiveIdentity, summaryId: string): Promise<{ ok: boolean; summary: GroupChatSummary }> => (await controlClient.get<{ ok: boolean; summary: GroupChatSummary }>(`/api/platforms/${encodeURIComponent(record.platform_id)}/group-chat/summaries/${encodeURIComponent(summaryId)}`, { params: { self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id }, timeout: 20000 })).data,
  deleteGroupSummary: async (record: PlatformArchiveIdentity, summary: GroupChatSummary, idempotencyKey: string): Promise<{ ok: boolean }> => (await controlClient.delete<{ ok: boolean }>(`/api/platforms/${encodeURIComponent(record.platform_id)}/group-chat/summaries/${encodeURIComponent(summary.summary_id)}`, { params: { self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id }, data: { expected_revision: summary.revision, idempotency_key: idempotencyKey }, timeout: 20000 })).data,
  platformArchiveData: async (record: PlatformArchiveIdentity, query: Record<string, unknown> = {}): Promise<PlatformArchiveSnapshot> => (await controlClient.post<PlatformArchiveSnapshot>('/config/conversations/archive/data', { platform_id: record.platform_id, self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id, action: 'read', ...query }, { timeout: 20000 })).data,
  platformArchiveMessage: async (record: PlatformArchiveIdentity, messageId: string): Promise<{ ok: boolean; item: PlatformArchiveMessage }> => (await controlClient.post<{ ok: boolean; item: PlatformArchiveMessage }>('/config/conversations/archive/data', { platform_id: record.platform_id, self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id, action: 'message', message_id: messageId }, { timeout: 20000 })).data,
  mutatePlatformArchive: async (record: PlatformArchiveIdentity, action: 'delete' | 'clear' | 'restore', revision: number, options: { message_ids?: string[]; backup_id?: string; delete_memories?: boolean; cancel_reminders?: boolean } = {}): Promise<PlatformArchiveMutation> => (await controlClient.post<PlatformArchiveMutation>('/config/conversations/archive/data', { platform_id: record.platform_id, self_id: record.self_id, conversation_kind: record.conversation_kind, chat_id: record.chat_id, action, expected_revision: revision, ...options }, { timeout: 20000 })).data,
  listConversationRecords: async (platformId: string, query = '', offset = 0, options: { type?: string; filters?: Record<string, string>; conversation?: string; include?: string } = {}): Promise<ConversationCatalog> => (await controlClient.get<ConversationCatalog>('/config/conversations', { params: { platform_id: platformId || undefined, scope: platformId ? undefined : 'all', platform_type: options.type || undefined, conversation_id: options.conversation, include: options.include || undefined, q: query, offset, limit: 40, ...Object.fromEntries(Object.entries(options.filters || {}).map(([key, value]) => [`filter.${key}`, value])) } })).data,
  conversationData: async (platformId: string, conversationId: string, layer: 'context' | 'history', data: Record<string, unknown> = {}): Promise<ConversationDataSnapshot> => (await controlClient.post<ConversationDataSnapshot>('/config/conversations/data', { platform_id: platformId, conversation_id: conversationId, layer, ...data }, { timeout: 20000 })).data,
  refreshChatHistoryStorage: async () => (await controlClient.post<{ storage_size_bytes: number | null; storage_size_updated_at: number | null }>('/chat/history/storage', {}, { timeout: 300000 })).data,
  ragList: async (platformId: string, sessionId: string, kbId: string, signal?: AbortSignal) => (await controlClient.get<RagResult>('/config/rag', { params: { platform_id: platformId, session_id: sessionId, kb_id: kbId }, signal })).data,
  ragAction: async (platformId: string, sessionId: string, payload: Record<string, unknown>, signal?: AbortSignal) => (await controlClient.post<Record<string, unknown>>('/config/rag', payload, { params: { platform_id: platformId, session_id: sessionId }, timeout: 300000, signal })).data,
  pluginModelOptions: async (signal?: AbortSignal) => (await controlClient.get<{ options: ModelOptions }>('/config/plugin-model-options', { signal })).data,
  getSessionPluginConfig: async (platformId: string, sessionId: string, plugin: string) => (await controlClient.get<SessionPluginSettings>('/config/session-plugin-config', { params: { platform_id: platformId, session_id: sessionId, plugin } })).data,
  saveSessionPluginConfig: async (platformId: string, sessionId: string, plugin: string, overrides: Record<string, unknown>, revision: number, tools?: import('./pluginSettings').SessionToolOverrides) => (await controlClient.put<SessionPluginSettings>('/config/session-plugin-config', { overrides, expected_revision: revision, ...tools }, { params: { platform_id: platformId, session_id: sessionId, plugin } })).data,
  // 获取后端状态
  status: async (): Promise<BackendStatus> => {
    const response = await controlClient.get<BackendStatus>('/status');
    return response.data;
  },

  // 启动后端
  start: async (): Promise<ControlResult> => {
    const response = await controlClient.post<ControlResult>('/start');
    return response.data;
  },

  // 停止后端
  stop: async (): Promise<ControlResult> => {
    const response = await controlClient.post<ControlResult>('/stop');
    return response.data;
  },

  // 重启后端
  restart: async (): Promise<ControlResult> => {
    const response = await controlClient.post<ControlResult>('/restart');
    return response.data;
  },

  // 读取配置文件
  getConfig: async (): Promise<ConfigResult> => {
    const response = await controlClient.get<ConfigResult>('/config');
    return response.data;
  },

  // 保存配置文件
  saveConfig: async (config: Record<string, unknown>, revision?: string): Promise<ConfigResult> => {
    const response = await controlClient.put<ConfigResult>('/config', config, { params: { expected_revision: revision } });
    return response.data;
  },

  // 创建默认配置文件
  createDefaultConfig: async (): Promise<ConfigResult> => {
    const response = await controlClient.post<ConfigResult>('/config/default');
    return response.data;
  },

  // 校验配置文件
  validateConfig: async (config: Record<string, unknown>): Promise<ConfigResult> => {
    const response = await controlClient.post<ConfigResult>('/config/validate', config);
    return response.data;
  },

  // 唤醒策略试算: 隔离窗口 + 当前草稿, 不触碰线上状态
  dryRunWake: async (payload: WakeDryRunRequest): Promise<WakeDryRunResult> => {
    const response = await controlClient.post<WakeDryRunResult>('/config/wake-dry-run', payload);
    return response.data;
  },

  // 读取平台配置
  listPlatforms: async (): Promise<PlatformConfigResult> => {
    const response = await controlClient.get<PlatformConfigResult>('/config/platforms');
    return response.data;
  },

  // 创建平台配置
  createPlatform: async (platform: PlatformConfig, revision: string): Promise<PlatformConfigResult> => {
    const response = await controlClient.post<PlatformConfigResult>('/config/platforms', platform, { params: { expected_revision: revision } });
    return response.data;
  },

  // 更新平台配置
  updatePlatform: async (originalId: string, platform: PlatformConfig, revision: string): Promise<PlatformConfigResult> => {
    const response = await controlClient.put<PlatformConfigResult>(
      `/config/platforms/${encodeURIComponent(originalId)}`,
      platform,
      { params: { expected_revision: revision } },
    );
    return response.data;
  },

  // 删除平台配置
  deletePlatform: async (platformId: string, revision: string): Promise<PlatformConfigResult> => {
    const response = await controlClient.delete<PlatformConfigResult>(
      `/config/platforms/${encodeURIComponent(platformId)}`,
      { params: { expected_revision: revision } },
    );
    return response.data;
  },

  listModels: async (type: ModelType, signal?: AbortSignal): Promise<Record<string, ModelConfig>> => {
    const response = await controlClient.get<unknown>('/config/models', {
      params: { type }, signal,
    });
    return parseModelConfigs(response.data);
  },

  revealModelApiKey: async (type: ModelType, name: string): Promise<string> => (
    await controlClient.post<{ api_key: string }>(`/config/models/${type}/${encodeURIComponent(name)}/api-key`)
  ).data.api_key,

  createModel: async (type: ModelType, name: string, config: Partial<ModelConfig>): Promise<ControlResult> => {
    const response = await controlClient.post<ControlResult>(
      `/config/models/${type}/${encodeURIComponent(name)}`,
      config,
    );
    return response.data;
  },

  updateModel: async (type: ModelType, name: string, config: Partial<ModelConfig>): Promise<ControlResult> => {
    const response = await controlClient.patch<ControlResult>(
      `/config/models/${type}/${encodeURIComponent(name)}`,
      config,
    );
    return response.data;
  },

  deleteModel: async (type: ModelType, name: string): Promise<ControlResult> => {
    const response = await controlClient.delete<ControlResult>(
      `/config/models/${type}/${encodeURIComponent(name)}`,
    );
    return response.data;
  },

  testImgConfig: async (name: string, prompt: string): Promise<ImgTestResult> => {
    try {
      return (await controlClient.post<ImgTestResult>(`/config/models/img/${encodeURIComponent(name)}/test`,
        { prompt }, { timeout: 300000 })).data;
    } catch (error) {
      if (axios.isAxiosError(error) && error.response?.status !== 401 && error.response?.status !== 403
        && error.response?.data && typeof error.response.data === 'object') {
        return { ok: false, error: (error.response.data as ImgTestResult).error || '图片生成失败' };
      }
      throw error;
    }
  },

  testAsrConfig: async (name: string, filename: string, audioBase64: string): Promise<AsrTestResult> => {
    try {
      const response = await controlClient.post<AsrTestResult>(
        `/config/models/asr/${encodeURIComponent(name)}/test`,
        { filename, audio_base64: audioBase64 },
        { timeout: 120000 },
      );
      return response.data;
    } catch (error) {
      // 服务端以 4xx/5xx 返回结构化错误时保留其 error 文案, 便于页面直接呈现拒绝原因
      const status = axios.isAxiosError(error) ? error.response?.status : undefined;
      if (status === 401 || status === 403) throw error;
      if (axios.isAxiosError(error) && error.response?.data && typeof error.response.data === 'object') {
        const data = error.response.data as Partial<AsrTestResult>;
        return { ok: false, error: data.error || error.message };
      }
      throw error;
    }
  },

  listSessionClasses: async (signal?: AbortSignal): Promise<Record<string, SessionClassConfig>> => {
    const response = await controlClient.get<unknown>('/config/session-classes', { signal });
    return parseSessionClassConfigs(response.data);
  },

  getSessionClass: async (name: string): Promise<SessionClassConfig> => {
    const response = await controlClient.get<SessionClassConfig>(
      `/config/session-classes/${encodeURIComponent(name)}`,
    );
    return response.data;
  },

  createSessionClass: async (config: SessionClassConfigPayload): Promise<ControlResult> => {
    const response = await controlClient.post<ControlResult>('/config/session-classes', config);
    return response.data;
  },

  updateSessionClass: async (
    name: string,
    config: Partial<SessionClassConfigPayload>,
  ): Promise<ControlResult> => {
    const response = await controlClient.patch<ControlResult>(
      `/config/session-classes/${encodeURIComponent(name)}`,
      config,
    );
    return response.data;
  },

  setSessionClassEnabled: async (name: string, enabled: boolean): Promise<ControlResult> => {
    const action = enabled ? 'enable' : 'disable';
    const response = await controlClient.post<ControlResult>(
      `/config/session-classes/${encodeURIComponent(name)}/${action}`,
    );
    return response.data;
  },

  deleteSessionClass: async (name: string): Promise<ControlResult> => {
    const response = await controlClient.delete<ControlResult>(
      `/config/session-classes/${encodeURIComponent(name)}`,
    );
    return response.data;
  },

  discoverSessionClasses: async (path?: string): Promise<{
    paths: string[];
    results: DiscoveredSessionClass[];
  }> => {
    const query = path ? `?path=${encodeURIComponent(path)}` : '';
    const response = await controlClient.get<{
      paths: string[];
      results: DiscoveredSessionClass[];
    }>(`/config/session/discovery${query}`);
    return response.data;
  },

  createSessionScanDirectory: async (path?: string): Promise<{ ok: boolean; path: string }> => {
    const response = await controlClient.post<{ ok: boolean; path: string }>(
      '/config/session/discovery/directories',
      { path },
    );
    return response.data;
  },

  queryChatHistory: async (query: ChatHistoryQuery = {}): Promise<ChatHistoryResult> => {
    const response = await controlClient.get<ChatHistoryResult>('/chat/history', { params: query });
    return response.data;
  },

  deleteChatHistory: async (data: ChatHistoryDeleteRequest): Promise<ChatHistoryDeleteResult> => {
    const response = await controlClient.post<ChatHistoryDeleteResult>('/chat/history/delete', data);
    return response.data;
  },

  listChatHistoryTrash: async (): Promise<ChatHistoryTrashResult> => {
    const response = await controlClient.get<ChatHistoryTrashResult>('/chat/history/trash');
    return response.data;
  },

  restoreChatHistory: async (archiveId: string): Promise<{ ok: boolean; session_id: string }> => {
    const response = await controlClient.post<{ ok: boolean; session_id: string }>(
      '/chat/history/trash/restore',
      { archive_id: archiveId },
    );
    return response.data;
  },

  purgeChatHistory: async (archiveId: string): Promise<{ ok: boolean }> => {
    const response = await controlClient.post<{ ok: boolean }>(
      '/chat/history/trash/purge',
      { archive_id: archiveId },
    );
    return response.data;
  },

  listEdictumTypes: async (): Promise<EdictumTypeDefinition[]> => {
    const response = await controlClient.get<unknown>('/config/edictum/types');
    return parseEdictumTypes(response.data);
  },

  listPlugins: async (signal?: AbortSignal): Promise<import('./types').ManagedPlugin[]> => {
    const response = await controlClient.get<{ plugins: import('./types').ManagedPlugin[] }>('/config/plugins', { signal });
    return response.data.plugins;
  },

  previewPluginInstall: async (file: File): Promise<import('./types').PluginInstallPreview> => {
    const response = await controlClient.post<import('./types').PluginInstallPreview>('/config/plugins/preview', file, { headers: { 'Content-Type': 'application/zip' }, timeout: 120000 });
    return response.data;
  },

  installPlugin: async (token: string): Promise<{ ok: boolean; plugin: EdictumAvailablePlugin }> => {
    const response = await controlClient.post<{ ok: boolean; plugin: EdictumAvailablePlugin }>('/config/plugins/install', { token });
    return response.data;
  },

  discardPluginPreview: async (token: string): Promise<void> => {
    await controlClient.post('/config/plugins/discard', { token });
  },

  getGlobalPluginConfig: async (name: string, signal?: AbortSignal): Promise<import('./types').GlobalPluginConfig> => {
    return (await controlClient.get<import('./types').GlobalPluginConfig>(`/config/plugins/${encodeURIComponent(name)}/config`, { signal })).data;
  },

  saveGlobalPluginConfig: async (name: string, config: Record<string, unknown>, revision: string, options?: PluginSaveOptions): Promise<import('./types').GlobalPluginConfig> => {
    if (options?.applyRuntime === false) return savePluginConfigOnly(`/config/plugins/${encodeURIComponent(name)}/config`, { config, expected_revision: revision }, options);
    return (await controlClient.put<import('./types').GlobalPluginConfig>(`/config/plugins/${encodeURIComponent(name)}/config`, { config, expected_revision: revision }, { timeout: 120000 })).data;
  },

  reconcilePlugins: async (scope: { plugin_name?: string; kind?: 'chat' | 'edictum'; location_id?: string } = {}): Promise<{ ok: boolean; runtime: import('./types').PluginRuntimeResult[] }> => {
    return (await controlClient.post<{ ok: boolean; runtime: import('./types').PluginRuntimeResult[] }>('/config/plugins/reconcile', scope, { timeout: 120000 })).data;
  },

  getPluginUsages: async (name: string): Promise<import('./types').PluginUsagesResult> => {
    return (await controlClient.get<import('./types').PluginUsagesResult>(`/config/plugins/${encodeURIComponent(name)}/usages`)).data;
  },

  savePluginUsage: async (name: string, location: import('./types').PluginLocation, state: import('./types').PluginLocationState, options?: PluginSaveOptions): Promise<import('./types').PluginUsagesResult> => {
    if (options?.applyRuntime === false) return savePluginConfigOnly(`/config/plugins/${encodeURIComponent(name)}/usages`, { kind: location.kind, location_id: location.id, state, expected_revision: location.revision }, options);
    return (await controlClient.put<import('./types').PluginUsagesResult>(`/config/plugins/${encodeURIComponent(name)}/usages`, { kind: location.kind, location_id: location.id, state, expected_revision: location.revision }, { timeout: 120000 })).data;
  },

  getPluginRuntime: async (name: string, signal?: AbortSignal): Promise<import('./types').PluginRuntimeSnapshot> => {
    return (await controlClient.get<import('./types').PluginRuntimeSnapshot>(`/config/plugins/${encodeURIComponent(name)}/runtime`, { signal })).data;
  },

  listEdictumPlugins: async (): Promise<EdictumAvailablePlugin[]> => {
    const response = await controlClient.get<{ plugins: EdictumAvailablePlugin[] }>(
      '/config/edictum/plugins',
    );
    return response.data.plugins;
  },

  listEdictumSessions: async (signal?: AbortSignal): Promise<Record<string, EdictumSessionConfig>> => {
    const response = await controlClient.get<unknown>('/config/edictum/sessions', { signal });
    return parseEdictumConfigs(response.data);
  },

  getEdictumSession: async (name: string): Promise<EdictumSessionConfig> => {
    const response = await controlClient.get<EdictumSessionConfig>(
      `/config/edictum/sessions/${encodeURIComponent(name)}`,
    );
    return response.data;
  },

  createEdictumSession: async (config: EdictumConfigPayload): Promise<EdictumConfigResult> => {
    const response = await controlClient.post<EdictumConfigResult>(
      '/config/edictum/sessions',
      config,
    );
    return response.data;
  },

  updateEdictumSession: async (
    name: string,
    config: Partial<EdictumConfigPayload>,
    expectedRevision?: string,
  ): Promise<EdictumConfigResult> => {
    try {
      const response = await controlClient.patch<EdictumConfigResult>(
        `/config/edictum/sessions/${encodeURIComponent(name)}`,
        expectedRevision === undefined ? config : { ...config, expected_revision: expectedRevision },
      );
      return response.data;
    } catch (error) {
      throw revisionConflict(error) ?? error;
    }
  },

  validateFlow: async (data: {
    flow: FlowDefinitionJSON;
    conversation_kinds?: Array<'group' | 'private'>;
    platform_id?: string;
    /** 会话级插件配置; 提供时检查 WF 只用了已启用的插件, 省略则跳过这项检查 */
    plugins?: EdictumSessionConfig['plugins'];
  }, signal?: AbortSignal): Promise<FlowValidateResult> => {
    const response = await controlClient.post<FlowValidateResult>('/config/edictum/flow/validate', data, { signal });
    return response.data;
  },

  getFlowRuntime: async (platformId: string, sessionId: string, signal?: AbortSignal): Promise<FlowRuntimeStatus> => {
    const response = await controlClient.get<FlowRuntimeStatus>('/config/edictum/flow/runtime', {
      params: { platform_id: platformId, session_id: sessionId },
      signal,
    });
    return response.data;
  },

  getPluginFlowNodeDefaults: async (plugin: string, signal?: AbortSignal): Promise<PluginFlowNodeDefaults> => {
    const response = await controlClient.get<PluginFlowNodeDefaults>(
      `/config/plugins/${encodeURIComponent(plugin)}/flow-nodes`, { signal });
    return response.data;
  },

  // 整张表替换: config 必须包含该插件全部要保存的节点; 冲突抛 RevisionConflictError
  savePluginFlowNodeDefaults: async (
    plugin: string,
    config: Record<string, { version?: number; config: Record<string, unknown> }>,
    expectedRevision: string,
  ): Promise<PluginFlowNodeDefaults> => {
    try {
      const response = await controlClient.put<PluginFlowNodeDefaults>(
        `/config/plugins/${encodeURIComponent(plugin)}/flow-nodes`,
        { config, expected_revision: expectedRevision },
      );
      return response.data;
    } catch (error) {
      throw revisionConflict(error) ?? error;
    }
  },

  setEdictumSessionEnabled: async (
    name: string,
    enabled: boolean,
  ): Promise<EdictumConfigResult> => {
    const action = enabled ? 'enable' : 'disable';
    const response = await controlClient.post<EdictumConfigResult>(
      `/config/edictum/sessions/${encodeURIComponent(name)}/${action}`,
    );
    return response.data;
  },

  deleteEdictumSession: async (name: string): Promise<ControlResult> => {
    const response = await controlClient.delete<ControlResult>(
      `/config/edictum/sessions/${encodeURIComponent(name)}`,
    );
    return response.data;
  },

  listSessionInstances: async (): Promise<{ sessions: RuntimeSession[] }> => {
    const response = await controlClient.get<{ sessions: RuntimeSession[] }>(
      '/config/session-instances',
    );
    return response.data;
  },

  createSessionInstance: async (data: {
    class_name?: string;
    session_provider?: string;
    session_type?: string;
    session_id?: string;
    platform_id?: string;
    adapter_id?: string;
    llm_name?: string;
    params?: Record<string, unknown>;
  }): Promise<{ ok: boolean; session: RuntimeSession }> => {
    const response = await controlClient.post<{ ok: boolean; session: RuntimeSession }>(
      '/config/session-instances',
      data,
    );
    return response.data;
  },

  deleteSessionInstance: async (platformId: string, sessionId: string): Promise<{
    ok: boolean;
    deleted_count: number;
    deleted_ids: string[];
  }> => {
    const response = await controlClient.delete<{
      ok: boolean;
      deleted_count: number;
      deleted_ids: string[];
    }>(`/config/session-instances/${encodeURIComponent(sessionId)}?platform_id=${encodeURIComponent(platformId)}`);
    return response.data;
  },

  bulkDeleteSessionInstances: async (data: {
    mode: 'empty' | 'single' | 'selected';
    session_refs?: Array<{ platform_id: string; session_id: string }>;
  }): Promise<{
    ok: boolean;
    deleted_count: number;
    deleted_ids: string[];
  }> => {
    const response = await controlClient.post<{
      ok: boolean;
      deleted_count: number;
      deleted_ids: string[];
    }>('/config/session-instances/bulk-delete', data);
    return response.data;
  },

  auditStorage: async (): Promise<StorageAuditResult> => {
    const response = await controlClient.get<StorageAuditResult>('/storage/audit');
    return response.data;
  },

  cleanupStorage: async (itemIds: string[]): Promise<{
    ok: boolean;
    results: Array<{ item_id: string; ok: boolean; error?: string }>;
  }> => {
    const response = await controlClient.post<{
      ok: boolean;
      results: Array<{ item_id: string; ok: boolean; error?: string }>;
    }>('/storage/cleanup', { item_ids: itemIds });
    return response.data;
  },

  restoreStorageArchive: async (platformId: string, archiveId: string): Promise<{
    ok: boolean;
    platform_id: string;
    session_id: string;
    archive_id: string;
  }> => {
    const response = await controlClient.post<{
      ok: boolean;
      platform_id: string;
      session_id: string;
      archive_id: string;
    }>('/storage/trash/restore', {
      platform_id: platformId,
      archive_id: archiveId,
    });
    return response.data;
  },

  purgeStorageArchive: async (platformId: string, archiveId: string): Promise<{ ok: boolean }> => {
    const response = await controlClient.post<{ ok: boolean }>('/storage/trash/purge', {
      platform_id: platformId,
      archive_id: archiveId,
    });
    return response.data;
  },

  purgeStorageArchives: async (data: {
    archive_refs?: Array<{ platform_id: string; archive_id: string }>;
    older_than_days?: number;
    platform_id?: string;
  }): Promise<{
    ok: boolean;
    results: Array<{ platform_id: string; archive_id: string; ok: boolean; error?: string }>;
  }> => {
    const response = await controlClient.post<{
      ok: boolean;
      results: Array<{ platform_id: string; archive_id: string; ok: boolean; error?: string }>;
    }>('/storage/trash/purge-batch', data);
    return response.data;
  },
};
