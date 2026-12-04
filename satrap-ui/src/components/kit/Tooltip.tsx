import { cloneElement, useEffect, useId, useLayoutEffect, useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';

interface TooltipProps {
  content: string;
  shortcut?: string;
  side?: 'top' | 'bottom' | 'right';
  children: ReactElement;
}

const VIEWPORT_PAD = 8;

export function Tooltip({ content, shortcut, side = 'bottom', children }: TooltipProps) {
  const id = useId();
  const [anchor, setAnchor] = useState<{ rect: DOMRect; side: 'top' | 'bottom' | 'right' } | null>(null);
  const [coords, setCoords] = useState<{ left: number; top: number } | null>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  const timer = useRef<number>();

  useEffect(() => () => window.clearTimeout(timer.current), []);

  const show = (el: HTMLElement) => {
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      setCoords(null);
      setAnchor({ rect: el.getBoundingClientRect(), side });
    }, 380);
  };
  const hide = () => {
    window.clearTimeout(timer.current);
    setAnchor(null);
    setCoords(null);
  };

  useLayoutEffect(() => {
    if (!anchor || !tipRef.current) return;
    const tip = tipRef.current.getBoundingClientRect();
    const { rect, side: preferred } = anchor;
    let left: number;
    let top: number;

    if (preferred === 'right') {
      left = rect.right + 10;
      if (left + tip.width > window.innerWidth - VIEWPORT_PAD && rect.left - 10 - tip.width >= VIEWPORT_PAD) {
        left = rect.left - 10 - tip.width;
      }
      top = rect.top + (rect.height - tip.height) / 2;
    } else if (preferred === 'top') {
      left = rect.left + (rect.width - tip.width) / 2;
      top = rect.top - tip.height - 8;
      if (top < VIEWPORT_PAD && rect.bottom + 8 + tip.height <= window.innerHeight - VIEWPORT_PAD) {
        top = rect.bottom + 8;
      }
    } else {
      left = rect.left + (rect.width - tip.width) / 2;
      top = rect.bottom + 8;
      if (top + tip.height > window.innerHeight - VIEWPORT_PAD && rect.top - 8 - tip.height >= VIEWPORT_PAD) {
        top = rect.top - tip.height - 8;
      }
    }

    const maxLeft = Math.max(VIEWPORT_PAD, window.innerWidth - tip.width - VIEWPORT_PAD);
    const maxTop = Math.max(VIEWPORT_PAD, window.innerHeight - tip.height - VIEWPORT_PAD);
    setCoords({
      left: Math.min(Math.max(VIEWPORT_PAD, left), maxLeft),
      top: Math.min(Math.max(VIEWPORT_PAD, top), maxTop),
    });
  }, [anchor, content, shortcut]);

  return (
    <>
      {cloneElement(children, {
        'aria-describedby': anchor ? id : undefined,
        onPointerEnter: (e: React.PointerEvent<HTMLElement>) => { children.props.onPointerEnter?.(e); show(e.currentTarget); },
        onPointerLeave: (e: React.PointerEvent<HTMLElement>) => { children.props.onPointerLeave?.(e); hide(); },
        onFocus: (e: React.FocusEvent<HTMLElement>) => { children.props.onFocus?.(e); if (e.currentTarget.matches(':focus-visible')) show(e.currentTarget); },
        onBlur: (e: React.FocusEvent<HTMLElement>) => { children.props.onBlur?.(e); hide(); },
        onClick: (e: React.MouseEvent<HTMLElement>) => { children.props.onClick?.(e); hide(); },
      })}
      {anchor && createPortal(
        <div
          ref={tipRef}
          id={id}
          role="tooltip"
          className="pointer-events-none fixed z-[200] animate-pop"
          style={{
            left: coords ? coords.left : -9999,
            top: coords ? coords.top : -9999,
            visibility: coords ? 'visible' : 'hidden',
          }}
        >
          <div className="flex items-center gap-2 rounded-md border border-line px-2.5 py-1.5 text-xs text-fg shadow-lg surface-strong backdrop-blur-xl">
            {content}
            {shortcut && <span className="kbd">{shortcut}</span>}
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
