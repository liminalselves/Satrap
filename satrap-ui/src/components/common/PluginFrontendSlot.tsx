import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { CheckCircle2, ChevronDown, ChevronRight, Circle, Pause, SkipForward, XCircle } from 'lucide-react';
import { cn } from '@/utils/cn';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { Badge, Button, Card, Collapse, Modal, Switch, type Tone } from '@/components/kit';
import { Select as KitSelect, type SelectOption } from '@/components/kit/Select';
import { PluginConfigFields } from './PluginConfigFields';
import type {
  EdictumPluginConfigField,
  PluginFrontendActionDecl,
  PluginFrontendChecklistItem,
  PluginFrontendColumn,
  PluginFrontendComponentDecl,
  PluginFrontendPluginItem,
} from '@/api/types';

export interface PluginFrontendSlotProps {
  items: PluginFrontendPluginItem[];
  displayFilter?: 'inline' | 'collapsed';
  compact?: boolean;
  floating?: boolean;
  emptyText?: string;
  className?: string;
  elapsedLabel?: string;
  onOpenSidebar?: (pluginName: string) => void;
  onInvokeAction: (
    pluginName: string,
    action: string,
    params: Record<string, unknown>,
  ) => Promise<void> | void;
}

const VALID_TONES: ReadonlySet<string> = new Set(['accent', 'teal', 'green', 'orange', 'red', 'neutral']);

function lookupPath(data: Record<string, unknown>, path: string): unknown {
  if (!path) return undefined;
  if (Object.prototype.hasOwnProperty.call(data, path)) return data[path];
  const parts = path.split('.');
  let current: unknown = data;
  for (const part of parts) {
    if (current === null || current === undefined || typeof current !== 'object' || Array.isArray(current)) {
      return undefined;
    }
    current = (current as Record<string, unknown>)[part];
  }
  return current;
}

function formatScalar(val: unknown): string {
  if (val === null || val === undefined) return '';
  if (typeof val === 'boolean') return val ? '开启' : '关闭';
  if (typeof val === 'number') return Number.isFinite(val) ? String(val) : '';
  if (typeof val === 'string') return val;
  try {
    return JSON.stringify(val);
  } catch {
    return '';
  }
}

export function interpolateTemplate(template: string | undefined, data: Record<string, unknown>): string {
  if (!template) return '';
  return template.replace(/\{([A-Za-z0-9_.-]+)\}/g, (_match, key: string) => {
    const found = lookupPath(data, key);
    if (found === null || found === undefined) return '';
    return typeof found === 'boolean' ? (found ? 'true' : 'false') : String(found);
  });
}

function resolveNumber(keyOrTpl: string | undefined, data: Record<string, unknown>): number {
  if (!keyOrTpl) return 0;
  const trimmed = keyOrTpl.trim();
  const key = trimmed.startsWith('{') && trimmed.endsWith('}') ? trimmed.slice(1, -1) : trimmed;
  const raw = lookupPath(data, key);
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : 0;
}

function resolveRawValue(keyOrTpl: string | undefined, data: Record<string, unknown>): unknown {
  if (!keyOrTpl) return undefined;
  const trimmed = keyOrTpl.trim();
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    return lookupPath(data, trimmed.slice(1, -1));
  }
  const direct = lookupPath(data, trimmed);
  return direct !== undefined ? direct : trimmed;
}

function resolvePayloadValue(
  raw: unknown,
  data: Record<string, unknown>,
  extra?: Record<string, unknown>,
): unknown {
  if (typeof raw === 'string') {
    const exact = raw.match(/^\{([A-Za-z0-9_.-]+)\}$/);
    if (exact) {
      const key = exact[1];
      if (extra && Object.prototype.hasOwnProperty.call(extra, key)) return extra[key];
      return lookupPath(data, key);
    }
    const merged = extra ? { ...data, ...extra } : data;
    return interpolateTemplate(raw, merged);
  }
  if (Array.isArray(raw)) {
    return raw.map((item) => resolvePayloadValue(item, data, extra));
  }
  if (raw && typeof raw === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      out[k] = resolvePayloadValue(v, data, extra);
    }
    return out;
  }
  return raw;
}

export function resolvePayload(
  payload: Record<string, unknown> | undefined,
  data: Record<string, unknown>,
  extra?: Record<string, unknown>,
): Record<string, unknown> {
  if (!payload) return extra ? { ...extra } : {};
  const resolved = resolvePayloadValue(payload, data, extra) as Record<string, unknown>;
  return resolved;
}

