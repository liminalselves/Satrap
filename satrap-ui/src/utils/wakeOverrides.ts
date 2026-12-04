// 群/时段唤醒覆盖的行编辑模型: 继承 / 显式关闭 / 显式值 三态与 JSON 互转
// 可覆盖字段与取值范围来自生成的策略字段契约; 本文件只保留编辑器的文案与控件形态
import { overrideFieldKeys, policyField, rangeText, validatePolicySettings } from '@/utils/wakePolicyContract';
import type { PolicyField } from '@/utils/wakePolicyContract';

export type OverrideState = 'inherit' | 'off' | 'value';

export interface OverrideFieldDef {
  key: string;
  label: string;
  kind: 'select' | 'number' | 'bool' | 'lines';
  options?: { value: string; label: string }[];
  // 显式关闭时写入的值; undefined 表示该字段不支持"关闭"态
  offValue?: unknown;
  offLabel?: string;
  placeholder?: string;
  min?: number;
  max?: number;
  // 排他上界: HTML max 表达不了, 由行校验器保证
  maxExclusive?: number;
  integer?: boolean;
  // 仅群覆盖可用 (时段规则只允许自动参与参数)
  groupOnly?: boolean;
}

// 编辑器字段顺序与文案: 顺序是界面决策, 契约只决定字段集合与取值范围
const OVERRIDE_FIELD_ORDER = [
  'wake_mode',
  'wake_talk_value',
  'wake_message_threshold',
  'wake_cooldown',
  'wake_score_threshold',
  'wake_max_wait',
  'wake_question_weight',
  'wake_address_weight',
  'wake_backlog_weight',
  'wake_reply_penalty',
  'wake_words',
  'wake_aliases',
  'reply_with_quote',
  'reply_with_mention',
  'quote_lookup',
  'forward_lookup',
  'wake_on_quote_self',
];

const OVERRIDE_LABELS: Record<string, string> = {
  wake_mode: '自动参与模式',
  wake_talk_value: '发言频率偏好',
  wake_message_threshold: '消息条数阈值',
  wake_cooldown: '冷却秒数',
  wake_score_threshold: '必要性评分阈值',
  wake_max_wait: '最长等待秒数',
  wake_question_weight: '问题权重',
  wake_address_weight: '指向性权重',
  wake_backlog_weight: '积压权重',
  wake_reply_penalty: '已回复惩罚',
  wake_words: '唤醒词',
  wake_aliases: '机器人别名',
  reply_with_quote: '回复引用原消息',
  reply_with_mention: '回复 @发送者',
  quote_lookup: '回源引用原文',
  forward_lookup: '回源合并转发',
  wake_on_quote_self: '引用机器人时唤醒',
};

const OVERRIDE_PLACEHOLDERS: Record<string, string> = {
  wake_talk_value: '0.05–1',
  wake_message_threshold: '1–32',
  wake_score_threshold: '0–1',
  wake_max_wait: '0 关闭',
  wake_words: '每行一个',
  wake_aliases: '每行一个',
};

const OVERRIDE_OFF_LABELS: Record<string, string> = {
  wake_mode: '关闭自动参与',
  wake_talk_value: '不自动参与',
  wake_words: '清空继承词表',
  wake_aliases: '清空继承别名',
};

const MODE_OPTION_LABELS: Record<string, string> = {
  all: '每条消息触发',
  frequency: '按消息数量触发',
  necessity: '按必要性评分',
};

function editorKind(field: PolicyField): OverrideFieldDef['kind'] {
  if (field.kind === 'enum') return 'select';
  if (field.kind === 'int' || field.kind === 'number') return 'number';
  if (field.kind === 'words') return 'lines';
  return 'bool';
}

// 关闭态选项: 契约枚举去掉关闭值, 文案由编辑器提供
function editorOptions(field: PolicyField): { value: string; label: string }[] | undefined {
  if (field.kind !== 'enum') return undefined;
  return (field.enum ?? [])
    .filter((value) => value !== field.off_value)
    .map((value) => ({ value, label: MODE_OPTION_LABELS[value] ?? value }));
}

