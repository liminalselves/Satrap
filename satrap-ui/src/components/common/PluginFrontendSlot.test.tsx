import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  PluginFrontendSlot,
  interpolateTemplate,
  planActionTrigger,
  resolvePayload,
} from './PluginFrontendSlot';
import { ChatDock } from '@/pages/Chat/ChatDock';
import { ChatRightSidebar } from '@/pages/Chat/ChatRightSidebar';
import type { PluginFrontendPluginItem } from '@/api/types';

function makeItem(overrides: Partial<PluginFrontendPluginItem> = {}): PluginFrontendPluginItem {
  return {
    plugin: 'chat_quota',
    version: '1.0.0',
    description: '额度控制插件',
    actions: {
      toggle_enforce: {
        name: 'toggle_enforce',
        label: '切换超限拦截',
        params: {
          enabled: { type: 'bool', label: '开启拦截', default: true, description: '', required: true },
        },
      },
      set_pool: {
        name: 'set_pool',
        label: '切换额度池',
        params: {
          model: { type: 'str', label: '模型', default: '', description: '', required: true },
          pool: { type: 'choice', label: '额度池', default: 'shared', description: '', options: ['shared', 'isolated'], required: true },
        },
      },
      adjust_quota: {
        name: 'adjust_quota',
        label: '调整额度',
        params: {
          scope: { type: 'str', label: '目标范围', default: '', description: '', required: true },
          delta: { type: 'number', label: '调整金额', default: 1, description: '', required: true },
        },
      },
      reset_window: {
        name: 'reset_window',
        label: '重置窗口',
        confirm: '确认归零当前窗口额度?',
        params: {
          scope: { type: 'str', label: '范围', default: 'shared', description: '', required: true },
        },
      },
    },
    components: [
      {
        type: 'ring',
        id: 'quota-ring',
        display: 'inline',
        label: '{primary_label}',
        now: 'primary_used',
        full: 'primary_limit',
        warn_at: 0.75,
        danger_at: 0.9,
        popover: [
          { type: 'line-item', label: '当前模型', value: '{current_model}' },
        ],
      },
      {
        type: 'progress',
        display: 'collapsed',
        from: 'active_scopes',
        label: '{label}',
        now: 'used',
        full: 'limit',
        unit: '{currency}',
      },
      {
        type: 'select',
        display: 'collapsed',
        label: '额度池',
        value: '{current_pool}',
        options: ['shared', 'isolated'],
        option_labels: { shared: '共享池', isolated: '独立池' },
        action: 'set_pool',
        payload: { model: '{current_model}', pool: '{value}' },
      },
      {
        type: 'button',
        display: 'collapsed',
        label: '调整额度',
        action: 'adjust_quota',
        payload: { scope: '{primary_scope}' },
      },
      {
        type: 'table',
        display: 'collapsed',
        title: '模型消耗明细',
        from: 'rows',
        columns: [
          { key: 'model', label: '模型', kind: 'text' },
          { key: 'cost', label: '费用', kind: 'number' },
          { key: 'ratio', label: '占比', kind: 'percent' },
        ],
      },
    ],
    data: {
      currency: '$',
      primary_scope: 'shared',
      primary_label: '<script>共享池</script>',
      primary_used: 4.5,
      primary_limit: 10,
      current_model: 'deepseek',
      current_pool: 'shared',
      enabled_enforce: true,
      active_scopes: [
        { scope: 'shared', label: '共享池', used: 4.5, limit: 10 },
      ],
      rows: [
        { model: 'deepseek', cost: 4.5, ratio: 0.45 },
      ],
    },
    ...overrides,
  };
}

