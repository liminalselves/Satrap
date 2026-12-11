import type { DebugEvent, DebugLineage, DebugRequest, DiagnosticLevel } from '@/api/debugLogging';

export type DiagnosticTone = 'normal' | 'warning' | 'error' | 'neutral' | 'unknown';
// 外框颜色是诊断语义的唯一载体, 四类在深浅主题下都必须可区分
export const diagnosticBorders: Record<DiagnosticTone, string> = {
  normal: 'border-2 !border-[rgb(var(--rgb-accent)/0.55)]',
  warning: 'border-2 !border-[rgb(var(--rgb-orange)/0.7)]',
  error: 'border-2 !border-[rgb(var(--rgb-red)/0.7)]',
  neutral: 'border-2 !border-[var(--glass-border-strong)]',
  unknown: 'border-2 !border-[var(--glass-border-strong)]',
};

/** 诊断类别对应的染色, 用于图标, 侧条与提示胶囊 */
export const diagnosticTints: Record<DiagnosticTone, string> = {
  normal: 'tint-accent',
  warning: 'tint-orange',
  error: 'tint-red',
  neutral: '',
  unknown: '',
};
const neutralStatuses = new Set(['cancelled', 'skipped', 'pending', 'ready', 'waiting', 'needs_attention', 'ask', 'deny', 'rejected', 'expired']);
const categories: Record<string, string> = {
  request: '请求', queue: '排队', projection: '输入投影', projection_input: '模型输入准备', context: '上下文绑定',
  context_preparation: '上下文处理', context_reset: '上下文重置', context_fork: '创建分支', context_variant: '切换回复版本',
  session: '会话执行', session_result: '会话返回', model: '模型调用', tool: '工具调用', tool_result: '工具返回',
  approval: '执行审批', platform_approval: '平台审批', delivery: '平台发送', reply: '生成回复', chat_delivery: 'Chat 交付',
  chat: 'Chat 请求', execution_run: '工作流', preprocessor: '前处理', request_error: '请求异常',
};
const states: Record<string, string> = {
  completed: '已完成', success: '成功', ok: '成功', returned: '已返回', accepted: '已接受', failed: '失败', timeout: '超时',
  cancelled: '已取消', skipped: '未执行', pending: '待审批', ready: '待执行', waiting: '等待中', needs_attention: '待处理',
  ask: '等待确认', deny: '已拒绝', rejected: '已拒绝', expired: '已过期', queued: '已排队', saved: '已保存', deleted: '已删除',
  already_exists: '已存在', approved: '已批准', unknown: '结果未确认', partial: '部分完成', interrupted: '未确认中断',
  sent: '已发送', published: '已发布', uploaded: '已上传',
};

/**
 * 从明确分类选择颜色, 中性状态不覆盖已确认的问题级别
 *
 * 参数:
 * - level: 后端确认的问题级别, 旧接口可能没有此字段
 * - status: 执行结果或等待状态
 * - incomplete: 是否存在观测缺口, 默认 false
 *
 * 返回:
 * - 独立于执行结果的展示颜色类别
 */
export function diagnosticTone(level: DiagnosticLevel | undefined, status: string, incomplete = false): DiagnosticTone {
  if (level === 'error') return 'error';
  if (level === 'warning' || incomplete) return 'warning';
  if (neutralStatuses.has(status)) return 'neutral';
  return level === 'info' ? 'normal' : 'unknown';
}

/**
 * 读取有界的标题字段, 不解析工具或模型正文
 *
 * 参数:
 * - value: 待展示的摘要值
 *
 * 返回:
 * - 最多 120 字符的文本, 非字符串返回空字符串
 */
function text(value: unknown): string {
  return typeof value === 'string' ? value.slice(0, 120) : '';
}

/**
 * 保留业务终态, 另行提示链路中发生过的问题
 *
 * 参数:
 * - request: 请求摘要及最高问题级别
 *
 * 返回:
 * - 问题提示, 普通请求返回空字符串
 */
export function requestHint(request: DebugRequest): string {
  if (request.diagnostic_level === 'error') return '含系统错误';
  if (request.incomplete) return '记录不完整';
  if (request.diagnostic_level === 'warning') return '含调用问题';
  return !request.diagnostic_level || request.diagnostic_level === 'unknown' ? '旧记录未分类' : '';
}

/**
 * 返回事件标题和可访问的颜色说明, 缺少分类时不猜测历史错误原因
 *
 * 参数:
 * - event: 不包含正文的事件摘要
 *
 * 返回:
 * - 标题, 外框类别和辅助文字标签
 */