function toFieldDef(key: string): OverrideFieldDef {
  const field = policyField(key);
  if (!field) throw new Error(`策略字段契约缺少覆盖字段: ${key}`);
  const range = rangeText(field);
  // label 的范围文本按含上界/排他上界/只有下界生成, placeholder 的语义提示保留手写
  const label = field.kind === 'int' || field.kind === 'number'
    ? `${OVERRIDE_LABELS[key] ?? key}${range ? ` (${range})` : ''}`
    : OVERRIDE_LABELS[key] ?? key;
  return {
    key,
    label,
    kind: editorKind(field),
    options: editorOptions(field),
    offValue: field.off_value,
    offLabel: OVERRIDE_OFF_LABELS[key],
    placeholder: OVERRIDE_PLACEHOLDERS[key],
    min: field.min,
    max: field.max,
    maxExclusive: field.max_exclusive,
    integer: field.kind === 'int' || field.integer === true,
    groupOnly: field.scope === 'group',
  };
}

export const OVERRIDE_FIELDS: OverrideFieldDef[] = OVERRIDE_FIELD_ORDER.map(toFieldDef);

export const GROUP_OVERRIDE_FIELDS = OVERRIDE_FIELDS;

const OVERRIDE_FIELD_KEYS = new Set(overrideFieldKeys('time'));

export const TIME_RULE_FIELDS = OVERRIDE_FIELDS.filter((field) => OVERRIDE_FIELD_KEYS.has(field.key));

export interface GroupOverrideRow {
  // 稳定本地行标识: 新增/删除/重排过程中不以数组下标作为身份
  rowId: string;
  id: string;
  override: Record<string, unknown>;
}

export interface TimeRuleRow {
  rowId: string;
  start: string;
  end: string;
  settings: Record<string, unknown>;
}

export interface RowIssue {
  rowId: string;
  field: string;
  message: string;
}

interface RowsConversion<T> {
  // 可提交的规范化值: 只在没有 issue 时使用
  value: T;
  // 保留在草稿里的字段级错误: 有错误时阻止保存与试算, 但不删除行
  issues: RowIssue[];
}

let rowSequence = 0;

function nextRowId(kind: string): string {
  rowSequence += 1;
  return `${kind}-row-${rowSequence}`;
}

export function newGroupRow(): GroupOverrideRow {
  return { rowId: nextRowId('group'), id: '', override: {} };
}

export function newTimeRow(): TimeRuleRow {
  return { rowId: nextRowId('time'), start: '23:00', end: '07:00', settings: {} };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

// 兼容历史 JSON 文本形态, 解析失败回退为空
function parseOverrideJson(value: unknown, fallback: unknown): unknown {
  if (typeof value !== 'string') return value;
  if (!value.trim()) return fallback;
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return fallback;
  }
}

// 数组 offValue (清空词表 []) 必须按内容比较: 解析后的数组与定义中的字面量不是同一引用
function isOffValue(value: unknown, offValue: unknown): boolean {
  if (value === offValue) return true;
  if (Array.isArray(value) && Array.isArray(offValue)) {
    return value.length === offValue.length && value.every((item, index) => item === offValue[index]);
  }
  return false;
}

export function fieldState(override: Record<string, unknown>, def: OverrideFieldDef): OverrideState {
  if (!(def.key in override)) return 'inherit';
  if (def.offValue !== undefined && isOffValue(override[def.key], def.offValue)) return 'off';
  return 'value';
}

export function fieldValue(override: Record<string, unknown>, def: OverrideFieldDef): unknown {
  const value = override[def.key];
  if (value !== undefined) return value;
  if (def.kind === 'number') {
    const base = def.min ?? 1;
    // 避免显式值默认恰好等于 offValue (如 wake_talk_value 的 min=0 === offValue=0) 导致切到显式值立刻弹回关闭态
    if (def.offValue !== undefined && isOffValue(base, def.offValue)) {
      if (def.max !== undefined && def.max > base) {
        return def.integer ? Math.min(def.max, base + 1) : Number(((base + def.max) / 2).toFixed(2));
      }
      return base + 1;
    }
    return base;
  }
  if (def.kind === 'select') return def.options?.[0]?.value ?? '';
  if (def.kind === 'lines') return [];
  return true;
}

export function applyField(
  override: Record<string, unknown>,
  def: OverrideFieldDef,
  state: OverrideState,
  value?: unknown,
): Record<string, unknown> {
  const next = { ...override };
  if (state === 'inherit') delete next[def.key];
  else if (state === 'off') next[def.key] = def.offValue;
  else if (value === undefined || Number.isNaN(value)) {
    // 从显式关闭切换到显式值时, 不沿用旧的 offValue, 改取默认显式值
    const existing = override[def.key];
    const source = existing !== undefined && def.offValue !== undefined && isOffValue(existing, def.offValue)
      ? {}
      : override;
    next[def.key] = fieldValue(source, def);
  } else {
    next[def.key] = value;
  }
  return next;
}