export function planActionTrigger(
  comp: PluginFrontendComponentDecl,
  actionDecl: PluginFrontendActionDecl | undefined,
  scopeData: Record<string, unknown>,
  extra?: Record<string, unknown>,
): {
  resolved: Record<string, unknown>;
  missingKeys: string[];
  confirmText: string;
} {
  const resolved = resolvePayload(comp.payload, scopeData, extra);
  const schema = actionDecl?.params || {};
  const missingKeys = Object.keys(schema).filter(
    (k) => !Object.prototype.hasOwnProperty.call(resolved, k) || resolved[k] === undefined,
  );
  const confirmText = comp.confirm ? interpolateTemplate(comp.confirm, scopeData) : actionDecl?.confirm || '';
  return { resolved, missingKeys, confirmText };
}

export function componentVisible(comp: PluginFrontendComponentDecl, data: Record<string, unknown>): boolean {
  const conditions = comp.visible_when;
  if (!conditions) return true;
  return Object.entries(conditions).every(([key, expected]) => {
    const actual = lookupPath(data, key);
    return Array.isArray(expected) ? expected.some((item) => item === actual) : expected === actual;
  });
}

function normalizeTone(raw: string | undefined, fallback: Tone = 'neutral'): Tone {
  if (!raw) return fallback;
  return VALID_TONES.has(raw) ? (raw as Tone) : fallback;
}

function ratioTone(ratio: number, warnAt = 0.75, dangerAt = 0.9, explicitTone?: string, data?: Record<string, unknown>): Tone {
  const resolved = explicitTone ? interpolateTemplate(explicitTone, data ?? {}) : '';
  if (resolved && VALID_TONES.has(resolved)) return resolved as Tone;
  if (ratio >= dangerAt) return 'red';
  if (ratio >= warnAt) return 'orange';
  return 'teal';
}

const TONE_TEXT_CLASS: Record<Tone, string> = {
  accent: 'text-accent',
  teal: 'text-teal',
  green: 'text-green',
  orange: 'text-orange',
  red: 'text-red',
  purple: 'text-purple',
  pink: 'text-pink',
  neutral: 'text-fg-3',
};

const TONE_BG_CLASS: Record<Tone, string> = {
  accent: 'bg-[rgb(var(--rgb-accent))]',
  teal: 'bg-[rgb(var(--rgb-teal))]',
  green: 'bg-[rgb(var(--rgb-green))]',
  orange: 'bg-[rgb(var(--rgb-orange))]',
  red: 'bg-[rgb(var(--rgb-red))]',
  purple: 'bg-[rgb(var(--rgb-purple))]',
  pink: 'bg-[rgb(var(--rgb-pink))]',
  neutral: 'bg-fg-3',
};

interface PendingActionState {
  pluginName: string;
  actionName: string;
  actionDecl?: PluginFrontendActionDecl;
  confirmText: string;
  initialParams: Record<string, unknown>;
  needsParams: boolean;
}

function buildDefaultParamValues(
  schema: Record<string, EdictumPluginConfigField>,
  prefill: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(schema)) {
    if (Object.prototype.hasOwnProperty.call(prefill, key) && prefill[key] !== undefined) {
      out[key] = prefill[key];
    } else if (field.default !== undefined) {
      out[key] = field.default;
    }
  }
  return out;
}

function ProgressBarView({
  comp,
  data,
  compact,
}: {
  comp: PluginFrontendComponentDecl;
  data: Record<string, unknown>;
  compact?: boolean;
}) {
  const nowVal = resolveNumber(comp.now, data);
  const fullVal = resolveNumber(comp.full, data);
  const ratio = fullVal > 0 ? Math.max(0, Math.min(1, nowVal / fullVal)) : 0;
  const tone = ratioTone(ratio, comp.warn_at, comp.danger_at, comp.tone, data);
  const label = interpolateTemplate(comp.label, data);
  const unit = interpolateTemplate(comp.unit, data);
  const detail = interpolateTemplate(comp.detail, data);
  const nowStr = Number.isInteger(nowVal) ? String(nowVal) : nowVal.toFixed(2);
  const fullStr = fullVal > 0 ? (Number.isInteger(fullVal) ? String(fullVal) : fullVal.toFixed(2)) : '无上限';

  return (
    <div className={cn('space-y-1', compact ? 'text-xs' : 'text-[13px]')}>
      <div className="flex items-center justify-between gap-2">
        <span className="truncate font-medium text-fg-2">{label}</span>
        <span className={cn('num shrink-0 font-medium', TONE_TEXT_CLASS[tone])}>
          {unit}{nowStr} / {fullVal > 0 ? `${unit}${fullStr}` : fullStr}
        </span>
      </div>
      <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--glass-border-strong)]">
        <div
          className={cn('h-full rounded-full transition-all duration-300', TONE_BG_CLASS[tone])}
          style={{ width: `${Math.round(ratio * 100)}%` }}
        />
      </div>
      {detail && <p className="text-[11px] text-fg-3">{detail}</p>}
    </div>
  );
}

