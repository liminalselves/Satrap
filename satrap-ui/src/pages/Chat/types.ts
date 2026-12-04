import type {
  Attachment,
  ContextTurnStats,
  OutputFile,
  ResponseMetadata,
  ToolCall,
  TurnInputItem,
} from '@/api/chat';
import type { Conversation as ConversationState } from './conversations';
import type { LocalMessageSegment } from './streaming';

// 消息角色
export type MessageRole = 'user' | 'assistant';

export interface LocalResponseVariant {
  responseMetadata?: ResponseMetadata | null;
  outputFiles?: OutputFile[];
  variantIndex: number;
  content: string;
  thinking?: string;
  toolCalls: ToolCall[];
  segments?: LocalMessageSegment[];
  contextStats?: ContextTurnStats | null;
}

// 单条消息
export interface ChatMessage {
  responseMetadata?: ResponseMetadata | null;
  outputFiles?: OutputFile[];
  id: string;
  // React 渲染键: 本地乐观消息被服务端同一轮次替换时沿用, 避免气泡重建闪烁
  renderKey?: string;
  role: MessageRole;
  content: string;
  timestamp: number;
  // 思考流内容 (聚合, 兼容旧数据)
  thinking?: string;
  // 工具调用明细 (聚合, 兼容旧数据)
  toolCalls?: ToolCall[];
  // 附件列表
  attachments?: Attachment[];
  // 流式输出中标记
  streaming?: boolean;
  // 对应后端 turn.id 与 turn_index (steer 与 fork 使用)
  turnId?: number;
  turnIndex?: number;
  turnSource?: 'user' | 'background';
  worktreeId?: string | null;
  turnInputs?: TurnInputItem[];
  // 同一用户输入对应的多个助手回复
  variants?: LocalResponseVariant[];
  // 当前激活的回复版本
  activeVariant?: number;
  // 已持久化的回复版本总数
  variantCount?: number;
  variantIndices?: number[];
  // 分段内容 (按时间顺序, 用于流式渲染)
  segments?: LocalMessageSegment[];
  // 本回复版本对应的上下文准备和 API token 统计
  contextStats?: ContextTurnStats | null;
}

// 聊天设置
export interface ChatSettings {
  model: string;   // 模型配置名
  think: string;   // 思考强度, default 不发送思考参数
  temperature: number | null;   // 会话温度覆盖, null 跟随模型配置
  requestTemperature?: number | null;   // 后端解析的下一轮拟发送温度, null 表示不发送
  commandHistoryEnabled: boolean;   // 是否将已执行命令及回复写入模型上下文
  defaultAgentPromptEnabled: boolean;   // 是否在本会话补充内置 Agent 提示
  maxIterations?: number;   // 最大工具迭代次数, undefined 沿用会话定义默认
  systemPrompt: string;   // 系统提示词
}

// 一个会话
export type Conversation = ConversationState<ChatMessage>;
