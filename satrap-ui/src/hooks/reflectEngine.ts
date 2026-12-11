/**
 * 全局玻璃反光引擎
 *
 * 不需要每个组件注册: 自动追踪 DOM 中带 .surface / .tile / .ctl / .nav-item / .glass-card 的可见元素,
 * 单个 pointermove + rAF 读写分离批处理写入 --mx / --my 与 data-near.
 * 元素矩形按帧缓存, 滚动或容器尺寸变化时失效.
 */

const SELECTOR = '.surface, .tile, .ctl, .nav-item, .glass-card';
const NEAR_RANGE = 120;

type Tracked = { el: HTMLElement; rect: DOMRect | null; near: boolean; lastX: number; lastY: number };

export function startReflectEngine(root: HTMLElement = document.body) {
  const tracked = new Map<HTMLElement, Tracked>();
  const visible = new Set<Tracked>();
  let px = -9999;
  let py = -9999;
  let frame = 0;
  let rectsDirty = true;

  const io = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const item = tracked.get(entry.target as HTMLElement);
      if (!item) continue;
      if (entry.isIntersecting) visible.add(item);
      else {
        visible.delete(item);
        reset(item);
      }
    }
  });

  const add = (el: HTMLElement): boolean => {
    if (el.dataset.noReflect === '1' || tracked.has(el)) return false;
    const item: Tracked = { el, rect: null, near: false, lastX: NaN, lastY: NaN };
    tracked.set(el, item);
    io.observe(el);
    return true;
  };
  const remove = (el: HTMLElement): boolean => {
    const item = tracked.get(el);
    if (!item) return false;
    io.unobserve(el);
    visible.delete(item);
    tracked.delete(el);
    return true;
  };
  const scan = (node: Node, fn: (el: HTMLElement) => boolean): boolean => {
    if (!(node instanceof HTMLElement)) return false;
    let changed = false;
    if (node.matches(SELECTOR) && fn(node)) changed = true;
    node.querySelectorAll<HTMLElement>(SELECTOR).forEach((el) => {
      if (fn(el)) changed = true;
    });
    return changed;
  };

  const mo = new MutationObserver((records) => {
    let changed = false;
    for (const record of records) {
      record.addedNodes.forEach((n) => {
        if (scan(n, add)) changed = true;
      });
      record.removedNodes.forEach((n) => {
        if (scan(n, remove)) changed = true;
      });
    }
    if (changed) rectsDirty = true;
  });

  function reset(item: Tracked) {
    if (!item.near) return;
    item.near = false;
    item.lastX = NaN;
    item.lastY = NaN;
    item.el.removeAttribute('data-near');
    item.el.style.removeProperty('--mx');
    item.el.style.removeProperty('--my');
  }

  function tick() {
    frame = 0;
    if (px <= -999 || py <= -999) {
      for (const item of visible) {
        if (item.near) reset(item);
      }
      return;
    }

    // Phase 1 (纯读): 集中测量脏矩形, 避免循环内读写交替引发多次强制同步布局
    if (rectsDirty) {
      for (const item of visible) {
        item.rect = item.el.getBoundingClientRect();
      }
      rectsDirty = false;
    } else {
      for (const item of visible) {
        if (!item.rect) item.rect = item.el.getBoundingClientRect();
      }
    }

    // Phase 2 (纯写): 仅在坐标或近距状态变化时更新内联样式与属性
    for (const item of visible) {
      const r = item.rect!;
      const dx = Math.max(r.left - px, 0, px - r.right);
      const dy = Math.max(r.top - py, 0, py - r.bottom);
      const near = dx < NEAR_RANGE && dy < NEAR_RANGE;
      if (near) {
        const mx = Math.round(px - r.left);
        const my = Math.round(py - r.top);
        if (mx !== item.lastX) {
          item.lastX = mx;
          item.el.style.setProperty('--mx', `${mx}px`);
        }
        if (my !== item.lastY) {
          item.lastY = my;
          item.el.style.setProperty('--my', `${my}px`);
        }
        if (!item.near) {
          item.near = true;
          item.el.setAttribute('data-near', '1');
        }
      } else {
        reset(item);
      }
    }
  }

  const schedule = () => { if (!frame) frame = requestAnimationFrame(tick); };
  const onMove = (e: PointerEvent) => {
    if (e.pointerType === 'touch') return;
    px = e.clientX;
    py = e.clientY;
    schedule();
  };
  const onLeave = () => { px = py = -9999; schedule(); };
  const invalidate = () => {
    rectsDirty = true;
    if (px > -999 && py > -999) schedule();
  };
  const markDirty = () => { rectsDirty = true; };

  scan(root, add);
  mo.observe(root, { childList: true, subtree: true });
  window.addEventListener('pointermove', onMove, { passive: true });
  document.addEventListener('pointerleave', onLeave);
  window.addEventListener('scroll', invalidate, { passive: true, capture: true });
  window.addEventListener('resize', invalidate);
  root.addEventListener('transitionend', markDirty, { passive: true });
  const ro = typeof ResizeObserver === 'function' ? new ResizeObserver(markDirty) : null;
  ro?.observe(root);

  return () => {
    mo.disconnect();
    io.disconnect();
    ro?.disconnect();
    cancelAnimationFrame(frame);
    window.removeEventListener('pointermove', onMove);
    document.removeEventListener('pointerleave', onLeave);
    window.removeEventListener('scroll', invalidate, { capture: true });
    window.removeEventListener('resize', invalidate);
    root.removeEventListener('transitionend', markDirty);
  };
}