function TableCellView({
  col,
  row,
}: {
  col: PluginFrontendColumn;
  row: Record<string, unknown>;
}) {
  const raw = row[col.key];
  if (col.kind === 'percent') {
    const n = typeof raw === 'number' ? raw : Number(raw);
    const text = Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : formatScalar(raw);
    return <span className="num">{text}</span>;
  }
  if (col.kind === 'number') {
    const n = typeof raw === 'number' ? raw : Number(raw);
    const text = Number.isFinite(n) ? (Number.isInteger(n) ? String(n) : n.toFixed(4).replace(/\.?0+$/, '')) : formatScalar(raw);
    return <span className="num">{text}</span>;
  }
  if (col.kind === 'badge') {
    return <Badge tone="neutral">{formatScalar(raw) || '-'}</Badge>;
  }
  if (col.kind === 'progress') {
    const n = typeof raw === 'number' ? raw : Number(raw);
    const ratio = Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : 0;
    const tone = ratioTone(ratio);
    return (
      <div className="flex min-w-[84px] items-center gap-2">
        <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-[var(--glass-border-strong)]">
          <div className={cn('h-full rounded-full', TONE_BG_CLASS[tone])} style={{ width: `${Math.round(ratio * 100)}%` }} />
        </div>
        <span className="num text-[11px] text-fg-3">{Math.round(ratio * 100)}%</span>
      </div>
    );
  }
  return <span>{formatScalar(raw) || '-'}</span>;
}

function RingTrigger({
  comp,
  data,
  hasPopover,
  open,
  onToggle,
}: {
  comp: PluginFrontendComponentDecl;
  data: Record<string, unknown>;
  hasPopover: boolean;
  open: boolean;
  onToggle: () => void;
}) {
  const nowVal = resolveNumber(comp.now, data);
  const fullVal = resolveNumber(comp.full, data);
  const ratio = fullVal > 0 ? Math.max(0, Math.min(1, nowVal / fullVal)) : 0;
  const tone = ratioTone(ratio, comp.warn_at, comp.danger_at, comp.tone, data);
  const label = interpolateTemplate(comp.label, data);
  const detail = interpolateTemplate(comp.detail, data);
  const radius = 8;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - ratio);

  const ringSvg = (
    <svg className="h-4 w-4 -rotate-90" viewBox="0 0 22 22" aria-hidden="true">
      <circle
        cx="11"
        cy="11"
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeWidth="2.5"
        className="text-[var(--glass-border-strong)]"
      />
      <circle
        cx="11"
        cy="11"
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeWidth="2.5"
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={dashOffset}
        className={TONE_TEXT_CLASS[tone]}
      />
    </svg>
  );

  const body = (
    <>
      {ringSvg}
      {label && <span className="max-w-[110px] truncate text-[11.5px] font-medium text-fg-2">{label}</span>}
    </>
  );

  if (!hasPopover) {
    return (
      <span
        className="chip inline-flex items-center gap-1.5"
        title={detail || label || undefined}
      >
        {body}
      </span>
    );
  }

  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={open}
      aria-label={label || '查看插件详情'}
      title={detail || label || undefined}
      className={cn(
        'chip inline-flex cursor-pointer items-center gap-1.5 transition-colors hover:bg-glass-hover',
        open && 'ring-1 ring-[rgb(var(--rgb-accent)/0.5)]',
      )}
    >
      {body}
    </button>
  );
}

function ChecklistStatusIcon({ status }: { status: string }) {
  if (status === 'in_progress') {
    return <Pause className="h-3.5 w-3.5 shrink-0 text-accent" aria-label="进行中" />;
  }
  if (status === 'done') {
    return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-green" aria-label="已完成" />;
  }
  if (status === 'failed') {
    return <XCircle className="h-3.5 w-3.5 shrink-0 text-red" aria-label="失败" />;
  }
  if (status === 'skipped') {
    return <SkipForward className="h-3.5 w-3.5 shrink-0 text-fg-3" aria-label="已跳过" />;
  }
  return <Circle className="h-3.5 w-3.5 shrink-0 text-fg-3" aria-label="待办" />;
}

interface NormalizedChecklistEntry {
  id: string;
  index: number;
  title: string;
  status: string;
  detail: string;
}

function normalizeChecklistItems(rawList: unknown): NormalizedChecklistEntry[] {
  if (!Array.isArray(rawList)) return [];
  const entries: NormalizedChecklistEntry[] = [];
  rawList.forEach((raw, idx) => {
    if (typeof raw === 'string') {
      const title = raw.trim();
      if (title) entries.push({ id: `item-${idx + 1}`, index: idx + 1, title, status: 'pending', detail: '' });
      return;
    }
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      const obj = raw as PluginFrontendChecklistItem;
      const title = String(obj.title ?? obj.text ?? '').trim();
      if (!title) return;
      const status = String(obj.status || (obj.done ? 'done' : 'pending')).toLowerCase();
      const index = typeof obj.index === 'number' && Number.isFinite(obj.index) ? obj.index : idx + 1;
      entries.push({
        id: String(obj.id || `item-${index}`),
        index,
        title,
        status,
        detail: String(obj.detail ?? ''),
      });
    }
  });
  return entries;
}

