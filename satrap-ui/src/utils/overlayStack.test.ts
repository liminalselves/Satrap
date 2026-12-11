import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  hasOpenEscapeLayer,
  isFocusInside,
  isImeComposing,
  isPasswordGateLocked,
  isTriggerClippedByScrollParent,
  registerEscapeLayer,
  setPasswordGateLocked,
} from './overlayStack';

type Listener = (event: KeyboardEvent) => void;

function installFakeDocument() {
  const listeners = new Map<string, Set<Listener>>();
  const fakeDoc = {
    addEventListener: vi.fn((type: string, fn: Listener, capture?: boolean) => {
      const key = `${type}:${capture ? 'capture' : 'bubble'}`;
      if (!listeners.has(key)) listeners.set(key, new Set());
      listeners.get(key)!.add(fn);
    }),
    removeEventListener: vi.fn((type: string, fn: Listener, capture?: boolean) => {
      const key = `${type}:${capture ? 'capture' : 'bubble'}`;
      listeners.get(key)?.delete(fn);
    }),
  };
  const previous = globalThis.document;
  Object.defineProperty(globalThis, 'document', { value: fakeDoc, configurable: true, writable: true });

  const dispatchEscape = (overrides: Partial<KeyboardEvent> = {}) => {
    const preventDefault = vi.fn();
    const stopPropagation = vi.fn();
    const event = {
      key: 'Escape',
      isComposing: false,
      keyCode: 27,
      preventDefault,
      stopPropagation,
      ...overrides,
    } as unknown as KeyboardEvent;
    for (const fn of [...(listeners.get('keydown:capture') ?? [])]) {
      fn(event);
    }
    return { preventDefault, stopPropagation };
  };

  const restore = () => {
    Object.defineProperty(globalThis, 'document', { value: previous, configurable: true, writable: true });
  };

  return { fakeDoc, dispatchEscape, restore };
}

