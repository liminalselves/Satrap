import { afterEach, describe, expect, it, vi } from 'vitest';
import { debugLoggingApi, type DebugEvent, type DebugLineage, type DebugRequest } from '@/api/debugLogging';
import { buildLineageTree, buildSpanTree, groupRequestLineages } from './debugPresentation';

vi.mock('@/api/auth', () => ({
  ensureApiSession: vi.fn().mockResolvedValue(undefined),
  establishApiSession: vi.fn().mockResolvedValue(undefined),
}));

const makeEvent = (partial: Partial<DebugEvent> & Pick<DebugEvent, 'event_id' | 'sequence' | 'category' | 'phase'>): DebugEvent => ({
  span_id: '',
  parent_span_id: '',
  status: 'completed',
  recorded_at: partial.sequence,
  metadata: { diagnostic_level: 'info' },
  body_slots: [],
  ...partial,
});

const makeRequest = (partial: Partial<DebugRequest> & Pick<DebugRequest, 'request_id'>): DebugRequest => ({
  context_id: 'ctx-1',
  parent_request_id: '',
  status: 'success',
  incomplete: 0,
  updated_at: 10,
  started_at: 9,
  settings_revision: 'v1',
  diagnostic_level: 'info',
  ...partial,
});

describe('buildSpanTree', () => {
  it('将父步骤的子事件和嵌套审批按调用栈层级缩进, 并防范自环/相互成环', () => {
    const events: DebugEvent[] = [
      makeEvent({ event_id: 'e0', sequence: 0, category: 'request', phase: 'start' }),
      makeEvent({ event_id: 'e1', sequence: 1, category: 'session', phase: 'start', span_id: 'flow' }),
      makeEvent({ event_id: 'e2', sequence: 2, category: 'model', phase: 'start', span_id: 'm1', parent_span_id: 'flow' }),
      makeEvent({ event_id: 'e3', sequence: 3, category: 'model', phase: 'end', span_id: 'm1', parent_span_id: 'flow' }),
      makeEvent({ event_id: 'e4', sequence: 4, category: 'tool', phase: 'start', span_id: 't1', parent_span_id: 'flow' }),
      makeEvent({ event_id: 'e5', sequence: 5, category: 'approval', phase: 'start', span_id: 'a1', parent_span_id: 't1' }),
      makeEvent({ event_id: 'e6', sequence: 6, category: 'approval', phase: 'end', span_id: 'a1', parent_span_id: 't1' }),
      makeEvent({ event_id: 'e7', sequence: 7, category: 'tool', phase: 'end', span_id: 't1', parent_span_id: 'flow' }),
      makeEvent({ event_id: 'e8', sequence: 8, category: 'session', phase: 'end', span_id: 'flow' }),
    ];

    const tree = buildSpanTree(events);
    expect(tree.hasNestedSpans).toBe(true);
    expect(tree.items.map((item) => [item.event.event_id, item.depth])).toEqual([
      ['e0', 0],
      ['e1', 0],
      ['e2', 1],
      ['e3', 1],
      ['e4', 1],
      ['e5', 2],
      ['e6', 2],
      ['e7', 1],
      ['e8', 0],
    ]);

    const cycleEvents: DebugEvent[] = [
      makeEvent({ event_id: 'c1', sequence: 0, category: 'tool', phase: 'start', span_id: 'sa', parent_span_id: 'sb' }),
      makeEvent({ event_id: 'c2', sequence: 1, category: 'tool', phase: 'start', span_id: 'sb', parent_span_id: 'sa' }),
    ];
    const cyclic = buildSpanTree(cycleEvents);
    expect(cyclic.items.map((item) => item.event.event_id)).toEqual(['c1', 'c2']);
  });
});

describe('buildLineageTree & groupRequestLineages', () => {
  it('从根请求向分支展开树结构并标注焦点与向后溯源祖先路径', () => {
    const lineage: DebugLineage = {
      focus_request_id: 'leaf-2',
      root_request_id: 'root',
      ancestor_chain: ['root', 'mid', 'leaf-2'],
      missing_parent_id: '',
      truncated: false,
      nodes: [
        makeRequest({ request_id: 'leaf-2', parent_request_id: 'mid', started_at: 30, updated_at: 31 }),
        makeRequest({ request_id: 'root', parent_request_id: '', started_at: 10, updated_at: 11, child_count: 1 }),
        makeRequest({ request_id: 'mid', parent_request_id: 'root', started_at: 20, updated_at: 21, child_count: 2 }),
        makeRequest({ request_id: 'leaf-1', parent_request_id: 'mid', started_at: 25, updated_at: 26 }),
      ],
    };

    const rows = buildLineageTree(lineage);
    expect(rows.map((row) => ({
      id: row.request.request_id,
      depth: row.depth,
      ancestor: row.onAncestorPath,
      focus: row.isFocus,
    }))).toEqual([
      { id: 'root', depth: 0, ancestor: true, focus: false },
      { id: 'mid', depth: 1, ancestor: true, focus: false },
      { id: 'leaf-1', depth: 2, ancestor: false, focus: false },
      { id: 'leaf-2', depth: 2, ancestor: true, focus: true },
    ]);
  });

  it('按同页关联请求的最新终末节点聚合列表分组', () => {
    const requests = [
      makeRequest({ request_id: 'r3', parent_request_id: 'r2', started_at: 30, updated_at: 35 }),
      makeRequest({ request_id: 'standalone', started_at: 25, updated_at: 26 }),
      makeRequest({ request_id: 'r2', parent_request_id: 'r1', started_at: 20, updated_at: 21, child_count: 1 }),
      makeRequest({ request_id: 'r1', started_at: 10, updated_at: 11, child_count: 1 }),
    ];

    const grouped = groupRequestLineages(requests);
    expect(grouped.hasLinkedRequests).toBe(true);
    expect(grouped.groups.map((group) => ({
      head: group.head.request_id,
      related: group.related.map((item) => item.request_id),
    }))).toEqual([
      { head: 'r3', related: ['r2', 'r1'] },
      { head: 'standalone', related: [] },
    ]);
  });
});

describe('debugLoggingApi.lineage', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('请求 /api/debug/lineage 并校验返回谱系结构', async () => {
    const payload: DebugLineage = {
      focus_request_id: 'r2',
      root_request_id: 'r1',
      ancestor_chain: ['r1', 'r2'],
      missing_parent_id: '',
      truncated: false,
      nodes: [makeRequest({ request_id: 'r1' }), makeRequest({ request_id: 'r2', parent_request_id: 'r1' })],
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(payload), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    const result = await debugLoggingApi.lineage('http://127.0.0.1:19870', 'r2');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith(
      'http://127.0.0.1:19870/api/debug/lineage?request_id=r2',
      expect.objectContaining({ credentials: 'include' }),
    );
    expect(result.ancestor_chain).toEqual(['r1', 'r2']);
  });
});
