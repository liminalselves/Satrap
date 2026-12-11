import { memo, useId } from 'react';
import { Modal } from '@/components/ui/Modal';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NumericInput } from '@/components/kit/Field';
import { Select as KitSelect } from '@/components/kit/Select';

export interface FormField {
  key: string;
  label: string;
  type?: 'text' | 'password' | 'number' | 'textarea' | 'select' | 'checkbox' | 'checkbox-group' | 'custom';
  placeholder?: string;
  required?: boolean;
  disabled?: boolean;
  options?: { value: string; label: string; description?: string }[];
  rows?: number;
  // 数字字段的控件约束: min/max 为含上界, 排他上界由调用方的校验器负责
  min?: number;
  max?: number;
  step?: number | 'any';
  // custom 类型的渲染器: 接收当前值与写回回调
  render?: (value: unknown, onChange: (value: unknown) => void) => React.ReactNode;
}

export interface FormModalProps {
  open: boolean;
  onClose: () => void;
  title: string;
  fields: FormField[];
  values: Record<string, unknown>;
  onChange: (key: string, value: unknown) => void;
  onSubmit: () => void;
  submitText?: string;
  loading?: boolean;
  size?: 'sm' | 'md' | 'lg' | 'xl';
  // 默认保留浏览器原生校验 (必填与控件约束); 由应用校验器统一给提示的表单显式关闭
  noValidate?: boolean;
  statusContent?: React.ReactNode;
}

export const FormModal = memo(function FormModal({
  open,
  onClose,
  title,
  fields,
  values,
  onChange,
  onSubmit,
  submitText = '保存',
  loading = false,
  size = 'md',
  noValidate = false,
  statusContent,
}: FormModalProps) {
  const formId = useId();
  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    onSubmit();
  };

  const renderField = (field: FormField) => {
    const value = values[field.key];

    switch (field.type) {
      case 'custom':
        return field.render ? field.render(value, (next) => onChange(field.key, next)) : null;
      case 'textarea':
        return (
          <textarea
            id={`${formId}-${field.key}`}
            value={(value as string) || ''}
            onChange={(e) => onChange(field.key, e.target.value)}
            placeholder={field.placeholder}
            disabled={field.disabled}
            rows={field.rows || 4}
            className="glass-input w-full font-mono text-sm resize-none"
          />
        );
      case 'select':
        return (
          <KitSelect
            id={`${formId}-${field.key}`}
            value={(value as string) || ''}
            onChange={(value) => onChange(field.key, value)}
            disabled={field.disabled}
            className="field w-full"
          >
            {field.options?.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </KitSelect>
        );
      case 'number':
        return (
          <NumericInput
            id={`${formId}-${field.key}`}
            unstyled
            className="glass-input w-full"
            step={field.step ?? 'any'}
            min={field.min}
            max={field.max}
            value={(value as number | '' | null | undefined) ?? ''}
            allowEmpty
            onValueChange={(next) => onChange(field.key, next)}
            placeholder={field.placeholder}
            disabled={field.disabled}
          />
        );
      case 'checkbox':
        return (
          <label className="flex cursor-pointer items-center gap-3 rounded-sm bg-glass px-3 py-2">
            <input
              id={`${formId}-${field.key}`}
              type="checkbox"
              checked={Boolean(value)}
              onChange={(e) => onChange(field.key, e.target.checked)}
              disabled={field.disabled}
              className="h-4 w-4 accent-accent"
            />
            <span className="text-sm text-text-primary">{field.placeholder || '启用'}</span>
          </label>
        );
      case 'checkbox-group': {
        const selected = Array.isArray(value)
          ? value.filter((item): item is string => typeof item === 'string')
          : [];
        return (
          <div className="grid gap-2 sm:grid-cols-2">
            {field.options?.map((option) => (
              <label
                key={option.value}
                className="flex cursor-pointer items-center gap-3 rounded-sm bg-glass px-3 py-2"
              >
                <input
                  type="checkbox"
                  checked={selected.includes(option.value)}
                  onChange={(event) => onChange(
                    field.key,
                    event.target.checked
                      ? [...selected, option.value]
                      : selected.filter((item) => item !== option.value),
                  )}
                  disabled={field.disabled}
                  className="h-4 w-4 accent-accent"
                />
                <span className="text-sm text-text-primary">
                  <span className="block">{option.label}</span>
                  {option.description && <span className="block text-xs text-text-tertiary">{option.description}</span>}
                </span>
              </label>
            ))}
          </div>
        );
      }
      case 'password':
        return (
          <Input
            id={`${formId}-${field.key}`}
            type="password"
            value={(value as string) || ''}
            onChange={(e) => onChange(field.key, e.target.value)}
            placeholder={field.placeholder}
            disabled={field.disabled}
          />
        );
      default:
        return (
          <Input
            id={`${formId}-${field.key}`}
            type="text"
            value={(value as string) || ''}
            onChange={(e) => onChange(field.key, e.target.value)}
            placeholder={field.placeholder}
            disabled={field.disabled}
            required={field.required}
          />
        );
    }
  };

  return (
    <Modal open={open} onClose={() => { if (!loading) onClose(); }} title={title} size={size}>
      {/* 校验提示: 默认交给浏览器原生气泡, noValidate 的表单由调用方的校验器负责 */}
      <form onSubmit={handleSubmit} noValidate={noValidate} className="space-y-4">
        {fields.map((field) => (
          <div key={field.key}>
            <label htmlFor={field.type === 'checkbox-group' || field.type === 'custom' ? undefined : `${formId}-${field.key}`} className="block text-sm font-medium text-text-secondary mb-1">
              {field.label}
              {field.required && <span className="text-error ml-1">*</span>}
            </label>
            {renderField(field)}
          </div>
        ))}

        {statusContent}
        <div className="flex gap-3 pt-4">
          <Button type="submit" variant="primary" className="flex-1" disabled={loading}>
            {loading ? '处理中...' : submitText}
          </Button>
          <Button type="button" variant="default" onClick={onClose} disabled={loading}>
            取消
          </Button>
        </div>
      </form>
    </Modal>
  );
});