function ChecklistView({
  pluginName,
  comp,
  data,
  compact,
  floating = false,
  busyAction,
  elapsedLabel,
  onOpenSidebar,
  onTrigger,
}: {
  pluginName: string;
  comp: PluginFrontendComponentDecl;
  data: Record<string, unknown>;
  compact?: boolean;
  floating?: boolean;
  busyAction: string | null;
  elapsedLabel?: string;
  onOpenSidebar?: (pluginName: string) => void;
  onTrigger: (
    pluginName: string,
    comp: PluginFrontendComponentDecl,
    scopeData: Record<string, unknown>,
    extra?: Record<string, unknown>,
  ) => void;
}) {
  const [collapsed, setCollapsed] = useState(Boolean(comp.default_collapsed));
  const [showAll, setShowAll] = useState(false);

  const items = normalizeChecklistItems(lookupPath(data, comp.from || ''));
  if (items.length === 0) {
    return comp.empty_text ? <p className="text-xs text-fg-3">{interpolateTemplate(comp.empty_text, data)}</p> : null;
  }

  const doneCount = items.filter((entry) => entry.status === 'done').length;
  const resolvedTitle = interpolateTemplate(comp.title, data) || `${doneCount}/${items.length} steps`;
  const hasElapsed = Boolean(comp.show_elapsed && elapsedLabel);
  const toggleAction = comp.toggle_action || '';
  const isToggleBusy = Boolean(toggleAction && busyAction === `${pluginName}:${toggleAction}`);
  const limit = !showAll && comp.max_visible && comp.max_visible > 0 && items.length > comp.max_visible
    ? comp.max_visible
    : items.length;
  const visibleItems = items.slice(0, limit);
  const hiddenCount = items.length - visibleItems.length;

  const headerContent = (
    <div className="flex min-w-0 items-center gap-2 text-xs text-fg-2">
      {hasElapsed && (
        <>
          <span className="truncate font-medium text-fg-2">运行了 {elapsedLabel}</span>
          <span className="text-fg-4">&gt;</span>
        </>
      )}
      <span className="inline-flex items-center gap-1.5 font-medium text-fg-2">
        <span className="inline-block h-3 w-3 rounded-full border-2 border-fg-3" />
        <span className="num">{resolvedTitle}</span>
      </span>
    </div>
  );

  const headerRow = (comp.collapsible || comp.title || hasElapsed) ? (
    comp.collapsible ? (
      <div className={cn('flex items-center justify-between gap-2', floating && 'px-3 py-2')}>
        <button
          type="button"
          onClick={() => setCollapsed((prev) => !prev)}
          aria-expanded={!collapsed}
          className="flex min-w-0 flex-1 cursor-pointer items-center justify-between gap-2 rounded-lg px-1 py-0.5 text-left transition-colors hover:bg-glass"
        >
          {headerContent}
          <ChevronDown className={cn('h-3.5 w-3.5 shrink-0 text-fg-3 transition-transform duration-300', collapsed && '-rotate-90')} />
        </button>
        {onOpenSidebar && (
          <button
            type="button"
            onClick={() => onOpenSidebar(pluginName)}
            className="shrink-0 cursor-pointer rounded-md px-1.5 py-0.5 text-[11px] font-medium text-fg-3 transition-colors hover:bg-glass hover:text-fg-2"
          >
            侧栏
          </button>
        )}
      </div>
    ) : (
      <div className={cn('flex items-center justify-between gap-2', floating ? 'px-3 py-2' : 'px-1')}>
        {headerContent}
        {onOpenSidebar && (
          <button
            type="button"
            onClick={() => onOpenSidebar(pluginName)}
            className="shrink-0 cursor-pointer rounded-md px-1.5 py-0.5 text-[11px] font-medium text-fg-3 transition-colors hover:bg-glass hover:text-fg-2"
          >
            侧栏
          </button>
        )}
      </div>
    )
  ) : null;

  const listBody = (
    <Collapse open={!collapsed}>
      <div
        className={cn(
          floating
            ? cn(headerRow && 'border-t border-line/45', 'px-3 py-2')
            : cn(headerRow && 'mt-1.5', 'rounded-xl border border-line/70 bg-glass/60', compact ? 'px-2.5 py-1.5' : 'px-3 py-2'),
        )}
      >
      <ul className="space-y-1.5">
        {visibleItems.map((entry) => {
          const isDone = entry.status === 'done';
          const isSkipped = entry.status === 'skipped';
          const isFailed = entry.status === 'failed';
          const toggleComp: PluginFrontendComponentDecl | null = toggleAction
            ? { ...comp, action: toggleAction, payload: { ...(comp.payload || {}), index: entry.index } }
            : null;
          return (
            <li key={entry.id} className="flex items-start gap-2 text-xs leading-5">
              {toggleComp ? (
                <button
                  type="button"
                  disabled={isToggleBusy}
                  aria-label={`切换任务 ${entry.title}`}
                  onClick={() => onTrigger(pluginName, toggleComp, { ...data, index: entry.index, id: entry.id })}
                  className="mt-0.5 inline-flex shrink-0 cursor-pointer items-center justify-center rounded transition-opacity hover:opacity-80 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <ChecklistStatusIcon status={entry.status} />
                </button>
              ) : (
                <span className="mt-0.5 inline-flex shrink-0 items-center justify-center">
                  <ChecklistStatusIcon status={entry.status} />
                </span>
              )}
              <span
                className={cn(
                  'min-w-0 flex-1 break-words',
                  isDone && 'text-fg-3 line-through',
                  isSkipped && 'text-fg-4 line-through',
                  isFailed && 'text-red',
                  !isDone && !isSkipped && !isFailed && 'text-fg-2',
                )}
              >
                {entry.title}
              </span>
            </li>
          );
        })}
      </ul>
      {hiddenCount > 0 && (
        <div className="mt-2 flex items-center justify-between border-t border-line/50 pt-1.5 text-[11px] text-fg-3">
          <span>还有 {hiddenCount} 项未展开</span>
          <button
            type="button"
            onClick={() => (onOpenSidebar ? onOpenSidebar(pluginName) : setShowAll(true))}
            className="cursor-pointer font-medium text-accent hover:underline"
          >
            {onOpenSidebar ? `在侧栏查看 (${items.length})` : `展开全部 (${items.length})`}
          </button>
        </div>
      )}
      </div>
    </Collapse>
  );

  if (floating) {
    return (
      <div className="chat-float-tile overflow-hidden rounded-2xl">
        {headerRow}
        {listBody}
      </div>
    );
  }

  return (
    <div>
      {headerRow}
      {listBody}
    </div>
  );
}

