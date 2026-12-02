import { memo } from 'react';
import {
  Activity,
  ArrowLeft,
  ChevronRight,
  Cpu,
  Folder,
  Layers,
  ListTodo,
  Puzzle,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react';
import { interpolateTemplate, PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import { Badge } from '@/components/kit/Badge';
import { cn } from '@/utils/cn';
import type { PluginFrontendPluginItem } from '@/api/types';

const SIDEBAR_ICON_MAP = {
  'list-todo': ListTodo,
  activity: Activity,
  cpu: Cpu,
  folder: Folder,
  terminal: Terminal,
  puzzle: Puzzle,
  sparkles: Sparkles,
  layers: Layers,
} as const;

export interface ChatRightSidebarProps {
  open: boolean;
  items: PluginFrontendPluginItem[];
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

/** 聊天右侧可伸缩插件工作区侧栏 (固定顶层工作区目录, 点击条目进入插件详情) */
export const ChatRightSidebar = memo(function ChatRightSidebar({
  open,
  items,
  activePlugin,
  elapsedLabel,
  onSelectPlugin,
  onClose,
  onInvokeAction,
}: ChatRightSidebarProps) {
  if (items.length === 0) {
    return null;
  }

  const selectedPlugin = activePlugin ? items.find((item) => item.plugin === activePlugin) ?? null : null;
  const selectedTitle = selectedPlugin?.sidebar?.title || selectedPlugin?.plugin || '工作区';
  const selectedBadge = selectedPlugin?.sidebar?.badge
    ? interpolateTemplate(selectedPlugin.sidebar.badge, selectedPlugin.data)
    : '';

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
              {selectedPlugin && (
                <button
                  type="button"
                  title="返回侧栏目录"
                  aria-label="返回侧栏目录"
                  onClick={() => onSelectPlugin(null)}
                  className="ctl ctl-ghost ctl-icon h-7 w-7"
                >
                  <ArrowLeft className="h-3.5 w-3.5" />
                </button>
              )}
              <span className="truncate text-[13px] font-semibold text-fg">
                {selectedPlugin ? selectedTitle : '工作区'}
              </span>
              {selectedPlugin && selectedBadge && (
                <Badge tone="accent" className="num flex-none text-[10px]">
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

          <div className="scroll min-h-0 flex-1 overflow-y-auto p-3 custom-scrollbar">
            {selectedPlugin ? (
              <PluginFrontendSlot
                items={[selectedPlugin]}
                compact
                elapsedLabel={elapsedLabel}
                onInvokeAction={onInvokeAction}
              />
            ) : (
              <div className="space-y-1.5">
                {items.map((item) => {
                  const meta = item.sidebar;
                  const iconKey = (meta?.icon || 'puzzle') as keyof typeof SIDEBAR_ICON_MAP;
                  const Icon = SIDEBAR_ICON_MAP[iconKey] ?? Puzzle;
                  const title = meta?.title || item.plugin;
                  const desc = meta?.description || item.description;
                  const badge = meta?.badge ? interpolateTemplate(meta.badge, item.data) : '';
                  return (
                    <button
                      key={item.plugin}
                      type="button"
                      onClick={() => onSelectPlugin(item.plugin)}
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
      </aside>
    </>
  );
});
