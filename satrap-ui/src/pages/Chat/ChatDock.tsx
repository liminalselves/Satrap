import { AlertTriangle, Cpu, Pause } from 'lucide-react';
import { ApprovalPanel, PromptCard, type PendingUserInput } from './AskUserPanel';
import { componentVisible, PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import type { SubagentSummaryItem } from '@/api/chat';
import type { PluginFrontendPluginItem } from '@/api/types';

export interface ChatDockProps {
  pendingUserInput: PendingUserInput | null;
  pendingAnswer: string;
  pendingQueueLength: number;
  submittingAnswer: boolean;
  onAnswerChange: (answer: string) => void;
  onSubmitAnswer: (answer: string) => void;
  dockItems: PluginFrontendPluginItem[];
  sidebarItems: PluginFrontendPluginItem[];
  rightSidebarOpen: boolean;
  activeSidebarPanel?: string | null;
  elapsedLabel?: string;
  onOpenSidebar: (pluginName: string) => void;
  onInvokePluginAction: (
    pluginName: string,
    action: string,
    params: Record<string, unknown>,
  ) => Promise<void> | void;
  subagents?: SubagentSummaryItem[];
  onOpenSubagent?: (agentId?: string) => void;
  onPauseSubagent?: (agentId: string) => Promise<void> | void;
}

/**
 * 聊天输入区上方三层停靠容器:
 * - Tier 0: 宿主可信审批卡 (ApprovalPanel)
 * - Tier 1: 宿主/插件交互提问卡 (PromptCard)
 * - Tier 2: 宿主子代理状态提示条 + 插件声明式 chat-dock 轻量状态与进度条
 */
export function ChatDock({
  pendingUserInput,
  pendingAnswer,
  pendingQueueLength,
  submittingAnswer,
  onAnswerChange,
  onSubmitAnswer,
  dockItems,
  sidebarItems,
  rightSidebarOpen,
  activeSidebarPanel,
  elapsedLabel,
  onOpenSidebar,
  onInvokePluginAction,
  subagents = [],
  onOpenSubagent,
  onPauseSubagent,
}: ChatDockProps) {
  if (pendingUserInput?.approval) {
    return (
      <ApprovalPanel
        request={pendingUserInput}
        queueLength={pendingQueueLength}
        submitting={submittingAnswer}
        onSubmit={onSubmitAnswer}
      />
    );
  }

  if (pendingUserInput) {
    return (
      <PromptCard
        request={pendingUserInput}
        answer={pendingAnswer}
        queueLength={pendingQueueLength}
        submitting={submittingAnswer}
        onAnswerChange={onAnswerChange}
        onSubmit={onSubmitAnswer}
      />
    );
  }

  const sidebarPlugins = new Set(sidebarItems.map((item) => item.plugin));
  const visibleDockItems = dockItems
    .map((item) => {
      const mountedInSidebar = sidebarPlugins.has(item.plugin);
      const filteredComponents = item.components.filter((comp) => {
        const displayMode = comp.display || 'active';
        if (rightSidebarOpen && mountedInSidebar && displayMode !== 'always') {
          return false;
        }
        return componentVisible(comp, item.data);
      });
      return { ...item, components: filteredComponents };
    })
    .filter((item) => item.components.length > 0 || Boolean(item.error));

  const attentionAgents = subagents.filter((a) => a.status === 'needs_attention');
  const activeAgents = subagents.filter(
    (a) => a.status === 'running' || a.status === 'queued' || a.status === 'cancelling',
  );
  const subagentBarVisible =
    attentionAgents.length > 0 ||
    (activeAgents.length > 0 && !(rightSidebarOpen && activeSidebarPanel === '__host__:subagents'));

  if (!subagentBarVisible && visibleDockItems.length === 0) {
    return null;
  }

  const singleActive =
    attentionAgents.length === 0 && activeAgents.length === 1 ? activeAgents[0] : null;
  const focusAgent = attentionAgents[0] ?? activeAgents[0];

  return (
    <div className="mb-2 space-y-2 animate-rise" data-chat-dock>
      {subagentBarVisible && (
        <div
          data-subagent-dock-bar
          className="chat-float-tile animate-pop flex flex-wrap items-center justify-between gap-2 rounded-2xl px-3 py-2 text-xs"
        >
          <div className="flex min-w-0 items-center gap-2">
            {attentionAgents.length > 0 ? (
              <>
                <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-orange" />
                <span className="truncate font-medium text-orange">
                  {attentionAgents.length} 个子代理待人工确认
                </span>
              </>
            ) : (
              <>
                <Cpu className="h-3.5 w-3.5 shrink-0 text-accent" />
                <span className="truncate text-fg-2">
                  {activeAgents.length} 个子代理运行中
                  {focusAgent?.current_tool ? ` · ${focusAgent.current_tool}` : ''}
                </span>
              </>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {singleActive && onPauseSubagent && (
              <button
                type="button"
                onClick={() => void onPauseSubagent(singleActive.agent_id)}
                className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-orange/40 bg-[rgb(var(--rgb-orange)/0.12)] px-2 py-1 text-[11px] text-orange hover:bg-[rgb(var(--rgb-orange)/0.2)]"
              >
                <Pause className="h-3 w-3" />
                暂停
              </button>
            )}
            {onOpenSubagent && (
              <button
                type="button"
                onClick={() =>
                  onOpenSubagent(
                    attentionAgents.length === 1
                      ? attentionAgents[0].agent_id
                      : singleActive?.agent_id,
                  )
                }
                className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-line bg-surface-2 px-2 py-1 text-[11px] text-fg-2 hover:text-fg"
              >
                查看详情
              </button>
            )}
          </div>
        </div>
      )}
      {visibleDockItems.length > 0 && (
        <PluginFrontendSlot
          items={visibleDockItems}
          compact
          floating
          elapsedLabel={elapsedLabel}
          onOpenSidebar={onOpenSidebar}
          onInvokeAction={onInvokePluginAction}
        />
      )}
    </div>
  );
}
