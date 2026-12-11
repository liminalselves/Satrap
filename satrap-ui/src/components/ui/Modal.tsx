import { useEffect, useCallback, useId, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import { cn } from '@/utils/cn';
import { getFocusableElements, registerEscapeLayer } from '@/utils/overlayStack';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { usePresence } from '@/hooks/usePresence';
import { Button } from './Button';

export interface ModalProps {
  open: boolean;
  onClose: () => void;
  title?: string;
  children: React.ReactNode;
  size?: 'sm' | 'md' | 'lg' | 'xl' | '2xl' | '3xl';
  showClose?: boolean;
  /** 固定在滚动区外的底栏, 按钮阴影不被滚动容器裁切 */
  footer?: React.ReactNode;
}

// 全局 Modal 栈: 嵌套弹窗时只有栈顶(最上层)响应 Escape / 遮罩点击
const modalStack: symbol[] = [];
// 递增层级计数器: 每打开一个 Modal 分配更高 z-index, 避免渲染期读栈不可靠
// 基数高于新组件库的 Drawer(110)/Modal(120), 抽屉内打开的旧弹窗不被遮挡
const Z_BASE = 125;
let zCounter = Z_BASE;

export function Modal({
  open,
  onClose,
  title,
  children,
  size = 'md',
  showClose = true,
  footer,
}: ModalProps) {
  const idRef = useRef<symbol>(Symbol('modal'));
  const id = idRef.current;
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  // 本 Modal 的层级, 打开时分配(后打开者更高)
  const [zIndex, setZIndex] = useState(Z_BASE);

  const isTop = useCallback(() => modalStack[modalStack.length - 1] === id, [id]);

  // 进出栈 + 分配层级 + 注册统一 Escape 栈
  useEffect(() => {
    if (!open) return;
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    modalStack.push(id);
    setZIndex(++zCounter);
    document.body.style.overflow = 'hidden';
    const first = dialogRef.current?.querySelector<HTMLElement>('[data-autofocus]')
      ?? getFocusableElements(dialogRef.current)[0];
    (first || dialogRef.current)?.focus();
    const unregisterEscape = registerEscapeLayer(() => {
      if (isTop()) onCloseRef.current();
    });
    return () => {
      unregisterEscape();
      const idx = modalStack.indexOf(id);
      if (idx !== -1) modalStack.splice(idx, 1);
      if (modalStack.length === 0) {
        document.body.style.overflow = '';
        zCounter = Z_BASE;   // 全部关闭后重置, 避免无限增长
      }
      previousFocus?.focus();
    };
  }, [open, id, isTop]);

  // Tab 焦点陷阱 (Escape 已交由全局 Escape 栈按 LIFO 处理)
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Tab' || !isTop()) return;
      const dialog = dialogRef.current;
      if (!dialog) return;
      const focusable = getFocusableElements(dialog);
      if (focusable.length === 0) { e.preventDefault(); dialog.focus(); return; }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (e.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        e.preventDefault(); last.focus();
      } else if (!e.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        e.preventDefault(); first.focus();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, isTop]);

  const { mounted, state } = usePresence(open, 180);
  if (!mounted) return null;
  const closing = state === 'closing';

  const sizeClasses = {
    sm: 'max-w-sm',
    md: 'max-w-md',
    lg: 'max-w-lg',
    xl: 'max-w-xl',
    '2xl': 'max-w-5xl',
    '3xl': 'max-w-3xl',
  };

  return createPortal(
    <div className={cn('fixed inset-0 flex items-center justify-center p-4', closing && 'pointer-events-none')} style={{ zIndex }}>
      <div className={cn('absolute inset-0 bg-black/40 backdrop-blur-[6px] [[data-theme=light]_&]:bg-white/40', closing ? 'animate-fade-out' : 'animate-fade')} aria-hidden onClick={() => { if (isTop()) onClose(); }} />
      <div
        ref={dialogRef}
        className={cn(
          'surface surface-strong relative flex max-h-[min(86vh,820px)] w-full flex-col !rounded-[22px] p-6 !shadow-[var(--shadow-3)] outline-none',
          sizeClasses[size]
        )}
        role="dialog"
        aria-modal="true"
        aria-labelledby={title ? titleId : undefined}
        tabIndex={-1}
        style={{ animation: closing ? 'dialog-out 180ms var(--ease-standard) forwards' : 'dialog-in 420ms var(--ease-out) both' }}
      >
        {(title || showClose) && (
          <div className="flex items-center justify-between mb-4 shrink-0">
            {title && <h3 id={titleId} className="text-lg font-semibold text-fg">{title}</h3>}
            {showClose && (
              <Button variant="ghost" size="sm" onClick={onClose} className="-mr-2 ml-auto h-8 w-8 !p-0">
                <X className="h-4 w-4" />
              </Button>
            )}
          </div>
        )}
        {/* 上下负边距留出卡片悬停阴影的空间, 不改变内容位置 */}
        <UiModalScrollBody>{children}</UiModalScrollBody>
        {footer && (
          <div className="-mx-6 mt-3 flex shrink-0 items-center justify-end gap-2 border-t border-line px-6 pt-4">
            {footer}
          </div>
        )}
      </div>
    </div>,
    document.body
  );
}

function UiModalScrollBody({ children }: { children: ReactNode }) {
  const bodyRef = useRef<HTMLDivElement>(null);
  useScrollEdges(bodyRef);
  return (
    <div ref={bodyRef} className="scroll fade-edges -mx-6 -my-3 min-h-0 flex-1 px-6 py-3">
      {children}
    </div>
  );
}
