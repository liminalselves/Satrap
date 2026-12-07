import { describe, expect, it } from 'vitest';
import {
  advanceEasterEggClick,
  resolveReleaseNote,
  versionEasterEggContent,
} from './versionEasterEggContent';

describe('versionEasterEggContent', () => {
  it('集中提供完整彩蛋配置与当前版本更新条目', () => {
    expect(versionEasterEggContent.trigger.requiredClicks).toBe(5);
    expect(versionEasterEggContent.ui.stageHint).toBeTruthy();
    expect(versionEasterEggContent.ui.confettiButtonLabel).toBeTruthy();

    const resolved = resolveReleaseNote('0.2.0');
    expect(resolved.matched).toBe(true);
    expect(resolved.entry.sections.length).toBeGreaterThan(0);
    expect(resolved.entry.sections.every((section) => section.items.length > 0)).toBe(true);
  });

  it('未知版本号回退到既有条目并标记未精确命中', () => {
    const resolved = resolveReleaseNote('9.9.9');
    expect(resolved.matched).toBe(false);
    expect(resolved.version).toBe('9.9.9');
    expect(resolved.entry.title).toBeTruthy();
  });

  it('连点计数在时间窗内累加, 超窗重置并在第 5 下解锁', () => {
    let state = { count: 0, lastAt: 0 };

    const first = advanceEasterEggClick(state, 1000, 5, 2200);
    expect(first).toEqual({ count: 1, lastAt: 1000, unlocked: false, step: 1 });

    // 超出时间窗重新计数
    const reset = advanceEasterEggClick(first, 4000, 5, 2200);
    expect(reset).toEqual({ count: 1, lastAt: 4000, unlocked: false, step: 1 });

    state = reset;
    for (let i = 2; i <= 4; i++) {
      const next = advanceEasterEggClick(state, 4000 + i * 200, 5, 2200);
      expect(next.unlocked).toBe(false);
      expect(next.step).toBe(i);
      state = { count: next.count, lastAt: next.lastAt };
    }

    const fifth = advanceEasterEggClick(state, 5000, 5, 2200);
    expect(fifth).toEqual({ count: 0, lastAt: 0, unlocked: true, step: 5 });
  });
});
