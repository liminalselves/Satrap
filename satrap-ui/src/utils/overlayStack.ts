/** 判断键盘事件是否处于中文/日文等 IME 组合输入态 (含 Safari/Chromium keyCode 229 兜底) */
export function isImeComposing(event: {
  isComposing?: boolean;
  keyCode?: number;
  nativeEvent?: { isComposing?: boolean; keyCode?: number };
}): boolean {
  return Boolean(
    event.isComposing
    || event.keyCode === 229
    || event.nativeEvent?.isComposing
    || event.nativeEvent?.keyCode === 229,
  );
}

interface EscapeEntry {
  id: symbol;
  onEscape: () => void;
}

const escapeStack: EscapeEntry[] = [];
let listening = false;
let passwordGateLocked = false;

/** 记录密码门是否正在遮挡页面, 用于屏蔽底层 Escape 与全局快捷键 */
export function setPasswordGateLocked(locked: boolean): void {
  passwordGateLocked = locked;
}

export function isPasswordGateLocked(): boolean {
  return passwordGateLocked;
}

function handleCaptureKeyDown(event: KeyboardEvent): void {
  if (event.key !== 'Escape' || isImeComposing(event)) return;
  if (passwordGateLocked) return;
  const top = escapeStack[escapeStack.length - 1];
  if (!top) return;
  event.preventDefault();
  event.stopPropagation();
  top.onEscape();
}

/**
 * 将浮层 (Drawer / Modal / CommandPalette / Select / Popover) 登记到全局 Escape 栈:
 * 嵌套打开时严格按 LIFO 顺序仅关闭栈顶, 且统一忽略 IME 组合态。
 */
export function registerEscapeLayer(onEscape: () => void): () => void {
  const entry: EscapeEntry = { id: Symbol('escape-layer'), onEscape };
  escapeStack.push(entry);
  if (!listening && typeof document !== 'undefined') {
    document.addEventListener('keydown', handleCaptureKeyDown, true);
    listening = true;
  }
  return () => {
    const index = escapeStack.indexOf(entry);
    if (index !== -1) escapeStack.splice(index, 1);
    if (escapeStack.length === 0 && listening && typeof document !== 'undefined') {
      document.removeEventListener('keydown', handleCaptureKeyDown, true);
      listening = false;
    }
  };
}

export function hasOpenEscapeLayer(): boolean {
  return escapeStack.length > 0;
}

/**
 * 焦点是否已落在浮层内的某个元素上 (浮层面板自身不算)
 *
 * 浮层打开后延迟一帧才做初始聚焦; 这一帧里用户已经点进面板内的输入框时, 初始聚焦应让位, 不再把焦点抢走
 */
export function isFocusInside(panel: HTMLElement | null): boolean {
  const active = typeof document === 'undefined' ? null : document.activeElement;
  return Boolean(panel && active && active !== panel && panel.contains(active));
}

const FOCUSABLE_SELECTOR = 'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';

/** 获取容器内当前可见且可聚焦的元素列表 (用于 Modal / Drawer 焦点陷阱) */
export function getFocusableElements(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (element) => !element.hasAttribute('disabled')
      && element.getAttribute('aria-hidden') !== 'true'
      && element.getClientRects().length > 0,
  );
}

/** 判断触发器是否已被视口或可滚动/裁剪祖先容器完全遮出可视区域 */
export function isTriggerClippedByScrollParent(trigger: HTMLElement): boolean {
  const t = trigger.getBoundingClientRect();
  if (t.bottom <= 0 || t.top >= window.innerHeight || t.right <= 0 || t.left >= window.innerWidth) {
    return true;
  }
  let parent = trigger.parentElement;
  while (parent && parent !== document.body && parent !== document.documentElement) {
    const style = getComputedStyle(parent);
    if (/(auto|scroll|hidden|clip)/.test(`${style.overflowY} ${style.overflowX}`)) {
      const p = parent.getBoundingClientRect();
      if (t.bottom <= p.top || t.top >= p.bottom || t.right <= p.left || t.left >= p.right) {
        return true;
      }
    }
    parent = parent.parentElement;
  }
  return false;
}
