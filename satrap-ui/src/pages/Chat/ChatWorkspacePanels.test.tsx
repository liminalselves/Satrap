import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ChatSubagentsPanel } from './ChatSubagentsPanel';
import { ChatWorkspaceChangesPanel } from './ChatWorkspaceChangesPanel';
import { ChatRightSidebar } from './ChatRightSidebar';
import { ChatDock } from './ChatDock';
import { ChatComposer } from './ChatComposer';
import { MessageBubble } from './MessageView';
import type { PluginFrontendPluginItem } from '@/api/types';
import type { SubagentSummaryItem } from '@/api/chat';

const SAMPLE_AGENTS: SubagentSummaryItem[] = [
  {
    agent_id: 'agent-running-1234',
    run_id: 'run-1',
    task: '检查 backend 路由与测试用例',
    role: 'explore',
    status: 'running',
    step_count: 3,
    current_tool: 'grep_files',
    worktree_id: 'wt-abcdef123456',
  },
  {
    agent_id: 'agent-attn-5678',
    run_id: 'run-2',
    task: '等待人工授权重试步骤',
    role: 'worker',
    status: 'needs_attention',
    step_count: 2,
  },
];

describe('Chat Workspace Panels & Controls', () => {
  it('ChatSubagentsPanel 渲染列表视图与暂停操作', () => {
    const html = renderToStaticMarkup(
      <ChatSubagentsPanel
        conversationId="conv-1"
        agents={SAMPLE_AGENTS}
        shellJobs={[{ job_id: 'shell-123456', status: 'running', updated_at: 1, exit_code: null }]}
        loading={false}
        selectedAgentId={null}
        onSelectAgent={() => undefined}
        onRefresh={() => undefined}
        onPauseAgent={async () => undefined}
        onManageRun={async () => undefined}
      />,
    );
    expect(html).toContain('检查 backend 路由与测试用例');
    expect(html).toContain('grep_files');
    expect(html).toContain('暂停');
    expect(html).toContain('待确认');
    expect(html).toContain('后台 Shell');
  });

  it('ChatWorkspaceChangesPanel 渲染三类视图标签页', () => {
    const html = renderToStaticMarkup(
      <ChatWorkspaceChangesPanel conversationId="conv-1" canUseWorktree />,
    );
    expect(html).toContain('按任务');
    expect(html).toContain('Git 变更');
    expect(html).toContain('Worktree');
  });

  it('ChatRightSidebar 共存展示宿主面板与多面板声明式插件条目', () => {
    const pluginItems: PluginFrontendPluginItem[] = [
      {
        plugin: 'satrap_coding',
        version: '1.0.0',
        description: '编程工具',
        sidebar: { title: '任务清单', icon: 'list-todo' },
        sidebar_panels: [
          {
            id: 'todos',
            title: '任务清单',
            icon: 'list-todo',
            components: [{ type: 'line-item', label: '进度', value: '1/2' }],
          },
          {
            id: 'extra',
            title: '扩展面板',
            icon: 'layers',
            components: [{ type: 'line-item', label: '状态', value: 'ok' }],
          },
        ],
        components: [],
        actions: {},
        data: {},
      },
    ];
    const html = renderToStaticMarkup(
      <ChatRightSidebar
        open
        items={pluginItems}
        hostPanels={[
          {
            id: '__host__:subagents',
            title: '子代理与后台任务',
            icon: 'bot',
            badge: '2',
            render: () => <div>HOST_PANEL_BODY</div>,
          },
        ]}
        activePlugin={null}
        onSelectPlugin={() => undefined}
        onClose={() => undefined}
        onInvokeAction={() => undefined}
      />,
    );
    expect(html).toContain('工作区');
    expect(html).toContain('子代理与后台任务');
    expect(html).toContain('任务清单');
    expect(html).toContain('扩展面板');

    const selectedHtml = renderToStaticMarkup(
      <ChatRightSidebar
        open
        items={pluginItems}
        hostPanels={[
          {
            id: '__host__:subagents',
            title: '子代理与后台任务',
            icon: 'bot',
            render: () => <div>HOST_PANEL_BODY</div>,
          },
        ]}
        activePlugin="__host__:subagents"
        onSelectPlugin={() => undefined}
        onClose={() => undefined}
        onInvokeAction={() => undefined}
      />,
    );
    expect(selectedHtml).toContain('HOST_PANEL_BODY');
  });

  it('ChatDock 在 Tier 2 显示子代理告警/运行条并在侧栏已打开时自动收敛', () => {
    const dockHtml = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={null}
        pendingAnswer=""
        pendingQueueLength={0}
        submittingAnswer={false}
        onAnswerChange={() => undefined}
        onSubmitAnswer={() => undefined}
        dockItems={[]}
        sidebarItems={[]}
        rightSidebarOpen={false}
        onOpenSidebar={() => undefined}
        onInvokePluginAction={() => undefined}
        subagents={[SAMPLE_AGENTS[0]]}
        onOpenSubagent={() => undefined}
        onPauseSubagent={() => Promise.resolve()}
      />,
    );
    expect(dockHtml).toContain('1 个子代理运行中');
    expect(dockHtml).toContain('暂停');
    expect(dockHtml).toContain('查看详情');

    const collapsedHtml = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={null}
        pendingAnswer=""
        pendingQueueLength={0}
        submittingAnswer={false}
        onAnswerChange={() => undefined}
        onSubmitAnswer={() => undefined}
        dockItems={[]}
        sidebarItems={[]}
        rightSidebarOpen
        activeSidebarPanel="__host__:subagents"
        onOpenSidebar={() => undefined}
        onInvokePluginAction={() => undefined}
        subagents={[SAMPLE_AGENTS[0]]}
        onOpenSubagent={() => undefined}
        onPauseSubagent={() => Promise.resolve()}
      />,
    );
    expect(collapsedHtml).toBe('');
  });

  it('ChatComposer 支持生成中补充指令与项目级 Worktree 切换', () => {
    const steerHtml = renderToStaticMarkup(
      <ChatComposer
        accept="*"
        onFileSelect={() => undefined}
        hasPendingUserInput={false}
        attachmentDisabled={false}
        attachmentTitle="附件"
        pendingAttachmentsCount={0}
        think="default"
        thinkingOptions={[{ value: 'default', label: '默认' }]}
        onThinkChange={() => undefined}
        modelName="default"
        chatBarItems={[]}
        onPluginAction={() => Promise.resolve()}
        optionsOpen={false}
        onToggleOptions={() => undefined}
        generating
        modelReady
        steerable
        onSteer={() => Promise.resolve()}
        canUseWorktree
        workspaceMode="shared"
        onWorkspaceModeChange={() => undefined}
        onSend={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(steerHtml).toContain('补充指令');

    const worktreeHtml = renderToStaticMarkup(
      <ChatComposer
        accept="*"
        onFileSelect={() => undefined}
        hasPendingUserInput={false}
        attachmentDisabled={false}
        attachmentTitle="附件"
        pendingAttachmentsCount={0}
        think="default"
        thinkingOptions={[{ value: 'default', label: '默认' }]}
        onThinkChange={() => undefined}
        modelName="default"
        chatBarItems={[]}
        onPluginAction={() => Promise.resolve()}
        optionsOpen={false}
        onToggleOptions={() => undefined}
        generating={false}
        modelReady
        canUseWorktree
        workspaceMode="worktree"
        onWorkspaceModeChange={() => undefined}
        onSend={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(worktreeHtml).toContain('独立 Worktree');
  });

  it('MessageBubble 渲染后台续跑分隔条、补充指令芯片与查看子代理入口', () => {
    const bgHtml = renderToStaticMarkup(
      <MessageBubble
        conversationId="conv-1"
        message={{
          id: '1-u',
          role: 'user',
          content: 'bg',
          timestamp: 1,
          turnSource: 'background',
          worktreeId: 'wt-12345678',
        }}
      />,
    );
    expect(bgHtml).toContain('后台任务已完成 · 自动续跑');
    expect(bgHtml).toContain('wt-12345');

    const userSteerHtml = renderToStaticMarkup(
      <MessageBubble
        conversationId="conv-1"
        message={{
          id: '2-u',
          role: 'user',
          content: 'hello',
          timestamp: 2,
          worktreeId: 'wt-abcdef00',
          turnInputs: [
            { input_id: 'in-1', kind: 'user_steer', text: '补充一下只改前端', status: 'applied' },
          ],
        }}
      />,
    );
    expect(userSteerHtml).toContain('补充一下只改前端');
    expect(userSteerHtml).toContain('已应用');
    expect(userSteerHtml).toContain('独立 Worktree');

    const assistantToolHtml = renderToStaticMarkup(
      <MessageBubble
        conversationId="conv-1"
        message={{
          id: '2-a',
          role: 'assistant',
          content: 'done',
          timestamp: 3,
          toolCalls: [{ seq: 0, name: 'subagent', arguments: '{}', success: true, call_id: 'c1', created_at: 3 }],
        }}
        onOpenSubagent={() => undefined}
      />,
    );
    expect(assistantToolHtml).toContain('查看子代理');
  });
});
