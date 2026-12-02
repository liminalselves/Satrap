import { ApprovalPanel, PromptCard, type PendingUserInput } from './AskUserPanel';
import { componentVisible, PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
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
  elapsedLabel?: string;
  onOpenSidebar: (pluginName: string) => void;
  onInvokePluginAction: (
    pluginName: string,
    action: string,
    params: Record<string, unknown>,
  ) => Promise<void> | void;
}

/**
 * 聊天输入区上方三层停靠容器:
 * - Tier 0: 宿主可信审批卡 (ApprovalPanel)
 * - Tier 1: 宿主/插件交互提问卡 (PromptCard)
 * - Tier 2: 插件声明式 chat-dock 轻量状态与进度条 (如多步 todo 清单)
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
  elapsedLabel,
  onOpenSidebar,
  onInvokePluginAction,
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

  if (visibleDockItems.length === 0) {
    return null;
  }

  return (
    <div className="mb-2 space-y-2" data-chat-dock>
      <PluginFrontendSlot
        items={visibleDockItems}
        compact
        elapsedLabel={elapsedLabel}
        onOpenSidebar={onOpenSidebar}
        onInvokeAction={onInvokePluginAction}
      />
    </div>
  );
}
