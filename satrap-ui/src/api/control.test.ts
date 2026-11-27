import { afterEach, describe, expect, it, vi } from 'vitest';
import { controlApi, controlClient } from './control';

describe('controlApi.listConversationRecords', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('在单次请求中透传 include=aggregates 与筛选参数并返回目录聚合计数', async () => {
    const payload = {
      items: [],
      total: 0,
      aggregates: { platforms: 2, conversations: 12, contexts: 18, display_turns: 45 },
      aggregates_complete: true,
    };
    const spy = vi.spyOn(controlClient, 'get').mockResolvedValue({ data: payload });

    const result = await controlApi.listConversationRecords('', 'alpha', 40, {
      type: 'onebot',
      filters: { kind: 'session', scope: 'group' },
      include: 'aggregates',
    });

    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith('/config/conversations', {
      params: {
        platform_id: undefined,
        scope: 'all',
        platform_type: 'onebot',
        conversation_id: undefined,
        include: 'aggregates',
        q: 'alpha',
        offset: 40,
        limit: 40,
        'filter.kind': 'session',
        'filter.scope': 'group',
      },
    });
    expect(result.aggregates).toEqual(payload.aggregates);
    expect(result.aggregates_complete).toBe(true);
  });

  it('未传 include 时不附加 include 参数以保持向后兼容', async () => {
    const spy = vi.spyOn(controlClient, 'get').mockResolvedValue({ data: { items: [], total: 0 } });

    await controlApi.listConversationRecords('chat', '', 0);

    expect(spy).toHaveBeenCalledWith('/config/conversations', {
      params: {
        platform_id: 'chat',
        scope: undefined,
        platform_type: undefined,
        conversation_id: undefined,
        include: undefined,
        q: '',
        offset: 0,
        limit: 40,
      },
    });
  });
});