describe('utils/overlayStack', () => {
  let env: ReturnType<typeof installFakeDocument>;

  beforeEach(() => {
    setPasswordGateLocked(false);
    env = installFakeDocument();
  });

  afterEach(() => {
    setPasswordGateLocked(false);
    env.restore();
  });

  it('按 LIFO 顺序逐层关闭浮层, 不会一次关穿底层抽屉或弹窗', () => {
    const order: string[] = [];
    const unsubs: Record<string, () => void> = {};

    unsubs.drawer = registerEscapeLayer(() => {
      order.push('drawer');
      unsubs.drawer();
    });
    unsubs.modal = registerEscapeLayer(() => {
      order.push('modal');
      unsubs.modal();
    });
    unsubs.select = registerEscapeLayer(() => {
      order.push('select');
      unsubs.select();
    });

    expect(hasOpenEscapeLayer()).toBe(true);
    expect(env.fakeDoc.addEventListener).toHaveBeenCalledTimes(1);

    const first = env.dispatchEscape();
    expect(order).toEqual(['select']);
    expect(first.preventDefault).toHaveBeenCalledTimes(1);
    expect(first.stopPropagation).toHaveBeenCalledTimes(1);

    env.dispatchEscape();
    expect(order).toEqual(['select', 'modal']);

    env.dispatchEscape();
    expect(order).toEqual(['select', 'modal', 'drawer']);
    expect(hasOpenEscapeLayer()).toBe(false);
    expect(env.fakeDoc.removeEventListener).toHaveBeenCalledTimes(1);
  });

  it('IME 组合态 (isComposing 或 keyCode 229) 不触发 Escape 关闭', () => {
    const onEscape = vi.fn();
    const unsub = registerEscapeLayer(onEscape);
    try {
      const r1 = env.dispatchEscape({ isComposing: true });
      const r2 = env.dispatchEscape({ keyCode: 229 });
      expect(onEscape).not.toHaveBeenCalled();
      expect(r1.preventDefault).not.toHaveBeenCalled();
      expect(r2.preventDefault).not.toHaveBeenCalled();
    } finally {
      unsub();
    }
  });

  it('PasswordGate 锁定时屏蔽底层浮层的 Escape 事件', () => {
    const onEscape = vi.fn();
    const unsub = registerEscapeLayer(onEscape);
    try {
      setPasswordGateLocked(true);
      expect(isPasswordGateLocked()).toBe(true);
      env.dispatchEscape();
      expect(onEscape).not.toHaveBeenCalled();

      setPasswordGateLocked(false);
      env.dispatchEscape();
      expect(onEscape).toHaveBeenCalledTimes(1);
    } finally {
      unsub();
    }
  });

  it('isImeComposing 正确识别原生与 React 合成事件中的组合输入态', () => {
    expect(isImeComposing({ isComposing: true })).toBe(true);
    expect(isImeComposing({ keyCode: 229 })).toBe(true);
    expect(isImeComposing({ nativeEvent: { isComposing: true } })).toBe(true);
    expect(isImeComposing({ nativeEvent: { keyCode: 229 } })).toBe(true);
    expect(isImeComposing({ isComposing: false, keyCode: 13 })).toBe(false);
  });

  it('isFocusInside 仅在焦点落在面板内的子元素上时为真, 面板自身与面板外都不算', () => {
    const input = { nodeName: 'INPUT' };
    const outside = { nodeName: 'BUTTON' };
    const panel = { nodeName: 'DIV', contains: (node: unknown) => node === panel || node === input };
    const setActive = (value: unknown) => {
      Object.defineProperty(env.fakeDoc, 'activeElement', { value, configurable: true, writable: true });
    };
    const asPanel = panel as unknown as HTMLElement;

    setActive(input);
    expect(isFocusInside(asPanel)).toBe(true);
    setActive(panel);
    expect(isFocusInside(asPanel)).toBe(false);
    setActive(outside);
    expect(isFocusInside(asPanel)).toBe(false);
    setActive(null);
    expect(isFocusInside(asPanel)).toBe(false);
    setActive(input);
    expect(isFocusInside(null)).toBe(false);
  });

  it('isTriggerClippedByScrollParent 检测滚动祖先边界裁剪与视口外场景', () => {
    const prevWindow = globalThis.window;
    const prevGetComputedStyle = globalThis.getComputedStyle;
    const docRecord = env.fakeDoc as unknown as { body?: unknown; documentElement?: unknown };
    const prevBody = docRecord.body;
    const prevDocEl = docRecord.documentElement;
    Object.defineProperty(globalThis, 'window', { value: { innerWidth: 1200, innerHeight: 800 }, configurable: true, writable: true });
    Object.defineProperty(env.fakeDoc, 'body', { value: { nodeName: 'BODY' }, configurable: true, writable: true });
    Object.defineProperty(env.fakeDoc, 'documentElement', { value: { nodeName: 'HTML' }, configurable: true, writable: true });

    let parentRect = { top: 100, bottom: 300, left: 0, right: 400 };
    let triggerRect = { top: 150, bottom: 186, left: 20, right: 220 };
    const scrollParent = {
      parentElement: docRecord.body as unknown as HTMLElement,
      getBoundingClientRect: () => parentRect,
    } as unknown as HTMLElement;
    const trigger = {
      parentElement: scrollParent,
      getBoundingClientRect: () => triggerRect,
    } as unknown as HTMLElement;

    Object.defineProperty(globalThis, 'getComputedStyle', {
      value: () => ({ overflowY: 'auto', overflowX: 'visible' }),
      configurable: true,
      writable: true,
    });

    try {
      expect(isTriggerClippedByScrollParent(trigger)).toBe(false);
      triggerRect = { top: 60, bottom: 96, left: 20, right: 220 };
      expect(isTriggerClippedByScrollParent(trigger)).toBe(true);
      parentRect = { top: 100, bottom: 300, left: 0, right: 400 };
      triggerRect = { top: 305, bottom: 340, left: 20, right: 220 };
      expect(isTriggerClippedByScrollParent(trigger)).toBe(true);
      triggerRect = { top: -40, bottom: -4, left: 20, right: 220 };
      expect(isTriggerClippedByScrollParent(trigger)).toBe(true);
    } finally {
      Object.defineProperty(globalThis, 'window', { value: prevWindow, configurable: true, writable: true });
      Object.defineProperty(globalThis, 'getComputedStyle', { value: prevGetComputedStyle, configurable: true, writable: true });
      Object.defineProperty(env.fakeDoc, 'body', { value: prevBody, configurable: true, writable: true });
      Object.defineProperty(env.fakeDoc, 'documentElement', { value: prevDocEl, configurable: true, writable: true });
    }
  });
});