export function eventPresentation(event: DebugEvent): { title: string; tone: DiagnosticTone; label: string } {
  const raw = event.metadata.diagnostic_level;
  const level = raw === 'info' || raw === 'warning' || raw === 'error' || raw === 'unknown' ? raw : undefined;
  const status = text(event.metadata.result_status) || event.status;
  const tone = diagnosticTone(level, status);
  const kind = text(event.metadata.error_kind), code = text(event.metadata.error_code);
  const problem = kind === 'model_input' ? code === 'not_found' ? '工具不存在' : '参数或调用错误'
    : kind === 'business_rejection' ? code === 'revision_conflict' ? '版本冲突' : '调用被拒绝'
      : kind === 'observation_gap' ? '记录不完整' : kind === 'uncertain_result' ? '结果待确认'
        : tone === 'error' ? '系统错误' : tone === 'warning' ? '未分类失败' : '';
  const stage = problem ? (status === 'partial' ? `部分完成 · ${problem}` : problem)
    : states[status] || (event.phase === 'start' ? '开始' : event.phase === 'end' ? '结束' : '更新');
  const name = text(event.metadata.name) || text(event.metadata.model);
  return { title: [categories[event.category] || event.category, name, stage].filter(Boolean).join(' · '), tone,
    label: problem || (tone === 'unknown' ? '旧记录未分类' : tone === 'neutral' ? states[status] || status : '正常') };
}

/**
 * 将浏览增量转换为可读摘要, 完整快照仍由独立入口读取
 *
 * 参数:
 * - value: 已授权的模型输入增量响应
 *
 * 返回:
 * - 默认正文及变化范围说明, 旧格式直接显示原始资料
 */
export function inputDeltaPresentation(value: unknown): { text: string; summary?: string } {
  if (!value || typeof value !== 'object' || !('view' in value) || value.view !== 'delta'
    || !('messages' in value) || !Array.isArray(value.messages)) return { text: JSON.stringify(value, null, 2) };
  const data = value as Record<string, unknown>;
  const count = (key: string) => typeof data[key] === 'number' ? data[key] : 0;
  const unit = data.sequence_key === 'input' ? '输入项' : '消息';
  const summary = data.basis === 'previous_model_input'
    ? `相对本次请求的上一次模型输入: 新增或变更 ${value.messages.length} 条, 移除 ${count('removed_messages')} 条, 隐藏未变${unit} ${Number(count('hidden_prefix_messages')) + Number(count('hidden_suffix_messages'))} 条`
    : data.basis === 'initial_input' ? `首次输入没有用户消息分界, 展示当前 ${value.messages.length} 条${unit}`
      : `首次输入: 从最近一条用户消息开始展示 ${value.messages.length} 条${unit}, 更早历史 ${count('hidden_prefix_messages')} 条已隐藏`;
  return { summary: summary + (data.baseline_unavailable ? '; 对比基线不可用, 已改为展示最近输入' : ''),
    text: JSON.stringify({ [data.sequence_key === 'input' ? 'input' : 'messages']: value.messages, changed_parameters: data.changed_parameters, removed_parameters: data.removed_parameters }, null, 2) };
}

export interface SpanTreeItem {
  event: DebugEvent;
  depth: number;
  childCount: number;
}

export interface SpanTreeResult {
  items: SpanTreeItem[];
  hasNestedSpans: boolean;
}

/**
 * 根据 span_id 与 parent_span_id 构造执行步骤树 (防止环与孤儿节点丢失)
 *
 * 参数:
 * - events: 当前请求已加载的事件列表
 *
 * 返回:
 * - 带缩进深度与子步骤计数的展示序列, 无嵌套时保持原时间顺序
 */
export function buildSpanTree(events: readonly DebugEvent[]): SpanTreeResult {
  if (!events.length) return { items: [], hasNestedSpans: false };
  const spanAnchor = new Map<string, string>();
  const spanAnchorPhase = new Map<string, string>();
  for (const event of events) {
    if (!event.span_id) continue;
    const prevPhase = spanAnchorPhase.get(event.span_id);
    if (prevPhase === undefined || (event.phase === 'start' && prevPhase !== 'start')) {
      spanAnchor.set(event.span_id, event.event_id);
      spanAnchorPhase.set(event.span_id, event.phase);
    }
  }
  const bySpan = new Map<string, DebugEvent[]>();
  const childrenByParentSpan = new Map<string, DebugEvent[]>();
  const roots: DebugEvent[] = [];
  for (const event of events) {
    if (event.span_id) {
      const list = bySpan.get(event.span_id) ?? [];
      list.push(event);
      bySpan.set(event.span_id, list);
    }
    const parentId = event.parent_span_id;
    const hasParent = Boolean(parentId && parentId !== event.span_id && spanAnchor.has(parentId));
    if (hasParent) {
      const list = childrenByParentSpan.get(parentId) ?? [];
      list.push(event);
      childrenByParentSpan.set(parentId, list);
    } else {
      roots.push(event);
    }
  }
  const hasNestedSpans = childrenByParentSpan.size > 0;
  if (!hasNestedSpans) {
    return {
      items: events.map((event) => ({ event, depth: 0, childCount: 0 })),
      hasNestedSpans: false,
    };
  }

  const emitted = new Set<string>();
  const items: SpanTreeItem[] = [];

  const emitNode = (event: DebugEvent, depth: number) => {
    if (emitted.has(event.event_id)) return;
    emitted.add(event.event_id);
    const isAnchor = Boolean(event.span_id && spanAnchor.get(event.span_id) === event.event_id);
    const childEvents = isAnchor ? (childrenByParentSpan.get(event.span_id) ?? []) : [];
    items.push({ event, depth, childCount: childEvents.length });
    if (isAnchor && event.phase === 'start') {
      for (const child of childEvents) emitNode(child, depth + 1);
      for (const sibling of bySpan.get(event.span_id) ?? []) {
        if (sibling.event_id !== event.event_id) emitNode(sibling, depth);
      }
    } else if (isAnchor) {
      for (const child of childEvents) emitNode(child, depth + 1);
    }
  };

  for (const root of roots) emitNode(root, 0);
  // 兜底: 若 parent_span_id 形成环导致部分事件未被访问, 按原始顺序补齐
  if (emitted.size < events.length) {
    for (const event of events) {
      if (!emitted.has(event.event_id)) emitNode(event, 0);
    }
  }
  return { items, hasNestedSpans: true };
}

