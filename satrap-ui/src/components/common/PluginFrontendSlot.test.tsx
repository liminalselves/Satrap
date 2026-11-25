import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  PluginFrontendSlot,
  interpolateTemplate,
  planActionTrigger,
  resolvePayload,
} from './PluginFrontendSlot';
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
});
