import type { Tint } from '@/components/kit/tints';
import rawContent from './versionEasterEgg.json';

export interface VersionReleaseSection {
  title: string;
  tone?: Tint;
  items: string[];
}

export interface VersionReleaseEntry {
  badge: string;
  codename: string;
  title: string;
  date: string;
  tagline: string;
  quote: string;
  sections: VersionReleaseSection[];
}

export interface VersionEasterEggContent {
  trigger: {
    requiredClicks: number;
    resetWindowMs: number;
    cardAriaLabel: string;
    stepHints: string[];
  };
  ui: {
    dialogLabel: string;
    closeLabel: string;
    confettiButtonLabel: string;
    stageHint: string;
    revisionPrefix: string;
    fallbackReleaseSummary: string;
    notesEmptyText: string;
    footerCredit: string;
  };
  releases: Record<string, VersionReleaseEntry>;
}

export interface EasterEggClickState {
  count: number;
  lastAt: number;
}

export interface EasterEggClickResult extends EasterEggClickState {
  unlocked: boolean;
  step: number;
}

export const versionEasterEggContent = rawContent as VersionEasterEggContent;

/**
 * 解析当前版本号对应的更新内容与纪念卡信息
 *
 * 精确命中失败时回退到最近一条声明记录, 仅用于保证升级版本号后彩蛋页仍可正常展示
 */
export function resolveReleaseNote(
  version: string,
  content: VersionEasterEggContent = versionEasterEggContent,
): { version: string; matched: boolean; entry: VersionReleaseEntry } {
  const exact = content.releases[version];
  if (exact) {
    return { version, matched: true, entry: exact };
  }
  const latestKey = Object.keys(content.releases)[0];
  if (latestKey) {
    return { version, matched: false, entry: content.releases[latestKey] };
  }
  return {
    version,
    matched: false,
    entry: {
      badge: 'RELEASE',
      codename: `v${version}`,
      title: 'Satrap',
      date: '',
      tagline: content.ui.fallbackReleaseSummary,
      quote: content.ui.footerCredit,
      sections: [],
    },
  };
}

/** 推进版本号连点状态; 超出时间窗口重新计次, 达到阈值后触发解锁并复位 */
export function advanceEasterEggClick(
  state: EasterEggClickState,
  now: number,
  requiredClicks: number,
  resetWindowMs: number,
): EasterEggClickResult {
  const threshold = Math.max(1, requiredClicks);
  const withinWindow = state.lastAt > 0 && now - state.lastAt <= resetWindowMs;
  const nextStep = withinWindow ? state.count + 1 : 1;
  if (nextStep >= threshold) {
    return { count: 0, lastAt: 0, unlocked: true, step: threshold };
  }
  return { count: nextStep, lastAt: now, unlocked: false, step: nextStep };
}
