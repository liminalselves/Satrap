import { useEffect, useRef, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { cn } from '@/utils/cn';
import { getFocusableElements, isFocusInside, registerEscapeLayer } from '@/utils/overlayStack';
import { usePresence } from '@/hooks/usePresence';

/** 右侧检查器抽屉: 不遮挡左侧列表, Esc 关闭并归还焦点 */
export function Drawer({ open, onClose, label, children, width = 720, className }: {
  open: boolean; onClose: () => void; label: string; children: ReactNode; width?: number; className?: string;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    restoreRef.current = document.activeElement as HTMLElement;
    const panel = panelRef.current;
    requestAnimationFrame(() => {
      if (!panel || isFocusInside(panel)) return;
      (panel.querySelector<HTMLElement>('[data-autofocus]') ?? panel).focus();
    });
    const unregisterEscape = registerEscapeLayer(() => onCloseRef.current());
    const onTab = (e: KeyboardEvent) => {
      if (e.key !== 'Tab' || !panel) return;
      // 抽屉上方另有弹窗时让上层弹窗接管 Tab 焦点陷阱
      const dialogs = document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]');
      if (dialogs.length > 0 && dialogs[dialogs.length - 1] !== panel) return;
      const els = getFocusableElements(panel);
      if (!els.length) { e.preventDefault(); panel.focus(); return; }
      const first = els[0];
      const last = els[els.length - 1];
      if (e.shiftKey && (document.activeElement === first || !panel.contains(document.activeElement))) {
        e.preventDefault(); last.focus();
      } else if (!e.shiftKey && (document.activeElement === last || !panel.contains(document.activeElement))) {
        e.preventDefault(); first.focus();
      }
    };
    document.addEventListener('keydown', onTab, true);
    return () => {
      unregisterEscape();
      document.removeEventListener('keydown', onTab, true);
      restoreRef.current?.focus?.();
    };
  }, [open]);

  const { mounted, state } = usePresence(open, 180);
  if (!mounted) return null;
  const closing = state === 'closing';
  return createPortal(
    <div className={cn('fixed inset-0 z-[110]', closing && 'pointer-events-none')}>
      <div className={cn('absolute inset-0 bg-black/25 [[data-theme=light]_&]:bg-slate-500/10', closing ? 'animate-fade-out' : 'animate-fade')} onClick={onClose} aria-hidden />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label={label}
        tabIndex={-1}
        className={cn('surface surface-strong absolute bottom-2 right-2 top-2 flex max-w-[calc(100vw-16px)] flex-col !rounded-[22px] !shadow-[var(--shadow-3)] outline-none', className)}
        style={{ width, animation: closing ? 'drawer-out 180ms var(--ease-standard) forwards' : 'drawer-in 420ms var(--ease-out) both' }}
      >
        {children}
      </div>
    </div>,
    document.body,
  );
}