export interface LineageTreeNode {
  request: DebugRequest;
  depth: number;
  isFocus: boolean;
  isRoot: boolean;
  onAncestorPath: boolean;
  childCount: number;
}

/**
 * 将后端返回的谱系节点整理为自根向分支展开的树列表
 *
 * 参数:
 * - lineage: /api/debug/lineage 返回的完整谱系描述
 *
 * 返回:
 * - 带深度与溯源高亮标识的有序树节点
 */
export function buildLineageTree(lineage: DebugLineage): LineageTreeNode[] {
  const byId = new Map<string, DebugRequest>();
  const children = new Map<string, DebugRequest[]>();
  for (const node of lineage.nodes) {
    byId.set(node.request_id, node);
  }
  for (const node of lineage.nodes) {
    const parent = node.parent_request_id;
    if (parent && parent !== node.request_id && byId.has(parent)) {
      const list = children.get(parent) ?? [];
      list.push(node);
      children.set(parent, list);
    }
  }
  const sortNodes = (list: DebugRequest[]) =>
    [...list].sort((a, b) => (a.started_at - b.started_at) || a.request_id.localeCompare(b.request_id));
  const ancestorSet = new Set(lineage.ancestor_chain);
  const visited = new Set<string>();
  const result: LineageTreeNode[] = [];

  const visit = (node: DebugRequest, depth: number) => {
    if (visited.has(node.request_id)) return;
    visited.add(node.request_id);
    const kids = sortNodes(children.get(node.request_id) ?? []);
    result.push({
      request: node,
      depth,
      isFocus: node.request_id === lineage.focus_request_id,
      isRoot: node.request_id === lineage.root_request_id,
      onAncestorPath: ancestorSet.has(node.request_id),
      childCount: kids.length,
    });
    for (const kid of kids) visit(kid, depth + 1);
  };

  const root = byId.get(lineage.root_request_id);
  if (root) visit(root, 0);
  for (const node of sortNodes(lineage.nodes)) {
    if (!visited.has(node.request_id)) visit(node, 0);
  }
  return result;
}

export interface RequestLineageGroup {
  head: DebugRequest;
  related: DebugRequest[];
  hasLinks: boolean;
}

/**
 * 按 parent_request_id 聚合同页已加载的关联请求, 以最新终末请求作为溯源起点
 */
export function groupRequestLineages(requests: readonly DebugRequest[]): {
  groups: RequestLineageGroup[];
  hasLinkedRequests: boolean;
} {
  if (!requests.length) return { groups: [], hasLinkedRequests: false };
  const byId = new Map(requests.map((item) => [item.request_id, item]));
  const neighbors = new Map<string, Set<string>>();
  for (const item of requests) {
    neighbors.set(item.request_id, new Set());
  }
  let hasLinkedRequests = false;
  for (const item of requests) {
    if (item.parent_request_id || (item.child_count ?? 0) > 0) hasLinkedRequests = true;
    const parent = item.parent_request_id;
    if (parent && parent !== item.request_id && byId.has(parent)) {
      neighbors.get(item.request_id)?.add(parent);
      neighbors.get(parent)?.add(item.request_id);
    }
  }
  const visited = new Set<string>();
  const groups: RequestLineageGroup[] = [];
  for (const item of requests) {
    if (visited.has(item.request_id)) continue;
    const component: DebugRequest[] = [];
    const queue = [item.request_id];
    visited.add(item.request_id);
    while (queue.length) {
      const id = queue.shift() as string;
      const node = byId.get(id);
      if (node) component.push(node);
      for (const next of neighbors.get(id) ?? []) {
        if (!visited.has(next)) {
          visited.add(next);
          queue.push(next);
        }
      }
    }
    component.sort((a, b) => (b.updated_at - a.updated_at) || (b.started_at - a.started_at) || a.request_id.localeCompare(b.request_id));
    const [head, ...related] = component;
    groups.push({ head, related, hasLinks: related.length > 0 || Boolean(head.parent_request_id) || (head.child_count ?? 0) > 0 });
  }
  return { groups, hasLinkedRequests };
}
