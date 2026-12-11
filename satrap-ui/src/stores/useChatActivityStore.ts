import { create } from 'zustand';

export interface ChatActivitySnapshot {
  generatingIds: Record<string, true>;
  waitingUserIds: Record<string, true>;
  unreadReplyIds: Record<string, true>;
}

export interface ServerConversationStates {
  generating: string[];
  waiting_user: string[];
}

export interface ReconcileContext {
  activeId: string;
  isHidden: boolean;
}

export interface ReconcileResult extends ChatActivitySnapshot {
  newlyCompleted: string[];
}

/**
 * 对比后端实时会话运行态与前端已知态, 识别后台已结束生成并需要未读提示的会话
 *
 * 参数:
 * - prev: 当前客户端状态快照
 * - server: 后端 /api/chat/conversations/states 返回
 * - ctx: 当前选中会话与页面前后台可见性
 */
export function reconcileServerActivity(
  prev: ChatActivitySnapshot,
  server: ServerConversationStates,
  ctx: ReconcileContext,
): ReconcileResult {
  const serverGenSet = new Set(server.generating);
  const newlyCompleted: string[] = [];
  const unreadReplyIds: Record<string, true> = { ...prev.unreadReplyIds };

  for (const id of Object.keys(prev.generatingIds)) {
    if (id === '__draft__') continue;
    if (!serverGenSet.has(id)) {
      newlyCompleted.push(id);
      if (id !== ctx.activeId || ctx.isHidden) {
        unreadReplyIds[id] = true;
      }
    }
  }

  const generatingIds: Record<string, true> = {};
  if (prev.generatingIds.__draft__) {
    generatingIds.__draft__ = true;
  }
  for (const id of server.generating) {
    generatingIds[id] = true;
    delete unreadReplyIds[id];
  }

  const waitingUserIds: Record<string, true> = {};
  for (const id of server.waiting_user) {
    waitingUserIds[id] = true;
  }

  return {
    generatingIds,
    waitingUserIds,
    unreadReplyIds,
    newlyCompleted,
  };
}

interface ChatActivityStore extends ChatActivitySnapshot {
  markGenerating: (id: string) => void;
  migrateId: (fromId: string, toId: string) => void;
  markIdle: (id: string, opts?: { notifyUnread?: boolean }) => void;
  setWaitingUser: (id: string, waiting: boolean) => void;
  clearUnread: (id: string) => void;
  removeConversation: (id: string) => void;
  seedFromConversations: (
    items: Array<{ conversation_id: string; generating?: boolean; waiting_user?: boolean }>,
    ctx?: ReconcileContext,
  ) => void;
  syncServerStates: (server: ServerConversationStates, ctx: ReconcileContext) => string[];
}

export const useChatActivityStore = create<ChatActivityStore>((set, get) => ({
  generatingIds: {},
  waitingUserIds: {},
  unreadReplyIds: {},

  markGenerating: (id) => {
    if (!id) return;
    set((state) => {
      const nextGenerating = { ...state.generatingIds, [id]: true as const };
      if (!state.unreadReplyIds[id]) {
        return state.generatingIds[id] ? state : { generatingIds: nextGenerating };
      }
      const nextUnread = { ...state.unreadReplyIds };
      delete nextUnread[id];
      return { generatingIds: nextGenerating, unreadReplyIds: nextUnread };
    });
  },

  migrateId: (fromId, toId) => {
    if (!fromId || !toId || fromId === toId) return;
    set((state) => {
      const nextGenerating = { ...state.generatingIds };
      const nextWaiting = { ...state.waitingUserIds };
      const nextUnread = { ...state.unreadReplyIds };
      if (nextGenerating[fromId]) {
        delete nextGenerating[fromId];
        nextGenerating[toId] = true;
      }
      if (nextWaiting[fromId]) {
        delete nextWaiting[fromId];
        nextWaiting[toId] = true;
      }
      if (nextUnread[fromId]) {
        delete nextUnread[fromId];
        nextUnread[toId] = true;
      }
      return { generatingIds: nextGenerating, waitingUserIds: nextWaiting, unreadReplyIds: nextUnread };
    });
  },

  markIdle: (id, opts) => {
    if (!id) return;
    set((state) => {
      const nextGenerating = { ...state.generatingIds };
      const nextWaiting = { ...state.waitingUserIds };
      const nextUnread = { ...state.unreadReplyIds };
      delete nextGenerating[id];
      delete nextWaiting[id];
      if (opts?.notifyUnread) {
        nextUnread[id] = true;
      }
      return { generatingIds: nextGenerating, waitingUserIds: nextWaiting, unreadReplyIds: nextUnread };
    });
  },

  setWaitingUser: (id, waiting) => {
    if (!id) return;
    set((state) => {
      const currently = Boolean(state.waitingUserIds[id]);
      if (currently === waiting) return state;
      const nextWaiting = { ...state.waitingUserIds };
      if (waiting) nextWaiting[id] = true;
      else delete nextWaiting[id];
      return { waitingUserIds: nextWaiting };
    });
  },

  clearUnread: (id) => {
    if (!id) return;
    set((state) => {
      if (!state.unreadReplyIds[id]) return state;
      const nextUnread = { ...state.unreadReplyIds };
      delete nextUnread[id];
      return { unreadReplyIds: nextUnread };
    });
  },

  removeConversation: (id) => {
    if (!id) return;
    set((state) => {
      const nextGenerating = { ...state.generatingIds };
      const nextWaiting = { ...state.waitingUserIds };
      const nextUnread = { ...state.unreadReplyIds };
      delete nextGenerating[id];
      delete nextWaiting[id];
      delete nextUnread[id];
      return { generatingIds: nextGenerating, waitingUserIds: nextWaiting, unreadReplyIds: nextUnread };
    });
  },

  seedFromConversations: (items, ctx) => {
    if (!items.length) return;
    set((state) => {
      const nextGenerating = { ...state.generatingIds };
      const nextWaiting = { ...state.waitingUserIds };
      const nextUnread = { ...state.unreadReplyIds };
      for (const item of items) {
        const id = item.conversation_id;
        if (!id) continue;
        if (item.generating === true) {
          nextGenerating[id] = true;
          delete nextUnread[id];
        } else if (item.generating === false) {
          if (nextGenerating[id] && ctx && (id !== ctx.activeId || ctx.isHidden)) {
            nextUnread[id] = true;
          }
          delete nextGenerating[id];
        }
        if (item.waiting_user === true) nextWaiting[id] = true;
        else if (item.waiting_user === false) delete nextWaiting[id];
      }
      return { generatingIds: nextGenerating, waitingUserIds: nextWaiting, unreadReplyIds: nextUnread };
    });
  },

  syncServerStates: (server, ctx) => {
    const prev = get();
    const result = reconcileServerActivity(
      {
        generatingIds: prev.generatingIds,
        waitingUserIds: prev.waitingUserIds,
        unreadReplyIds: prev.unreadReplyIds,
      },
      server,
      ctx,
    );
    set({
      generatingIds: result.generatingIds,
      waitingUserIds: result.waitingUserIds,
      unreadReplyIds: result.unreadReplyIds,
    });
    return result.newlyCompleted;
  },
}));
