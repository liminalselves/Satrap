import { afterEach, describe, expect, it } from 'vitest';
import { computeRemainingDuration, dismissToast, subscribeToasts, toast, type Toast } from './Toast';

describe('components/ui/Toast', () => {
  const activeIds = new Set<string>();

  afterEach(() => {
    activeIds.forEach((id) => dismissToast(id));
    activeIds.clear();
  });

  it('computeRemainingDuration 按已流逝时间扣减剩余时长并钳制在非负范围', () => {
    expect(computeRemainingDuration(5000, 1200)).toBe(3800);
    expect(computeRemainingDuration(1000, 1500)).toBe(0);
    expect(computeRemainingDuration(3000, -200)).toBe(3000);
  });

  it('同类同文案重复提示递增 count, 未传 duration 时保留首次自定义时长', () => {
    let snapshots: Toast[] = [];
    const unsubscribe = subscribeToasts((next) => {
      snapshots = next;
    });

    try {
      const firstId = toast('info', '操作已触发', 8000);
      activeIds.add(firstId);
      expect(snapshots).toHaveLength(1);
      expect(snapshots[0]).toMatchObject({ id: firstId, type: 'info', message: '操作已触发', duration: 8000 });

      const secondId = toast('info', '操作已触发');
      expect(secondId).toBe(firstId);
      expect(snapshots).toHaveLength(1);
      expect(snapshots[0]).toMatchObject({ id: firstId, count: 2, duration: 8000 });

      const thirdId = toast('info', '操作已触发', 3000);
      expect(thirdId).toBe(firstId);
      expect(snapshots[0]).toMatchObject({ id: firstId, count: 3, duration: 3000 });
    } finally {
      unsubscribe();
    }
  });

  it('dismissToast 移除目标通知且多次调用保持幂等', () => {
    let snapshots: Toast[] = [];
    const unsubscribe = subscribeToasts((next) => {
      snapshots = next;
    });

    try {
      const id = toast('success', '保存完成');
      activeIds.add(id);
      expect(snapshots.some((item) => item.id === id)).toBe(true);

      dismissToast(id);
      expect(snapshots.some((item) => item.id === id)).toBe(false);

      dismissToast(id);
      expect(snapshots.some((item) => item.id === id)).toBe(false);
      activeIds.delete(id);
    } finally {
      unsubscribe();
    }
  });
});