export function toGroupRows(value: unknown): GroupOverrideRow[] {
  const parsed = parseOverrideJson(value, {});
  if (!isRecord(parsed)) return [];
  return Object.entries(parsed)
    .filter(([, override]) => isRecord(override))
    .map(([id, override]) => ({ rowId: nextRowId('group'), id, override: { ...(override as Record<string, unknown>) } }));
}

const GROUP_ID_PATTERN = /^[1-9]\d*$/;

function overrideIssues(rowId: string, context: 'group' | 'time', settings: Record<string, unknown>): RowIssue[] {
  return validatePolicySettings(context, settings, (key) => OVERRIDE_LABELS[key] ?? key)
    .map((issue) => ({ rowId, field: issue.key, message: issue.message }));
}

export function fromGroupRows(rows: GroupOverrideRow[]): RowsConversion<Record<string, Record<string, unknown>>> {
  const value: Record<string, Record<string, unknown>> = {};
  const issues: RowIssue[] = [];
  for (const row of rows) {
    const id = row.id.trim();
    if (!id) {
      issues.push({ rowId: row.rowId, field: 'id', message: '群号不能为空, 请补全或删除该行' });
      continue;
    }
    if (!GROUP_ID_PATTERN.test(id)) {
      issues.push({ rowId: row.rowId, field: 'id', message: '群号必须为正整数' });
      continue;
    }
    if (id in value) {
      issues.push({ rowId: row.rowId, field: 'id', message: `群号 ${id} 重复, 请删除其中一行` });
      continue;
    }
    // 字段级错误保留在草稿里并阻止保存, 不删除行也不静默丢弃取值
    const fieldIssues = overrideIssues(row.rowId, 'group', row.override);
    if (fieldIssues.length) {
      issues.push(...fieldIssues);
      continue;
    }
    // 完整且全部字段继承的行允许规范化为不写覆盖
    if (Object.keys(row.override).length === 0) continue;
    value[id] = row.override;
  }
  return { value, issues };
}

export function toTimeRows(value: unknown): TimeRuleRow[] {
  const parsed = parseOverrideJson(value, []);
  if (!Array.isArray(parsed)) return [];
  const rows: TimeRuleRow[] = [];
  for (const item of parsed) {
    if (!isRecord(item)) continue;
    rows.push({
      rowId: nextRowId('time'),
      start: typeof item.start === 'string' ? item.start : '',
      end: typeof item.end === 'string' ? item.end : '',
      settings: isRecord(item.settings) ? { ...item.settings } : {},
    });
  }
  return rows;
}

const TIME_PATTERN = /^(?:[01]\d|2[0-3]):[0-5]\d$/;

export function fromTimeRows(rows: TimeRuleRow[]): RowsConversion<Array<{ start: string; end: string; settings: Record<string, unknown> }>> {
  const value: Array<{ start: string; end: string; settings: Record<string, unknown> }> = [];
  const issues: RowIssue[] = [];
  for (const row of rows) {
    const startValid = TIME_PATTERN.test(row.start);
    const endValid = TIME_PATTERN.test(row.end);
    if (!startValid) issues.push({ rowId: row.rowId, field: 'start', message: '开始时间必须为 HH:MM' });
    if (!endValid) issues.push({ rowId: row.rowId, field: 'end', message: '结束时间必须为 HH:MM' });
    if (startValid && endValid && row.start === row.end) {
      issues.push({ rowId: row.rowId, field: 'end', message: '开始与结束时间不能相同' });
    }
    if (!startValid || !endValid || row.start === row.end) continue;
    // 字段级错误保留在草稿里并阻止保存, 不删除行也不静默丢弃取值
    const fieldIssues = overrideIssues(row.rowId, 'time', row.settings);
    if (fieldIssues.length) {
      issues.push(...fieldIssues);
      continue;
    }
    // 完整且全部字段继承的行允许规范化为不写覆盖
    if (Object.keys(row.settings).length === 0) continue;
    value.push({ start: row.start, end: row.end, settings: row.settings });
  }
  return { value, issues };
}
