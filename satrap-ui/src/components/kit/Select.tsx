import {
  Children, Fragment, isValidElement, useEffect, useId, useLayoutEffect, useMemo, useRef, useState,
  type KeyboardEvent, type ReactElement, type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';
import { Check, ChevronDown } from 'lucide-react';
import { cn } from '@/utils/cn';
import { isImeComposing, isTriggerClippedByScrollParent, registerEscapeLayer } from '@/utils/overlayStack';

export interface SelectOption {
  value: string;
  label: string;
  description?: string;
  icon?: ReactNode;
  disabled?: boolean;
}

type OptionProps = { value?: string | number; disabled?: boolean; children?: ReactNode };

function textOf(node: ReactNode): string {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (isValidElement<{ children?: ReactNode }>(node)) return textOf(node.props.children);
  return '';
}

/** 把 <option> 子元素 (可嵌在数组、Fragment、条件表达式里) 转成选项 */
function optionsFromChildren(children: ReactNode): SelectOption[] {
  const result: SelectOption[] = [];
  Children.forEach(children, (child) => {
    if (!isValidElement(child)) return;
    if (child.type === Fragment) {
      result.push(...optionsFromChildren((child as ReactElement<{ children?: ReactNode }>).props.children));
      return;
    }
    if (child.type !== 'option') return;
    const props = (child as ReactElement<OptionProps>).props;
    const label = textOf(props.children);
    result.push({ value: props.value === undefined ? label : String(props.value), label, disabled: props.disabled });
  });
  return result;
}

const LIST_GAP = 6;
const LIST_MAX = 288;
const EDGE = 8;

/**
 * 玻璃下拉: 替代原生 select, 原生弹层由系统绘制无法统一外观.
 * 选项可用 options 传入, 也可沿用 <option> 子元素; 列表渲染到 body, 避免被玻璃卡片裁剪
 * editable 开启时允许直接输入自定义值, 与固定选项共用箭头和弹层样式
 */
export function Select({
  value, onChange, options: optionList, children, placeholder = '请选择', className, id, disabled, title, editable = false, ...aria
}: {
  value: string; onChange: (value: string) => void; options?: SelectOption[]; children?: ReactNode;
  placeholder?: string; className?: string; id?: string; disabled?: boolean; title?: string;
  editable?: boolean;
  'aria-invalid'?: boolean; 'aria-describedby'?: string; 'aria-label'?: string; 'aria-labelledby'?: string;
}) {
  const listId = useId();
  const triggerId = useId();
  const btnRef = useRef<HTMLElement | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const typeahead = useRef({ text: '', at: 0 });
  // 可编辑下拉框按 Esc 收起后, 继续键入自定义文本时不再反复弹出盖住下方表单
  const editableDismissedRef = useRef(false);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [rect, setRect] = useState<DOMRect | null>(null);
  const options = useMemo(() => optionList ?? optionsFromChildren(children), [optionList, children]);
  const current = options.find((o) => o.value === value);
  const focusTrigger = () => (editable ? inputRef.current : btnRef.current)?.focus();

  useLayoutEffect(() => {
    if (open && btnRef.current) setRect(btnRef.current.getBoundingClientRect());
  }, [open, editable]);

  useLayoutEffect(() => {
    if (!open) return;
    // 只滚动列表自身; scrollIntoView 会连带滚动页面, 触发下面的关闭逻辑
    const list = listRef.current;
    const item = list?.querySelector<HTMLElement>(`[data-index="${active}"]`);
    if (!list || !item) return;
    if (item.offsetTop < list.scrollTop) list.scrollTop = item.offsetTop;
    else if (item.offsetTop + item.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = item.offsetTop + item.offsetHeight - list.clientHeight;
  }, [open, active]);

  useEffect(() => {
    if (!open) return;
    const controlId = id ?? triggerId;
    const inside = (target: EventTarget | null) => {
      if (!(target instanceof Node)) return false;
      if (btnRef.current?.contains(target) || listRef.current?.contains(target)) return true;
      // 点击关联的 <label> 时由 click 转发给触发器来切换开关, 避免先在 pointerdown 关闭又被 click 立刻重新弹开
      const label = target instanceof Element ? target.closest('label') : null;
      return Boolean(label && btnRef.current && ((label.htmlFor && label.htmlFor === controlId) || label.contains(btnRef.current)));
    };
    const onPointer = (event: PointerEvent) => { if (!inside(event.target)) setOpen(false); };
    // 外层滚动时列表跟随触发器; 触发器滚出视口或可滚动祖先裁剪范围时关闭
    const onScroll = (event: Event) => {
      if (inside(event.target) || !btnRef.current) return;
      if (isTriggerClippedByScrollParent(btnRef.current)) setOpen(false);
      else setRect(btnRef.current.getBoundingClientRect());
    };
    // 通过统一 Escape 栈仅关闭当前下拉列表, 忽略 IME 组合态且不串关外层弹窗/抽屉
    const unregisterEscape = registerEscapeLayer(() => {
      if (editable) editableDismissedRef.current = true;
      setOpen(false);
      (editable ? inputRef.current : btnRef.current)?.focus();
    });
    const close = () => setOpen(false);
    window.addEventListener('pointerdown', onPointer, true);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', close);
    return () => {
      unregisterEscape();
      window.removeEventListener('pointerdown', onPointer, true);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', close);
    };
  }, [open, editable, id, triggerId]);

  useEffect(() => { if (disabled) setOpen(false); }, [disabled]);

  const enabledIndex = (from: number, step: 1 | -1) => {
    for (let n = 1; n <= options.length; n += 1) {
      const index = (from + step * n + options.length * n) % options.length;
      if (!options[index].disabled) return index;
    }
    return from;
  };
  const openList = () => {
    if (disabled || !options.length) return;
    editableDismissedRef.current = false;
    const selected = options.findIndex((o) => o.value === value);
    setActive(selected >= 0 ? selected : editable ? -1 : enabledIndex(-1, 1));
    setOpen(true);
  };
  const commit = (index: number) => {
    const option = options[index];
    if (!option || option.disabled) return;
    setOpen(false);
    focusTrigger();
    if (option.value !== value) onChange(option.value);
  };
  const jumpTo = (key: string) => {
    const now = performance.now();
    typeahead.current = { text: (now - typeahead.current.at < 700 ? typeahead.current.text : '') + key.toLowerCase(), at: now };
    const match = options.findIndex((o) => !o.disabled && o.label.toLowerCase().startsWith(typeahead.current.text));
    if (match < 0) return;
    if (open) setActive(match);
    else commit(match);
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (editable && isImeComposing(event)) return;
    if (!editable && event.key.length === 1 && event.key !== ' ' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      jumpTo(event.key);
      return;
    }
    if (!open) {
      if ((editable ? ['ArrowDown', 'ArrowUp'] : ['ArrowDown', 'ArrowUp', 'Enter', ' ']).includes(event.key)) { event.preventDefault(); openList(); }
      else if (editable && event.key === 'Enter') event.preventDefault();
      return;
    }
    if (event.key === 'ArrowDown') { event.preventDefault(); setActive((index) => enabledIndex(index, 1)); }
    else if (event.key === 'ArrowUp') { event.preventDefault(); setActive((index) => enabledIndex(index < 0 ? options.length : index, -1)); }
    else if (!editable && event.key === 'Home') { event.preventDefault(); setActive(enabledIndex(-1, 1)); }
    else if (!editable && event.key === 'End') { event.preventDefault(); setActive(enabledIndex(options.length, -1)); }
    else if (event.key === 'Enter' || (!editable && event.key === ' ')) {
      event.preventDefault();
      if (active >= 0) commit(active);
      else setOpen(false);
    }
    else if (event.key === 'Tab') setOpen(false);
  };

  const below = rect ? window.innerHeight - rect.bottom >= Math.min(LIST_MAX, rect.top) : true;
  const width = rect ? Math.min(Math.max(rect.width, 180), window.innerWidth - EDGE * 2) : 0;
  const left = rect ? Math.min(Math.max(EDGE, rect.left), window.innerWidth - width - EDGE) : 0;
  const room = rect ? (below ? window.innerHeight - rect.bottom : rect.top) - LIST_GAP - EDGE : LIST_MAX;

  return (
    <>
      {editable ? <div ref={(node) => { btnRef.current = node; }} className={cn('select-trigger field', className)}
        data-editable="" data-open={open ? '' : undefined} data-disabled={disabled ? '' : undefined} aria-invalid={aria['aria-invalid']}>
        <input ref={inputRef} id={id ?? triggerId} className="select-editable-input" type="text" role="combobox"
          aria-autocomplete="list" aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listId : undefined}
          aria-activedescendant={open && active >= 0 ? `${listId}-${active}` : undefined} data-value={value}
          disabled={disabled} title={title} value={value} placeholder={placeholder} autoComplete="off"
          onClick={(event) => { event.stopPropagation(); if (!open) openList(); }}
          onChange={(event) => {
            onChange(event.target.value);
            setActive(-1);
            if (!editableDismissedRef.current) setOpen(true);
          }}
          onBlur={() => { editableDismissedRef.current = false; }}
          onKeyDown={onKeyDown} {...aria} />
        <button type="button" tabIndex={-1} className="select-chevron" aria-label="展开选项" disabled={disabled}
          onMouseDown={(event) => event.preventDefault()}
          onClick={(event) => { event.stopPropagation(); if (open) setOpen(false); else { openList(); focusTrigger(); } }}>
          <ChevronDown aria-hidden />
        </button>
      </div> : <button
        ref={(node) => { btnRef.current = node; }}
        id={id ?? triggerId}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-activedescendant={open ? `${listId}-${active}` : undefined}
        data-value={value}
        data-open={open ? '' : undefined}
        disabled={disabled}
        title={title ?? current?.label}
        onClick={(event) => { event.stopPropagation(); if (open) setOpen(false); else openList(); }}
        onKeyDown={onKeyDown}
        className={cn('select-trigger field', className)}
        {...aria}
      >
        {current?.icon && <span aria-hidden className="flex-none">{current.icon}</span>}
        <span className={cn('select-value', !current && 'text-fg-4')}>{current?.label ?? placeholder}</span>
        <span aria-hidden className="select-chevron"><ChevronDown /></span>
      </button>}
      {open && rect && createPortal(
        <div
          ref={listRef}
          id={listId}
          role="listbox"
          aria-labelledby={id ?? triggerId}
          className="select-list scroll fade-edges fade-edges-sm py-1"
          data-placement={below ? 'bottom' : 'top'}
          onPointerDown={(event) => event.stopPropagation()}
          onClick={(event) => event.stopPropagation()}
          style={{
            left,
            width,
            maxHeight: Math.max(120, Math.min(LIST_MAX, room)),
            ...(below ? { top: rect.bottom + LIST_GAP } : { bottom: window.innerHeight - rect.top + LIST_GAP }),
          }}
        >
          {options.map((option, index) => {
            const selected = option.value === value;
            // 弹层位置变化也会让静止指针触发 pointerenter, 只有实际移动才能接管键盘高亮
            return (
              <div
                key={`${option.value}:${index}`}
                id={`${listId}-${index}`}
                role="option"
                aria-selected={selected}
                aria-disabled={option.disabled || undefined}
                data-value={option.value}
                data-index={index}
                data-active={index === active ? '' : undefined}
                onPointerMove={() => { if (!option.disabled) setActive(index); }}
                onPointerDown={(event) => event.preventDefault()}
                onClick={() => commit(index)}
                className="select-option"
              >
                {option.icon && <span className="flex-none text-fg-3">{option.icon}</span>}
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{option.label}</span>
                  {option.description && <span className="block truncate text-xs text-fg-3">{option.description}</span>}
                </span>
                <Check aria-hidden className={cn('h-4 w-4 flex-none text-accent transition-opacity', selected ? 'opacity-100' : 'opacity-0')} />
              </div>
            );
          })}
        </div>,
        document.body,
      )}
    </>
  );
}
