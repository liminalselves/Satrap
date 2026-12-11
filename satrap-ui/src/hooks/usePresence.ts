import { useEffect, useState } from 'react';

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  if (document.documentElement.dataset.motion === 'reduced') return true;
  return Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
}

/**
 * 延迟卸载以承载弹窗与抽屉的退场动画, 兼容 SSR 并尊重减少动画偏好
 *
 * 参数:
 * - open: 逻辑开关状态
 * - durationMs: 退场持续时间 (毫秒)
 */
export function usePresence(
  open: boolean,
  durationMs = 180,
): { mounted: boolean; state: 'open' | 'closing' } {
  const [mounted, setMounted] = useState(open);

  useEffect(() => {
    if (open) {
      setMounted(true);
      return;
    }
    if (durationMs <= 0 || prefersReducedMotion()) {
      setMounted(false);
      return;
    }
    const timer = window.setTimeout(() => {
      setMounted(false);
    }, durationMs);
    return () => window.clearTimeout(timer);
  }, [open, durationMs]);

  return {
    mounted: open || mounted,
    state: open ? 'open' : 'closing',
  };
}