describe('PluginFrontendSlot', () => {
  it('filters inline vs collapsed and escapes HTML interpolation', () => {
    const item = makeItem();
    const inlineHtml = renderToStaticMarkup(
      <PluginFrontendSlot items={[item]} displayFilter="inline" compact onInvokeAction={vi.fn()} />,
    );
    expect(inlineHtml).toContain('&lt;script&gt;共享池&lt;/script&gt;');
    expect(inlineHtml).not.toContain('<script>');
    expect(inlineHtml).not.toContain('模型消耗明细');
    expect(inlineHtml).toContain('<svg');

    const collapsedHtml = renderToStaticMarkup(
      <PluginFrontendSlot items={[item]} displayFilter="collapsed" compact onInvokeAction={vi.fn()} />,
    );
    expect(collapsedHtml).toContain('模型消耗明细');
    expect(collapsedHtml).toContain('deepseek');
    expect(collapsedHtml).toContain('45.0%');
    expect(collapsedHtml).toContain('$4.50 / $10');
    expect(collapsedHtml).not.toContain('quota-ring');
  });

  it('respects visible_when and resolves typed action payloads & modals', () => {
    const item = makeItem({
      components: [
        {
          type: 'line-item',
          display: 'collapsed',
          label: '隐藏告警',
          value: 'telemetry_off',
          visible_when: { telemetry_disabled: true },
        },
        {
          type: 'toggle',
          display: 'collapsed',
          label: '超限拦截',
          action: 'toggle_enforce',
          value: '{enabled_enforce}',
          payload: { enabled: '{value}' },
        },
      ],
      data: { telemetry_disabled: false, enabled_enforce: true, current_model: 'deepseek', primary_scope: 'shared' },
    });

    const html = renderToStaticMarkup(
      <PluginFrontendSlot items={[item]} displayFilter="collapsed" compact onInvokeAction={vi.fn()} />,
    );
    expect(html).not.toContain('隐藏告警');
    expect(html).toContain('超限拦截');

    // 纯模板 {value} 保留布尔值而非转字符串
    expect(resolvePayload({ enabled: '{value}' }, {}, { value: false })).toEqual({ enabled: false });
    expect(interpolateTemplate('{a}-{b}', { a: 'shared', b: 10 })).toBe('shared-10');

    // 验证缺参动作识别与 confirm 提取
    const adjustPlan = planActionTrigger(
      { type: 'button', action: 'adjust_quota', payload: { scope: '{primary_scope}' } },
      item.actions.adjust_quota,
      { primary_scope: 'shared' },
    );
    expect(adjustPlan.resolved).toEqual({ scope: 'shared' });
    expect(adjustPlan.missingKeys).toEqual(['delta']);

    const resetPlan = planActionTrigger(
      { type: 'button', action: 'reset_window', payload: { scope: '{primary_scope}' } },
      item.actions.reset_window,
      { primary_scope: 'shared' },
    );
    expect(resetPlan.missingKeys).toEqual([]);
    expect(resetPlan.confirmText).toBe('确认归零当前窗口额度?');
  });

  it('renders checklist and section components with elapsed indicator and truncation', () => {
    const todoItem: PluginFrontendPluginItem = {
      plugin: 'satrap_coding',
      version: '1.0.0',
      description: '编程与任务进度',
      actions: {
        toggle_todo: {
          name: 'toggle_todo',
          label: '切换完成',
          params: { index: { type: 'number', integer: true, minimum: 1, label: '序号', default: 1, description: '', required: true } },
        },
      },
      components: [
        {
          type: 'section',
          title: '阶段目标',
          children: [
            { type: 'line-item', label: '{goal_text}', value: '{goal_status_label}', tone: 'accent' },
          ],
        },
        {
          type: 'checklist',
          from: 'todos',
          title: '{dock_title}',
          collapsible: true,
          show_elapsed: true,
          max_visible: 2,
          toggle_action: 'toggle_todo',
        },
      ],
      data: {
        goal_text: '完成侧栏重构',
        goal_status_label: '进行中',
        dock_title: '1/3 steps',
        todos: [
          { id: 't1', index: 1, title: '设计方案', status: 'done', done: true },
          { id: 't2', index: 2, title: '编写后端代码', status: 'in_progress', done: false },
          { id: 't3', index: 3, title: '补充单元测试', status: 'pending', done: false },
        ],
      },
    };

    const html = renderToStaticMarkup(
      <PluginFrontendSlot
        items={[todoItem]}
        compact
        elapsedLabel="2分钟"
        onOpenSidebar={vi.fn()}
        onInvokeAction={vi.fn()}
      />,
    );
    expect(html).toContain('阶段目标');
    expect(html).toContain('完成侧栏重构');
    expect(html).toContain('运行了 2分钟');
    expect(html).toContain('1/3 steps');
    expect(html).toContain('编写后端代码');
    expect(html).not.toContain('补充单元测试');
    expect(html).toContain('在侧栏查看 (3)');
  });

  it('enforces ChatDock Tier 0 > Tier 1 > Tier 2 precedence and sidebar auto-hide', () => {
    const dockItem: PluginFrontendPluginItem = {
      plugin: 'satrap_coding',
      version: '1.0.0',
      description: '编程插件',
      sidebar: { title: '任务清单', icon: 'list-todo', badge: '{badge_text}' },
      actions: {},
      components: [
        {
          type: 'checklist',
          display: 'active',
          from: 'todos',
          title: '0/1 steps',
          visible_when: { has_todos: true },
        },
      ],
      data: {
        has_todos: true,
        badge_text: '0/1',
        todos: [{ id: 't1', index: 1, title: '执行构建检查', status: 'in_progress' }],
      },
    };

    // Tier 0 审批优先级高于 Tier 2
    const tier0Html = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={{
          requestId: 'r1',
          question: '批准?',
          options: [],
          approval: { tool: 'shell', operation: 'run', description: 'Run', action: { command: 'pytest' } },
        }}
        pendingAnswer=""
        pendingQueueLength={1}
        submittingAnswer={false}
        onAnswerChange={vi.fn()}
        onSubmitAnswer={vi.fn()}
        dockItems={[dockItem]}
        sidebarItems={[dockItem]}
        rightSidebarOpen={false}
        onOpenSidebar={vi.fn()}
        onInvokePluginAction={vi.fn()}
      />,
    );
    expect(tier0Html).toContain('data-approval');
    expect(tier0Html).not.toContain('执行构建检查');

    // Tier 1 普通提问隐藏 Tier 2
    const tier1Html = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={{ requestId: 'r2', question: '选择分支?', options: ['main', 'dev'] }}
        pendingAnswer=""
        pendingQueueLength={1}
        submittingAnswer={false}
        onAnswerChange={vi.fn()}
        onSubmitAnswer={vi.fn()}
        dockItems={[dockItem]}
        sidebarItems={[dockItem]}
        rightSidebarOpen={false}
        onOpenSidebar={vi.fn()}
        onInvokePluginAction={vi.fn()}
      />,
    );
    expect(tier1Html).toContain('选择分支?');
    expect(tier1Html).not.toContain('执行构建检查');

    // 无 Tier 0/1 且侧栏关闭时渲染 Tier 2; 侧栏打开时自动收敛同插件 active dock
    const tier2OpenHtml = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={null}
        pendingAnswer=""
        pendingQueueLength={0}
        submittingAnswer={false}
        onAnswerChange={vi.fn()}
        onSubmitAnswer={vi.fn()}
        dockItems={[dockItem]}
        sidebarItems={[dockItem]}
        rightSidebarOpen={false}
        onOpenSidebar={vi.fn()}
        onInvokePluginAction={vi.fn()}
      />,
    );
    expect(tier2OpenHtml).toContain('执行构建检查');

    const collapsedBySidebar = renderToStaticMarkup(
      <ChatDock
        pendingUserInput={null}
        pendingAnswer=""
        pendingQueueLength={0}
        submittingAnswer={false}
        onAnswerChange={vi.fn()}
        onSubmitAnswer={vi.fn()}
        dockItems={[dockItem]}
        sidebarItems={[dockItem]}
        rightSidebarOpen
        onOpenSidebar={vi.fn()}
        onInvokePluginAction={vi.fn()}
      />,
    );
    expect(collapsedBySidebar).toBe('');
  });

  it('renders workspace directory at top level and drills into plugin detail in ChatRightSidebar', () => {
    const pluginA: PluginFrontendPluginItem = {
      plugin: 'satrap_coding',
      version: '1.0.0',
      description: '编程助手',
      sidebar: { title: '任务清单', description: '任务与目标', icon: 'list-todo', badge: '{badge_text}' },
      actions: {},
      components: [{ type: 'checklist', from: 'todos' }],
      data: { badge_text: '1/2', todos: [{ id: '1', title: '任务 A', status: 'done' }] },
    };
    const pluginB: PluginFrontendPluginItem = {
      plugin: 'chat_quota',
      version: '1.0.0',
      description: '额度管理',
      sidebar: { title: '额度监控', description: '消耗明细', icon: 'activity', badge: '$2.00' },
      actions: {},
      components: [{ type: 'line-item', label: '总额', value: '$2.00' }],
      data: {},
    };

    // 单插件时顶栏仍固定为工作区总览目录
    const singleOverviewHtml = renderToStaticMarkup(
      <ChatRightSidebar
        open
        items={[pluginA]}
        activePlugin={null}
        onSelectPlugin={vi.fn()}
        onClose={vi.fn()}
        onInvokeAction={vi.fn()}
      />,
    );
    expect(singleOverviewHtml).toContain('工作区');
    expect(singleOverviewHtml).toContain('任务清单');
    expect(singleOverviewHtml).not.toContain('任务 A');

    // 点击进入插件详情后显示插件标题、返回按钮与具体内容
    const detailHtml = renderToStaticMarkup(
      <ChatRightSidebar
        open
        items={[pluginA]}
        activePlugin="satrap_coding"
        onSelectPlugin={vi.fn()}
        onClose={vi.fn()}
        onInvokeAction={vi.fn()}
      />,
    );
    expect(detailHtml).toContain('返回侧栏目录');
    expect(detailHtml).toContain('任务清单');
    expect(detailHtml).toContain('任务 A');

    // 多插件总览目录
    const multiOverview = renderToStaticMarkup(
      <ChatRightSidebar
        open
        items={[pluginA, pluginB]}
        activePlugin={null}
        onSelectPlugin={vi.fn()}
        onClose={vi.fn()}
        onInvokeAction={vi.fn()}
      />,
    );
    expect(multiOverview).toContain('工作区');
    expect(multiOverview).toContain('任务清单');
    expect(multiOverview).toContain('额度监控');
  });
});