function ComponentNode({
  pluginName,
  comp,
  data,
  actions,
  compact,
  floating,
  busyAction,
  elapsedLabel,
  onOpenSidebar,
  onTrigger,
}: {
  pluginName: string;
  comp: PluginFrontendComponentDecl;
  data: Record<string, unknown>;
  actions: Record<string, PluginFrontendActionDecl>;
  compact?: boolean;
  floating?: boolean;
  busyAction: string | null;
  elapsedLabel?: string;
  onOpenSidebar?: (pluginName: string) => void;
  onTrigger: (
    pluginName: string,
    comp: PluginFrontendComponentDecl,
    scopeData: Record<string, unknown>,
    extra?: Record<string, unknown>,
  ) => void;
}) {
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [sectionCollapsed, setSectionCollapsed] = useState(Boolean(comp.default_collapsed));
  const popoverRef = useRef<HTMLDivElement>(null);
  const popoverScrollRef = useRef<HTMLDivElement>(null);
  useScrollEdges(popoverScrollRef, [popoverOpen]);
  const selectId = useId();

  useEffect(() => {
    if (!popoverOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (popoverRef.current && !popoverRef.current.contains(event.target as Node)) {
        setPopoverOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setPopoverOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [popoverOpen]);

  // 处理数组循环展开 (table 与 checklist 各自直接消费 from)
  if (comp.from && comp.type !== 'table' && comp.type !== 'checklist') {
    const rawList = lookupPath(data, comp.from);
    const arr = Array.isArray(rawList) ? rawList : [];
    if (arr.length === 0) {
      return comp.empty_text ? <p className="text-xs text-fg-3">{interpolateTemplate(comp.empty_text, data)}</p> : null;
    }
    return (
      <div className="space-y-2">
        {arr.map((entry, idx) => {
          const scoped: Record<string, unknown> =
            entry && typeof entry === 'object' && !Array.isArray(entry)
              ? { ...data, ...(entry as Record<string, unknown>) }
              : { ...data, item: entry };
          if (!componentVisible(comp, scoped)) return null;
          return (
            <ComponentNode
              key={`${comp.id || comp.type}-${idx}`}
              pluginName={pluginName}
              comp={{ ...comp, from: undefined }}
              data={scoped}
              actions={actions}
              compact={compact}
              floating={floating}
              busyAction={busyAction}
              elapsedLabel={elapsedLabel}
              onOpenSidebar={onOpenSidebar}
              onTrigger={onTrigger}
            />
          );
        })}
      </div>
    );
  }

  if (!componentVisible(comp, data)) return null;

  const isBusy = Boolean(comp.action && busyAction === `${pluginName}:${comp.action}`);

  if (comp.type === 'section') {
    const title = interpolateTemplate(comp.title || comp.label, data);
    const children = comp.children || [];
    if (children.length === 0) return null;
    return (
      <div className="rounded-xl border border-line/70 bg-glass/50 p-2.5">
        {title && (
          comp.collapsible ? (
            <button
              type="button"
              onClick={() => setSectionCollapsed((prev) => !prev)}
              aria-expanded={!sectionCollapsed}
              className="flex w-full cursor-pointer items-center justify-between gap-2 text-left text-xs font-semibold text-fg"
            >
              <span className="truncate">{title}</span>
              <ChevronDown className={cn('h-3.5 w-3.5 shrink-0 text-fg-3 transition-transform duration-300', sectionCollapsed && '-rotate-90')} />
            </button>
          ) : (
            <div className="text-xs font-semibold text-fg">{title}</div>
          )
        )}
        <Collapse open={!sectionCollapsed}>
          <div className={cn('space-y-2', title && 'pt-2')}>
            {children.map((child, idx) => (
              <ComponentNode
                key={`${child.id || child.type}-${idx}`}
                pluginName={pluginName}
                comp={child}
                data={data}
                actions={actions}
                compact={compact}
                floating={floating}
                busyAction={busyAction}
                elapsedLabel={elapsedLabel}
                onOpenSidebar={onOpenSidebar}
                onTrigger={onTrigger}
              />
            ))}
          </div>
        </Collapse>
      </div>
    );
  }

  if (comp.type === 'checklist') {
    return (
      <ChecklistView
        pluginName={pluginName}
        comp={comp}
        data={data}
        compact={compact}
        floating={floating}
        busyAction={busyAction}
        elapsedLabel={elapsedLabel}
        onOpenSidebar={onOpenSidebar}
        onTrigger={onTrigger}
      />
    );
  }

  if (comp.type === 'ring' || comp.type === 'badge') {
    const hasPopover = Boolean(comp.popover && comp.popover.length > 0);
    const labelText = interpolateTemplate(comp.label, data);
    const valueText = interpolateTemplate(comp.value, data);
    const toneText = normalizeTone(interpolateTemplate(comp.tone, data));

    return (
      <div ref={popoverRef} className="relative inline-flex">
        {comp.type === 'ring' ? (
          <RingTrigger
            comp={comp}
            data={data}
            hasPopover={hasPopover}
            open={popoverOpen}
            onToggle={() => setPopoverOpen((prev) => !prev)}
          />
        ) : hasPopover ? (
          <button
            type="button"
            onClick={() => setPopoverOpen((prev) => !prev)}
            aria-expanded={popoverOpen}
            className="inline-flex cursor-pointer items-center"
          >
            <Badge tone={toneText}>
              {labelText}{valueText ? ` ${valueText}` : ''}
            </Badge>
          </button>
        ) : (
          <Badge tone={toneText}>
            {labelText}{valueText ? ` ${valueText}` : ''}
          </Badge>
        )}

        {hasPopover && popoverOpen && (
          <div
            role="dialog"
            aria-label={labelText || '插件浮层'}
            className="surface surface-strong absolute bottom-full left-0 z-50 mb-2 w-80 max-w-[90vw] overflow-hidden !rounded-2xl shadow-xl animate-pop"
          >
            <div ref={popoverScrollRef} className="scroll fade-edges fade-edges-sm max-h-[70vh] space-y-2.5 p-3">
              {comp.popover!.map((child, idx) => (
                <ComponentNode
                  key={`${child.id || child.type}-${idx}`}
                  pluginName={pluginName}
                  comp={child}
                  data={data}
                  actions={actions}
                  compact
                  busyAction={busyAction}
                  onTrigger={onTrigger}
                />
              ))}
            </div>
          </div>
        )}
      </div>
    );
  }

  if (comp.type === 'line-item') {
    const label = interpolateTemplate(comp.label, data);
    const sublabel = interpolateTemplate(comp.sublabel, data);
    const value = interpolateTemplate(comp.value, data);
    const tone = comp.tone ? normalizeTone(interpolateTemplate(comp.tone, data)) : 'neutral';
    return (
      <div className="flex items-center justify-between gap-3 rounded-lg bg-glass px-2.5 py-1.5 text-xs">
        <div className="min-w-0">
          <div className="truncate font-medium text-fg-2">{label}</div>
          {sublabel && <div className="truncate text-[11px] text-fg-3">{sublabel}</div>}
        </div>
        {value && (
          <span className={cn('num shrink-0 font-medium', tone === 'neutral' ? 'text-fg' : TONE_TEXT_CLASS[tone])}>
            {value}
          </span>
        )}
      </div>
    );
  }

  if (comp.type === 'progress') {
    return <ProgressBarView comp={comp} data={data} compact={compact} />;
  }

  if (comp.type === 'table') {
    const title = interpolateTemplate(comp.title, data);
    const rawRows = comp.from ? lookupPath(data, comp.from) : [];
    const rows = Array.isArray(rawRows)
      ? rawRows.filter((r): r is Record<string, unknown> => Boolean(r && typeof r === 'object' && !Array.isArray(r)))
      : [];
    const cols = comp.columns || [];
    return (
      <div className="space-y-2">
        {title && <h4 className="text-[13px] font-medium text-fg">{title}</h4>}
        {rows.length === 0 ? (
          <p className="rounded-xl border border-dashed border-line px-3 py-4 text-center text-xs text-fg-3">
            {interpolateTemplate(comp.empty_text, data) || '暂无数据'}
          </p>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-line bg-glass">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-line text-fg-3">
                  {cols.map((col) => (
                    <th key={col.key} className="px-3 py-2 font-medium">{col.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, rIdx) => (
                  <tr key={rIdx} className="border-b border-line/60 last:border-b-0">
                    {cols.map((col) => (
                      <td key={col.key} className="px-3 py-2 text-fg-2">
                        <TableCellView col={col} row={row} />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    );
  }

  if (comp.type === 'button') {
    const label = interpolateTemplate(comp.label, data) || actions[comp.action || '']?.label || comp.action || '执行';
    const tone = comp.tone ? normalizeTone(interpolateTemplate(comp.tone, data)) : 'neutral';
    const variant = tone === 'red' ? 'danger' : tone === 'accent' ? 'primary' : 'default';
    return (
      <Button
        size="sm"
        variant={variant}
        disabled={isBusy}
        onClick={() => onTrigger(pluginName, comp, data)}
      >
        {label}
        {!compact && <ChevronRight className="h-3 w-3 opacity-60" />}
      </Button>
    );
  }

  if (comp.type === 'toggle') {
    const label = interpolateTemplate(comp.label, data);
    const checked = Boolean(resolveRawValue(comp.value, data));
    return (
      <div className="flex items-center justify-between gap-3 text-xs">
        <span className="truncate text-fg-2">{label}</span>
        <Switch
          label={label || '切换开关'}
          checked={checked}
          disabled={isBusy}
          onChange={(next) => onTrigger(pluginName, comp, data, { value: next })}
        />
      </div>
    );
  }

  if (comp.type === 'select') {
    const label = interpolateTemplate(comp.label, data);
    const current = String(resolveRawValue(comp.value, data) ?? '');
    const rawDynamic = comp.options_from ? lookupPath(data, comp.options_from) : undefined;
    const rawOptions = Array.isArray(rawDynamic) ? rawDynamic : comp.options || [];
    const selectOptions: SelectOption[] = rawOptions.map((item) => {
      if (item && typeof item === 'object' && !Array.isArray(item)) {
        const obj = item as Record<string, unknown>;
        const val = String(obj.value ?? '');
        return { value: val, label: String(obj.label ?? comp.option_labels?.[val] ?? val) };
      }
      const val = String(item);
      return { value: val, label: comp.option_labels?.[val] ?? val };
    });
    return (
      <div className={cn('flex items-center gap-2 text-xs', compact ? 'justify-between' : '')}>
        {label && (
          <label htmlFor={selectId} className="shrink-0 text-fg-2">
            {label}
          </label>
        )}
        <div className="min-w-[116px] flex-1">
          <KitSelect
            id={selectId}
            value={current}
            disabled={isBusy}
            options={selectOptions}
            onChange={(next) => onTrigger(pluginName, comp, data, { value: next })}
          />
        </div>
      </div>
    );
  }

  return null;
}

export function PluginFrontendSlot({
  items,
  displayFilter,
  compact = false,
  floating = false,
  emptyText,
  className,
  elapsedLabel,
  onOpenSidebar,
  onInvokeAction,
}: PluginFrontendSlotProps) {
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingActionState | null>(null);
  const [paramForm, setParamForm] = useState<Record<string, unknown>>({});

  const filteredItems = useMemo(() => {
    return items
      .map((item) => ({
        ...item,
        components: item.components.filter((comp) => {
          if (!displayFilter) return true;
          return (comp.display || 'collapsed') === displayFilter;
        }),
      }))
      .filter((item) => item.components.length > 0 || Boolean(item.error));
  }, [items, displayFilter]);

  const executeAction = async (pluginName: string, actionName: string, params: Record<string, unknown>) => {
    const key = `${pluginName}:${actionName}`;
    setBusyAction(key);
    try {
      await onInvokeAction(pluginName, actionName, params);
    } finally {
      setBusyAction((prev) => (prev === key ? null : prev));
    }
  };

  const handleTrigger = (
    pluginName: string,
    comp: PluginFrontendComponentDecl,
    scopeData: Record<string, unknown>,
    extra?: Record<string, unknown>,
  ) => {
    const actionName = comp.action;
    if (!actionName) return;
    const item = items.find((it) => it.plugin === pluginName);
    const actionDecl = item?.actions?.[actionName];
    const { resolved, missingKeys, confirmText } = planActionTrigger(comp, actionDecl, scopeData, extra);
    const schema = actionDecl?.params || {};

    if (comp.type === 'button' && missingKeys.length > 0) {
      setParamForm(buildDefaultParamValues(schema, resolved));
      setPendingAction({
        pluginName,
        actionName,
        actionDecl,
        confirmText,
        initialParams: resolved,
        needsParams: true,
      });
      return;
    }

    if (confirmText) {
      setParamForm(resolved);
      setPendingAction({
        pluginName,
        actionName,
        actionDecl,
        confirmText,
        initialParams: resolved,
        needsParams: false,
      });
      return;
    }

    void executeAction(pluginName, actionName, resolved);
  };

  if (filteredItems.length === 0) {
    return emptyText ? <p className="text-xs text-fg-3">{emptyText}</p> : null;
  }

  return (
    <>
      <div className={cn(displayFilter === 'inline' ? 'inline-flex items-center gap-1.5' : 'space-y-3', className)}>
        {filteredItems.map((item) => {
          if (displayFilter === 'inline') {
            return (
              <div key={item.plugin} className="inline-flex items-center gap-1.5">
                {item.components.map((comp, idx) => (
                  <ComponentNode
                    key={`${item.plugin}-${comp.id || comp.type}-${idx}`}
                    pluginName={item.plugin}
                    comp={comp}
                    data={item.data}
                    actions={item.actions}
                    compact={compact}
                    floating={floating}
                    busyAction={busyAction}
                    elapsedLabel={elapsedLabel}
                    onOpenSidebar={onOpenSidebar}
                    onTrigger={handleTrigger}
                  />
                ))}
              </div>
            );
          }

          const content = (
            <div className={cn(compact ? 'space-y-2' : 'space-y-3')}>
              {item.error && (
                <p role="alert" className="rounded-lg border border-[rgb(var(--rgb-red)/0.25)] bg-[rgb(var(--rgb-red)/0.08)] px-2.5 py-1.5 text-xs text-red">
                  {item.error}
                </p>
              )}
              {item.components.map((comp, idx) => (
                <ComponentNode
                  key={`${item.plugin}-${comp.id || comp.type}-${idx}`}
                  pluginName={item.plugin}
                  comp={comp}
                  data={item.data}
                  actions={item.actions}
                  compact={compact}
                  floating={floating}
                  busyAction={busyAction}
                  elapsedLabel={elapsedLabel}
                  onOpenSidebar={onOpenSidebar}
                  onTrigger={handleTrigger}
                />
              ))}
            </div>
          );

          if (compact) {
            return (
              <div key={item.plugin} className="space-y-2">
                {content}
              </div>
            );
          }

          return (
            <Card key={item.plugin} padding="md" className="space-y-3">
              {item.description && (
                <div className="flex items-center justify-between gap-2 border-b border-line pb-2">
                  <span className="text-xs font-medium text-fg-2">{item.plugin}</span>
                  <span className="truncate text-[11px] text-fg-3">{item.description}</span>
                </div>
              )}
              {content}
            </Card>
          );
        })}
      </div>

      <Modal
        open={pendingAction !== null}
        onClose={() => setPendingAction(null)}
        title={pendingAction?.actionDecl?.label || pendingAction?.actionName || '确认操作'}
        description={pendingAction?.actionDecl?.description}
        size={pendingAction?.needsParams ? 'md' : 'sm'}
        footer={
          <>
            <Button variant="ghost" onClick={() => setPendingAction(null)}>取消</Button>
            <Button
              variant="primary"
              disabled={Boolean(pendingAction && busyAction === `${pendingAction.pluginName}:${pendingAction.actionName}`)}
              onClick={() => {
                if (!pendingAction) return;
                const payloadToSend = pendingAction.needsParams
                  ? { ...pendingAction.initialParams, ...paramForm }
                  : pendingAction.initialParams;
                const target = pendingAction;
                setPendingAction(null);
                void executeAction(target.pluginName, target.actionName, payloadToSend);
              }}
            >
              确认执行
            </Button>
          </>
        }
      >
        {pendingAction?.confirmText && (
          <p className="mb-3 text-sm text-fg-2">{pendingAction.confirmText}</p>
        )}
        {pendingAction?.needsParams && pendingAction.actionDecl?.params && (
          <PluginConfigFields
            schema={pendingAction.actionDecl.params}
            values={paramForm}
            singleColumn
            onChange={(key, value) => setParamForm((prev) => ({ ...prev, [key]: value }))}
          />
        )}
      </Modal>
    </>
  );
}
