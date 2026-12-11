import { useEffect, useState, type RefObject } from 'react';

export interface ScrollEdgeState {
  /** 顶部是否仍有可向上滚动的溢出内容 */
  top: boolean;
  /** 底部是否仍有可向下滚动的溢出内容 */
  bottom: boolean;
  /** 左侧是否仍有可向左滚动的溢出内容 */
  left: boolean;
  /** 右侧是否仍有可向右滚动的溢出内容 */
  right: boolean;
}

export interface ScrollMetrics {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
  scrollLeft?: number;
  scrollWidth?: number;
  clientWidth?: number;
}

const DEFAULT_EDGES: ScrollEdgeState = {
  top: false,
  bottom: false,
  left: false,
  right: false,
};

/**
 * 根据滚动容器几何尺寸计算四向是否存在未到达边界的溢出内容
 *
 * 参数:
 * - metrics: 滚动位置与可视/内容尺寸
 * - epsilon: 亚像素与缩放容差 (默认 2px)
 *
 * 返回:
 * - 各方向是否仍有溢出内容 (true 表示应展示模糊/渐隐过渡)
 */
export function computeScrollEdges(metrics: ScrollMetrics, epsilon = 2): ScrollEdgeState {
  const {
    scrollTop,
    scrollHeight,
    clientHeight,
    scrollLeft = 0,
    scrollWidth = 0,
    clientWidth = 0,
  } = metrics;
  const top = scrollTop > epsilon;
  const bottom = scrollHeight - clientHeight - scrollTop > epsilon;
  const left = scrollLeft > epsilon;
  const right = scrollWidth - clientWidth - scrollLeft > epsilon;
  return { top, bottom, left, right };
}

/**
 * 监听滚动容器尺寸、子内容高度及滚动位置, 自动同步 DOM data-at-* 属性并返回四向溢出状态
 *
 * 参数:
 * - ref: 目标滚动容器引用
 * - deps: 触发重新测量的外部依赖 (如会话 ID, 列表长度, 弹窗开关等)
 */
export function useScrollEdges(
  ref: RefObject<HTMLElement | null>,
  deps: readonly unknown[] = [],
): ScrollEdgeState {
  const [edges, setEdges] = useState<ScrollEdgeState>(DEFAULT_EDGES);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;

    let rafId = 0;

    const measure = () => {
      rafId = 0;
      const next = computeScrollEdges({
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
        scrollLeft: el.scrollLeft,
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
      });
      el.dataset.atTop = next.top ? '0' : '1';
      el.dataset.atBottom = next.bottom ? '0' : '1';
      el.dataset.atLeft = next.left ? '0' : '1';
      el.dataset.atRight = next.right ? '0' : '1';
      setEdges((prev) => (
        prev.top === next.top
        && prev.bottom === next.bottom
        && prev.left === next.left
        && prev.right === next.right
          ? prev
          : next
      ));
    };

    const scheduleMeasure = () => {
      if (rafId) return;
      rafId = requestAnimationFrame(measure);
    };

    measure();
    el.addEventListener('scroll', measure, { passive: true });

    let resizeObserver: ResizeObserver | undefined;
    let observedChild: Element | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(scheduleMeasure);
      resizeObserver.observe(el);
      if (el.firstElementChild) {
        observedChild = el.firstElementChild;
        resizeObserver.observe(observedChild);
      }
    }

    let mutationObserver: MutationObserver | undefined;
    if (typeof MutationObserver !== 'undefined') {
      mutationObserver = new MutationObserver(() => {
        if (resizeObserver && el.firstElementChild !== observedChild) {
          if (observedChild) resizeObserver.unobserve(observedChild);
          observedChild = el.firstElementChild;
          if (observedChild) resizeObserver.observe(observedChild);
        }
        scheduleMeasure();
      });
      mutationObserver.observe(el, { childList: true, subtree: false });
    }

    return () => {
      if (rafId) cancelAnimationFrame(rafId);
      el.removeEventListener('scroll', measure);
      resizeObserver?.disconnect();
      mutationObserver?.disconnect();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref, ...deps]);

  return edges;
}
