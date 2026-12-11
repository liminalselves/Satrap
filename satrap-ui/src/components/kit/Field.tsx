import { cloneElement, useId, useState, type InputHTMLAttributes, type ReactElement, type ReactNode, type TextareaHTMLAttributes, forwardRef } from 'react';
import { AlertCircle } from 'lucide-react';
import { cn } from '@/utils/cn';

/** 统一的表单字段: 标签 / 说明 / 错误 / 必填, 自动关联 aria */
export function Field({ label, hint, error, required, children, className, inline }: {
  label: ReactNode; hint?: ReactNode; error?: string; required?: boolean;
  children: ReactElement; className?: string; inline?: boolean;
}) {
  const id = useId();
  const hintId = `${id}-hint`;
  const errId = `${id}-err`;
  const control = cloneElement(children, {
    id,
    'aria-invalid': error ? true : undefined,
    'aria-describedby': [hint && hintId, error && errId].filter(Boolean).join(' ') || undefined,
    'aria-required': required || undefined,
  });

  if (inline) {
    return (
      <div className={cn('flex items-center justify-between gap-6 py-3', className)}>
        <div className="min-w-0">
          <label htmlFor={id} className="text-sm font-medium text-fg">{label}</label>
          {hint && <p id={hintId} className="mt-0.5 text-[13px] text-fg-3">{hint}</p>}
        </div>
        <div className="flex-none">{control}</div>
      </div>
    );
  }

  return (
    <div className={cn('space-y-1.5', className)}>
      {/* 星号放在 label 之外, 可访问名称与标签文字完全一致 */}
      <div className="flex items-center gap-1 text-[13px] font-medium text-fg-2">
        <label htmlFor={id}>{label}</label>
        {required && <span className="text-red" aria-hidden>*</span>}
      </div>
      {control}
      {error ? (
        <p id={errId} className="flex items-center gap-1.5 text-xs text-red animate-pop"><AlertCircle className="h-3.5 w-3.5" />{error}</p>
      ) : hint ? (
        <p id={hintId} className="text-xs text-fg-3">{hint}</p>
      ) : null}
    </div>
  );
}

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement> & { leading?: ReactNode; trailing?: ReactNode }>(
  function Input({ className, leading, trailing, ...props }, ref) {
    if (!leading && !trailing) return <input ref={ref} className={cn('field', className)} {...props} />;
    return (
      <div className="relative">
        {leading && <span className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-fg-3">{leading}</span>}
        <input ref={ref} className={cn('field', leading && 'pl-9', trailing && 'pr-10', className)} {...props} />
        {trailing && <span className="absolute right-2 top-1/2 -translate-y-1/2">{trailing}</span>}
      </div>
    );
  },
);

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement>>(
  function Textarea({ className, ...props }, ref) {
    return <textarea ref={ref} className={cn('field', className)} {...props} />;
  },
);

export interface NumericInputProps extends Omit<InputHTMLAttributes<HTMLInputElement>, 'type' | 'value' | 'onChange'> {
  value: number | '' | null | undefined;
  /** 输入有效数字时触发; allowEmpty=true 时清空会传入 undefined */
  onValueChange: (value: number | undefined) => void;
  /** 允许空值即时上报 (可选字段); false 时清空仅保留本地输入态, 失焦再恢复或调用 onEmptyBlur */
  allowEmpty?: boolean;
  /** allowEmpty=false 且失焦时内容仍为空时触发 (如恢复继承或置空) */
  onEmptyBlur?: () => void;
  /** 为 true 时不附带默认 .field 类名, 供使用 .glass-input 等样式的表单复用 */
  unstyled?: boolean;
  leading?: ReactNode;
  trailing?: ReactNode;
}

function normalizeNumericValue(value: number | '' | null | undefined): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

/**
 * 受控数字输入框: 编辑期间保留原始文本草稿, 避免键入 0.05 / - / 退格清空时被 React 强行改写或弹回旧值;
 * 当外部 value 变化 (如撤销/重置/切换对象) 时立即同步外部值。
 */
export const NumericInput = forwardRef<HTMLInputElement, NumericInputProps>(
  function NumericInput({ value, onValueChange, allowEmpty = false, onEmptyBlur, unstyled = false, onBlur, leading, trailing, ...props }, ref) {
    const normalized = normalizeNumericValue(value);
    const [prevProp, setPrevProp] = useState<number | undefined>(normalized);
    const [edit, setEdit] = useState<{ text: string; committed: number | undefined; badInput: boolean } | null>(null);

    if (!Object.is(normalized, prevProp)) {
      setPrevProp(normalized);
      if (edit && !Object.is(normalized, edit.committed)) {
        setEdit(null);
      }
    }

    const displayValue = edit !== null ? edit.text : (normalized === undefined ? '' : String(normalized));

    const handleChange: InputHTMLAttributes<HTMLInputElement>['onChange'] = (event) => {
      const raw = event.target.value;
      const badInput = Boolean(event.target.validity?.badInput);
      if (badInput) {
        // 用户正在键入 "-" / "1." 等未完成数字: 保持 input.value 为 "" 避免 React 抹掉浏览器中的未完成文本
        setEdit({ text: '', committed: normalized, badInput: true });
        return;
      }
      if (raw === '') {
        if (allowEmpty) {
          setEdit({ text: '', committed: undefined, badInput: false });
          onValueChange(undefined);
        } else {
          setEdit({ text: '', committed: normalized, badInput: false });
        }
        return;
      }
      const parsed = Number(raw);
      if (Number.isFinite(parsed)) {
        setEdit({ text: raw, committed: parsed, badInput: false });
        onValueChange(parsed);
      } else {
        setEdit({ text: raw, committed: normalized, badInput: false });
      }
    };

    const handleBlur: InputHTMLAttributes<HTMLInputElement>['onBlur'] = (event) => {
      const currentEdit = edit;
      if (currentEdit?.badInput) {
        event.currentTarget.value = '';
      }
      setEdit(null);
      if (currentEdit && currentEdit.text === '' && !currentEdit.badInput && !allowEmpty) {
        onEmptyBlur?.();
      }
      onBlur?.(event);
    };

    if (unstyled) {
      return <input ref={ref} type="number" {...props} value={displayValue} onChange={handleChange} onBlur={handleBlur} />;
    }

    return (
      <Input
        ref={ref}
        type="number"
        leading={leading}
        trailing={trailing}
        {...props}
        value={displayValue}
        onChange={handleChange}
        onBlur={handleBlur}
      />
    );
  },
);
