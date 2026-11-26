import { useCallback, useEffect, useLayoutEffect, useRef } from 'react';

/**
 * 消息更新只在用户仍位于底部时跟随, 切换对话与首次载入定位末尾
 * 参数:
 * - selection: 当前对话及服务/入口可见性, 切换时重新定位
 * - messages: 当前消息数组, 保留流式批量更新规则
 * - loaded: 历史是否载入, 首次完成载入时定位末尾
 * 返回:
 * - 消息滚动容器/内容引用与滚动处理函数; 媒体布局变化沿用当前跟随意图
 */
export function useChatScroll(selection: string, messages: unknown, loaded: boolean) {
  const containerRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const anchor = useRef<{ id: string; offset: number }>();
  const lastScrollTop = useRef(0);
  const anchorRaf = useRef<number | null>(null);
  const previous = useRef({ selection, loaded });

  const cancelAnchorRaf = useCallback(() => {
    if (anchorRaf.current !== null) {
      window.cancelAnimationFrame(anchorRaf.current);
      anchorRaf.current = null;
    }
  }, []);

  const keepPosition = useCallback(() => {
    const container = containerRef.current;
    if (!container) return;
    if (follow.current) {
      container.scrollTop = container.scrollHeight;
      lastScrollTop.current = container.scrollTop;
    } else if (anchor.current) {
      const item = contentRef.current?.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(anchor.current.id)}"]`);
      if (item) {
        container.scrollTop += item.getBoundingClientRect().top - container.getBoundingClientRect().top - anchor.current.offset;
        lastScrollTop.current = container.scrollTop;
      }
    }
  }, []);

  const scrollToBottom = useCallback(() => {
    follow.current = true;
    anchor.current = undefined;
    cancelAnchorRaf();
    keepPosition();
  }, [cancelAnchorRaf, keepPosition]);

  const onScroll = useCallback(() => {
    const container = containerRef.current;
    if (!container) return;
    const currentTop = container.scrollTop;
    const distanceFromBottom = container.scrollHeight - container.clientHeight - currentTop;
    const scrolledUp = currentTop < lastScrollTop.current - 2;
    lastScrollTop.current = currentTop;
    // 流式输出期间用户主动向上轻滚立刻解除自动贴底; 只有向下滚回底部附近才重新跟随
    if (scrolledUp) follow.current = false;
    else follow.current = distanceFromBottom <= 24;
    if (follow.current) {
      cancelAnchorRaf();
      anchor.current = undefined;
      return;
    }
    if (anchorRaf.current !== null) return;
    anchorRaf.current = window.requestAnimationFrame(() => {
      anchorRaf.current = null;
      const el = containerRef.current;
      if (!el || follow.current) return;
      const items = contentRef.current?.querySelectorAll<HTMLElement>('[data-message-id]');
      if (!items?.length) return;
      const top = el.getBoundingClientRect().top;
      // 以视口顶边首个可见消息为锚, 展开思考过程/图片预览向下延展时不把当前内容顶出视口顶部
      const readingLine = top + 16;
      let left = 0, right = items.length - 1;
      while (left < right) {
        const middle = Math.floor((left + right) / 2);
        if (items[middle].getBoundingClientRect().bottom < readingLine) left = middle + 1;
        else right = middle;
      }
      const id = items[left].dataset.messageId;
      if (id) anchor.current = { id, offset: items[left].getBoundingClientRect().top - top };
    });
  }, [cancelAnchorRaf]);

  useLayoutEffect(() => {
    if (previous.current.selection !== selection || (!previous.current.loaded && loaded)) {
      follow.current = true;
      anchor.current = undefined;
      cancelAnchorRaf();
    }
    previous.current = { selection, loaded };
    keepPosition();
  }, [selection, messages, loaded, cancelAnchorRaf, keepPosition]);

  useEffect(() => cancelAnchorRaf, [cancelAnchorRaf]);

  useEffect(() => {
    const container = containerRef.current, content = contentRef.current;
    if (!container || !content) return;
    const observer = new ResizeObserver(keepPosition);
    observer.observe(container); observer.observe(content);
    return () => observer.disconnect();
  }, [selection, keepPosition]);

  return { containerRef, contentRef, onScroll, scrollToBottom };
}
