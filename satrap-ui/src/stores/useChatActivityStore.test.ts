import { describe, expect, it } from 'vitest';
import { reconcileServerActivity, useChatActivityStore } from './useChatActivityStore';

describe('reconcileServerActivity', () => {
  it('后台会话从生成中结束时写入未读提示并返回 newlyCompleted', () => {
    const next = reconcileServerActivity(
      {
        generatingIds: { 'conv-bg': true, 'conv-active': true },
        waitingUserIds: {},
        unreadReplyIds: {},
      },
      {
        generating: ['conv-active'],
        waiting_user: [],
      },
      { activeId: 'conv-active', isHidden: false },
    );
    expect(next.newlyCompleted).toEqual(['conv-bg']);
    expect(next.generatingIds).toEqual({ 'conv-active': true });
    expect(next.unreadReplyIds).toEqual({ 'conv-bg': true });
  });

  it('当前可见激活会话结束时不标记未读提示; 标签页隐藏时则标记', () => {
    const visible = reconcileServerActivity(
      { generatingIds: { 'conv-active': true }, waitingUserIds: {}, unreadReplyIds: {} },
      { generating: [], waiting_user: [] },
      { activeId: 'conv-active', isHidden: false },
    );
    expect(visible.unreadReplyIds).toEqual({});

    const hidden = reconcileServerActivity(
      { generatingIds: { 'conv-active': true }, waitingUserIds: {}, unreadReplyIds: {} },
      { generating: [], waiting_user: [] },
      { activeId: 'conv-active', isHidden: true },
    );
    expect(hidden.unreadReplyIds).toEqual({ 'conv-active': true });
  });
});

describe('useChatActivityStore', () => {
  it('支持草稿 ID 迁移、手动终止不留未读以及点击清除未读', () => {
    useChatActivityStore.setState({ generatingIds: {}, waitingUserIds: {}, unreadReplyIds: {} });
    const store = useChatActivityStore.getState();

    store.markGenerating('__draft__');
    store.migrateId('__draft__', 'conv-1');
    expect(useChatActivityStore.getState().generatingIds).toEqual({ 'conv-1': true });

    store.markIdle('conv-1', { notifyUnread: false });
    expect(useChatActivityStore.getState().generatingIds).toEqual({});
    expect(useChatActivityStore.getState().unreadReplyIds).toEqual({});

    store.markGenerating('conv-2');
    store.markIdle('conv-2', { notifyUnread: true });
    expect(useChatActivityStore.getState().unreadReplyIds).toEqual({ 'conv-2': true });

    store.clearUnread('conv-2');
    expect(useChatActivityStore.getState().unreadReplyIds).toEqual({});
  });
});
