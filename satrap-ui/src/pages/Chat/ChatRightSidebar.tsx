import { memo, useEffect, useRef, type ReactNode } from 'react';
import {
  Activity,
  ArrowLeft,
  Bot,
  ChevronRight,
  Cpu,
  Folder,
  GitBranch,
  GitCompare,
  Layers,
  ListTodo,
  Puzzle,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react';
import { interpolateTemplate, PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import { Badge, type Tone } from '@/components/kit/Badge';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { cn } from '@/utils/cn';
import type { PluginFrontendPluginItem, PluginFrontendSidebarMeta } from '@/api/types';

export const SIDEBAR_ICON_MAP = {
  'list-todo': ListTodo,
  activity: Activity,
  bot: Bot,
  cpu: Cpu,
  folder: Folder,
  'git-branch': GitBranch,
  'git-compare': GitCompare,
  terminal: Terminal,
  puzzle: Puzzle,
  sparkles: Sparkles,
  layers: Layers,
} as const;

export interface HostSidebarPanel {
  id: string;
  title: string;
  description?: string;
  icon: keyof typeof SIDEBAR_ICON_MAP;
  badge?: string;
  badgeTone?: Tone;
  render: () => ReactNode;
}

interface PluginSidebarEntry {
  key: string;
  item: PluginFrontendPluginItem;
  meta?: PluginFrontendSidebarMeta;
}

function buildPluginSidebarEntries(items: PluginFrontendPluginItem[]): PluginSidebarEntry[] {
  const entries: PluginSidebarEntry[] = [];
  for (const item of items) {
    const panels = item.sidebar_panels;
    if (panels && panels.length > 0) {
      panels.forEach((panel, idx) => {
        const key = `${item.plugin}:${panel.id || idx}`;
        const scopedItem: PluginFrontendPluginItem =
          panel.components && panel.components.length > 0
            ? { ...item, sidebar: panel, components: panel.components }
            : { ...item, sidebar: panel };
        entries.push({ key, item: scopedItem, meta: panel });
      });
    } else {
      entries.push({ key: item.plugin, item, meta: item.sidebar });
    }
  }
  return entries;
}

export interface ChatRightSidebarProps {
  open: boolean;
  items: PluginFrontendPluginItem[];
  hostPanels?: HostSidebarPanel[];
  activePlugin: string | null;
  elapsedLabel?: string;
  onSelectPlugin: (pluginName: string | null) => void;
  onClose: () => void;
  onInvokeAction: (
    pluginName: string,
    action: string,
    params: Record<string, unknown>,
  ) => Promise<void> | void;
}

/** 聊天右侧可伸缩工作区侧栏 (固定顶层工作区目录, 混合宿主工作区面板与声明式插件详情) */
export const ChatRightSidebar = memo(function ChatRightSidebar({
  open,
  items,
  hostPanels = [],
  activePlugin,
  elapsedLabel,
  onSelectPlugin,
  onClose,
  onInvokeAction,
}: ChatRightSidebarProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const prevPluginRef = useRef<string | null>(activePlugin ?? null);
  const currentPlugin = activePlugin ?? null;
  const viewAnimClass =
    prevPluginRef.current === currentPlugin
      ? ''
      : !prevPluginRef.current && currentPlugin
        ? 'animate-slide-in-right'
        : prevPluginRef.current && !currentPlugin
          ? 'animate-slide-in-left'
          : 'animate-tab-in';
  useEffect(() => {
    prevPluginRef.current = currentPlugin;
  }, [currentPlugin]);
  const pluginEntries = buildPluginSidebarEntries(items);
  useScrollEdges(scrollRef, [open, activePlugin, pluginEntries.length, hostPanels.length]);
  if (hostPanels.length === 0 && pluginEntries.length === 0) {
    return null;
  }

  const selectedHost = activePlugin ? hostPanels.find((panel) => panel.id === activePlugin) ?? null : null;
  const selectedPluginEntry =
    !selectedHost && activePlugin
      ? pluginEntries.find((entry) => entry.key === activePlugin || entry.item.plugin === activePlugin) ?? null
      : null;
  const hasSelection = Boolean(selectedHost || selectedPluginEntry);
  const selectedTitle =
    selectedHost?.title ||
    selectedPluginEntry?.meta?.title ||
    selectedPluginEntry?.item.plugin ||
    '工作区';
  const selectedBadge = selectedHost
    ? selectedHost.badge || ''
    : selectedPluginEntry?.meta?.badge
      ? interpolateTemplate(selectedPluginEntry.meta.badge, selectedPluginEntry.item.data)
      : '';
  const selectedBadgeTone: Tone = selectedHost?.badgeTone ?? 'accent';

  return (
    <>
      {open && (
        <div
          className="fixed inset-0 z-30 bg-black/35 backdrop-blur-sm md:hidden"
          aria-hidden
          onClick={onClose}
        />
      )}
      <aside
        aria-label="插件工作区侧栏"
        className={cn(
          'surface flex min-h-0 flex-none flex-col overflow-hidden !rounded-[20px] transition-all duration-500 [transition-timing-function:var(--ease-out)]',
          'fixed inset-y-2 right-2 z-40 w-[min(320px,calc(100vw-24px))] md:static md:inset-auto md:z-auto md:w-[320px]',
          open ? 'flex opacity-100' : 'hidden md:flex',
          open ? 'md:visible md:opacity-100' : 'md:invisible md:pointer-events-none md:w-0 md:border-0 md:opacity-0',
        )}
      >
        <div className="flex h-full min-h-0 w-[320px] max-w-full flex-col">
          <div className="flex h-12 flex-none items-center justify-between gap-2 border-b border-line px-3">
            <div className="flex min-w-0 items-center gap-2">
              {hasSelection && (
                <button
                  type="button"
                  title="返回侧栏目录"
                  aria-label="返回侧栏目录"
                  onClick={() => onSelectPlugin(null)}
                  className="ctl ctl-ghost ctl-icon h-7 w-7 animate-pop"
                >
                  <ArrowLeft className="h-3.5 w-3.5" />
                </button>
              )}
              <span key={hasSelection ? selectedTitle : '__root__'} className="truncate text-[13px] font-semibold text-fg animate-tab-in">
                {hasSelection ? selectedTitle : '工作区'}
              </span>
              {hasSelection && selectedBadge && (
                <Badge tone={selectedBadgeTone} className="num flex-none text-[10px]">
                  {selectedBadge}
                </Badge>
              )}
            </div>
            <button
              type="button"
              title="收起工作区侧栏"
              aria-label="收起工作区侧栏"
              onClick={onClose}
              className="ctl ctl-ghost ctl-icon h-7 w-7"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>

          <div ref={scrollRef} className="scroll fade-edges min-h-0 flex-1 overflow-y-auto p-3 custom-scrollbar">
            <div key={currentPlugin ?? '__directory__'} className={viewAnimClass}>
              {selectedHost ? (
                selectedHost.render()
              ) : selectedPluginEntry ? (
                <PluginFrontendSlot
                  items={[selectedPluginEntry.item]}
                  compact
                  elapsedLabel={elapsedLabel}
                  onInvokeAction={onInvokeAction}
                />
              ) : (
                <div className="space-y-1.5">
                  {hostPanels.map((panel) => {
                    const Icon = SIDEBAR_ICON_MAP[panel.icon] ?? Puzzle;
                    return (
                      <button
                        key={panel.id}
                        type="button"
                        onClick={() => onSelectPlugin(panel.id)}
                        className="flex w-full cursor-pointer items-center justify-between gap-2.5 rounded-xl border border-line/60 bg-glass px-3 py-2.5 text-left transition-colors hover:bg-glass-hover"
                      >
                        <div className="flex min-w-0 items-center gap-2.5">
                          <Icon className="h-4 w-4 shrink-0 text-accent" />
                          <div className="min-w-0">
                            <div className="truncate text-[13px] font-medium text-fg">{panel.title}</div>
                            {panel.description && (
                              <div className="truncate text-[11px] text-fg-3">{panel.description}</div>
                            )}
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          {panel.badge && (
                            <Badge tone={panel.badgeTone ?? 'neutral'} className="num text-[10px]">
                              {panel.badge}
                            </Badge>
                          )}
                          <ChevronRight className="h-3.5 w-3.5 text-fg-3" />
                        </div>
                      </button>
                    );
                  })}
                  {pluginEntries.map(({ key, item, meta }) => {
                    const iconKey = (meta?.icon || 'puzzle') as keyof typeof SIDEBAR_ICON_MAP;
                    const Icon = SIDEBAR_ICON_MAP[iconKey] ?? Puzzle;
                    const title = meta?.title || item.plugin;
                    const desc = meta?.description || item.description;
                    const badge = meta?.badge ? interpolateTemplate(meta.badge, item.data) : '';
                    return (
                      <button
                        key={key}
                        type="button"
                        onClick={() => onSelectPlugin(key)}
                        className="flex w-full cursor-pointer items-center justify-between gap-2.5 rounded-xl border border-line/60 bg-glass px-3 py-2.5 text-left transition-colors hover:bg-glass-hover"
                      >
                        <div className="flex min-w-0 items-center gap-2.5">
                          <Icon className="h-4 w-4 shrink-0 text-fg-2" />
                          <div className="min-w-0">
                            <div className="truncate text-[13px] font-medium text-fg">{title}</div>
                            {desc && <div className="truncate text-[11px] text-fg-3">{desc}</div>}
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          {badge && (
                            <Badge tone="neutral" className="num text-[10px]">
                              {badge}
                            </Badge>
                          )}
                          <ChevronRight className="h-3.5 w-3.5 text-fg-3" />
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      </aside>
    </>
  );
});
