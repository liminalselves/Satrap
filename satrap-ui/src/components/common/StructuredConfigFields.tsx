import { useState, type ReactNode } from 'react';
import { ChevronDown, Link2Off, Plus, RefreshCw, Trash2 } from 'lucide-react';
import type { EdictumPluginConfigField } from '@/api/types';
import { Badge, Button, Collapse, Input, NumericInput } from '@/components/kit';
import { Select as KitSelect } from '@/components/kit/Select';
import { cn } from '@/utils/cn';
import { effectiveValues, fieldVisible } from './configFieldLayout';
import type { ConfigOption, ModelOptions } from './PluginConfigFields';

export function buildDefaultObject(schema: Record<string, EdictumPluginConfigField>): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(schema)) {
    if (field.default !== undefined && field.default !== null) {
      result[key] = structuredClone(field.default);
    } else if (field.nullable) {
      result[key] = null;
    } else if (field.type === 'object' && field.fields) {
      result[key] = buildDefaultObject(field.fields);
    } else if (field.type === 'list' || field.type === 'llms' || field.type === 'knowledge_bases') {
      result[key] = [];
    } else if (field.type === 'bool') {
      result[key] = false;
    } else if (field.type === 'number') {
      result[key] = field.minimum ?? 0;
    } else {
      result[key] = '';
    }
  }
  return result;
}

function interpolateItemLabel(template: string | undefined, item: Record<string, unknown>, index: number): string {
  if (!template) return `#${index + 1}`;
  const rendered = template.replace(/\{([a-zA-Z0-9_]+)\}/g, (_, key: string) => {
    const value = item[key];
    return value === undefined || value === null ? '' : String(value);
  }).trim();
  return rendered || `#${index + 1}`;
}

export function LlmsConfigField({
  options,
  selections,
  optionState,
  disabled,
  onChange,
}: {
  options: ConfigOption[];
  selections: string[];
  optionState: 'loading' | 'error' | 'ready';
  disabled: boolean;
  onChange: (next: string[]) => void;
}) {
  const missing = selections.filter((item) => !options.some((opt) => opt.value === item));
  const stateLabel = optionState === 'loading' ? '正在读取选项…' : optionState === 'error' ? '选项读取失败' : '引用失效';
  return (
    <div className="space-y-1 rounded-xl border border-line bg-glass p-2.5">
      {!options.length && (
        <p className="px-1 py-2 text-[12.5px] text-fg-3">
          {optionState === 'loading' ? '正在读取模型选项…' : optionState === 'error' ? '模型选项读取失败' : '没有可选择的模型'}
        </p>
      )}
      {[...options, ...missing.map((item) => ({ value: item, label: `${item} (${stateLabel})` }))].map((option) => (
        <label key={option.value} className="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-[13px] text-fg-2 transition hover:bg-glass-hover">
          <input
            type="checkbox"
            className="h-3.5 w-3.5 accent-[rgb(var(--rgb-teal))]"
            disabled={disabled}
            checked={selections.includes(option.value)}
            onChange={(event) => onChange(event.target.checked ? [...selections, option.value] : selections.filter((s) => s !== option.value))}
          />
          <span className={cn('min-w-0 truncate', missing.includes(option.value) && 'text-orange')}>{option.label}</span>
          {missing.includes(option.value) && <Link2Off className="ml-auto h-3 w-3 flex-none text-orange" />}
        </label>
      ))}
    </div>
  );
}

export function ListConfigField({
  field,
  items,
  modelOptions,
  modelState,
  disabled,
  onChange,
  renderNestedForm,
}: {
  field: EdictumPluginConfigField;
  items: Record<string, unknown>[];
  modelOptions: ModelOptions;
  modelState: 'loading' | 'error' | 'ready';
  disabled: boolean;
  onChange: (next: Record<string, unknown>[]) => void;
  renderNestedForm: (
    schema: Record<string, EdictumPluginConfigField>,
    value: Record<string, unknown>,
    onUpdate: (next: Record<string, unknown>) => void,
  ) => ReactNode;
}) {
  const itemSchema = field.item_schema || {};
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const maxItems = field.max_items ?? 100;
  const canAdd = !disabled && items.length < maxItems;
  const canRemove = !disabled && (field.min_items == null || items.length > field.min_items);

  const uniqueCounts = new Map<string, number>();
  if (field.unique_by) {
    for (const item of items) {
      const val = item[field.unique_by];
      if (val !== undefined && val !== null && val !== '') {
        const key = String(val);
        uniqueCounts.set(key, (uniqueCounts.get(key) ?? 0) + 1);
      }
    }
  }

  const syncOptions = field.sync_from ? (modelOptions[field.sync_from] || []) : [];
  const syncTargetKey = field.unique_by || (Object.entries(itemSchema).find(([, f]) => f.type === field.sync_from)?.[0] ?? '');

  const handleAdd = () => {
    if (!canAdd) return;
    const nextIdx = items.length;
    onChange([...items, buildDefaultObject(itemSchema)]);
    setExpanded((prev) => ({ ...prev, [nextIdx]: true }));
  };

  const handleSync = () => {
    if (!field.sync_from || !syncTargetKey || disabled) return;
    const existing = new Set(items.map((item) => String(item[syncTargetKey] ?? '')).filter(Boolean));
    const additions: Record<string, unknown>[] = [];
    for (const opt of syncOptions) {
      if (existing.has(opt.value) || items.length + additions.length >= maxItems) continue;
      const entry = buildDefaultObject(itemSchema);
      entry[syncTargetKey] = opt.value;
      additions.push(entry);
    }
    if (additions.length) onChange([...items, ...additions]);
  };

  const updateRow = (index: number, nextRow: Record<string, unknown>) => {
    const next = items.map((item, idx) => (idx === index ? nextRow : item));
    onChange(next);
  };

  const removeRow = (index: number) => {
    if (!canRemove) return;
    onChange(items.filter((_, idx) => idx !== index));
  };

  const toolbar = (
    <div className="flex flex-wrap items-center gap-2">
      <Button size="sm" icon={<Plus className="h-3.5 w-3.5" />} disabled={!canAdd} onClick={handleAdd}>
        添加一项
      </Button>
      {field.sync_from && syncTargetKey && (
        <Button
          size="sm"
          icon={<RefreshCw className="h-3.5 w-3.5" />}
          disabled={disabled || modelState !== 'ready' || items.length >= maxItems}
          onClick={handleSync}
        >
          从模型列表同步
        </Button>
      )}
      <span className="num ml-auto text-[11px] text-fg-4">
        {items.length}{field.max_items ? ` / ${field.max_items}` : ''} 项
      </span>
    </div>
  );

  if (field.display === 'table') {
    const cols = Object.entries(itemSchema);
    return (
      <div className="space-y-2 rounded-xl border border-line bg-glass p-3">
        {items.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[420px] border-collapse text-left text-[12.5px]">
              <thead>
                <tr className="border-b border-line text-[11px] text-fg-3">
                  {cols.map(([colKey, colField]) => (
                    <th key={colKey} className="px-2 py-1.5 font-medium">{colField.label || colKey}</th>
                  ))}
                  <th className="w-10 px-1 py-1.5" />
                </tr>
              </thead>
              <tbody>
                {items.map((row, rowIndex) => {
                  const rowEffective = effectiveValues(itemSchema, row, {});
                  const dupKey = field.unique_by ? String(row[field.unique_by] ?? '') : '';
                  const isDup = Boolean(dupKey && (uniqueCounts.get(dupKey) ?? 0) > 1);
                  return (
                    <tr key={rowIndex} className={cn('border-b border-line/60 last:border-b-0', isDup && 'bg-[rgb(var(--rgb-red)/0.08)]')}>
                      {cols.map(([colKey, colField]) => {
                        const visible = fieldVisible(colField, rowEffective);
                        const val = row[colKey] ?? colField.default;
                        if (!visible) {
                          return <td key={colKey} className="px-2 py-1.5 text-fg-4">—</td>;
                        }
                        if (colField.type === 'select') {
                          return (
                            <td key={colKey} className="px-1.5 py-1.5">
                              <KitSelect
                                className="field h-8 w-full text-[12px]"
                                disabled={disabled}
                                value={String(val ?? '')}
                                onChange={(nextVal) => updateRow(rowIndex, { ...row, [colKey]: nextVal })}
                              >
                                {(colField.options || []).map((opt) => (
                                  <option key={opt} value={opt}>{colField.option_labels?.[opt] || opt}</option>
                                ))}
                              </KitSelect>
                            </td>
                          );
                        }
                        if (colField.type === 'number') {
                          return (
                            <td key={colKey} className="px-1.5 py-1.5">
                              <NumericInput
                                className="h-8 text-[12px]"
                                min={colField.minimum ?? undefined}
                                max={colField.maximum ?? undefined}
                                step={colField.integer ? 1 : 'any'}
                                disabled={disabled}
                                value={typeof val === 'number' ? val : ''}
                                onValueChange={(nextVal) => {
                                  if (nextVal !== undefined) updateRow(rowIndex, { ...row, [colKey]: nextVal });
                                }}
                              />
                            </td>
                          );
                        }
                        if (colField.type === 'bool') {
                          return (
                            <td key={colKey} className="px-2 py-1.5 text-center">
                              <input
                                type="checkbox"
                                className="h-4 w-4 accent-[rgb(var(--rgb-teal))]"
                                disabled={disabled}
                                checked={Boolean(val)}
                                onChange={(e) => updateRow(rowIndex, { ...row, [colKey]: e.target.checked })}
                              />
                            </td>
                          );
                        }
                        return (
                          <td key={colKey} className="px-1.5 py-1.5">
                            <Input
                              className="h-8 text-[12px]"
                              disabled={disabled}
                              value={String(val ?? '')}
                              onChange={(e) => updateRow(rowIndex, { ...row, [colKey]: e.target.value })}
                            />
                          </td>
                        );
                      })}
                      <td className="px-1 py-1.5 text-right">
                        <button
                          type="button"
                          disabled={!canRemove}
                          onClick={() => removeRow(rowIndex)}
                          title="删除"
                          aria-label={`删除第 ${rowIndex + 1} 项`}
                          className="ctl ctl-ghost ctl-icon ctl-sm text-fg-3 hover:text-red disabled:opacity-40"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="py-3 text-center text-[12px] text-fg-3">暂无配置项，点击下方按钮添加</p>
        )}
        {toolbar}
      </div>
    );
  }

  return (
    <div className="space-y-2.5">
      {items.length === 0 && (
        <div className="rounded-xl border border-dashed border-line px-4 py-4 text-center text-[12px] text-fg-3">
          暂无配置项
        </div>
      )}
      {items.map((item, idx) => {
        const isOpen = expanded[idx] ?? items.length <= 2;
        const dupKey = field.unique_by ? String(item[field.unique_by] ?? '') : '';
        const isDup = Boolean(dupKey && (uniqueCounts.get(dupKey) ?? 0) > 1);
        const title = interpolateItemLabel(field.item_label, item, idx);
        return (
          <div key={idx} className={cn('rounded-xl border border-line bg-glass', isDup && 'border-[rgb(var(--rgb-red)/0.45)]')}>
            <div className="flex items-center gap-2 px-3 py-2">
              <button
                type="button"
                aria-expanded={isOpen}
                onClick={() => setExpanded((prev) => ({ ...prev, [idx]: !isOpen }))}
                className="flex min-w-0 flex-1 items-center gap-2 text-left text-[13px] font-medium text-fg"
              >
                <ChevronDown className={cn('h-4 w-4 flex-none text-fg-3 transition-transform duration-200', !isOpen && '-rotate-90')} />
                <span className="truncate">{title}</span>
              </button>
              {isDup && <Badge tone="red">重复值</Badge>}
              <button
                type="button"
                disabled={!canRemove}
                onClick={() => removeRow(idx)}
                title="删除"
                aria-label={`删除 ${title}`}
                className="ctl ctl-ghost ctl-icon ctl-sm text-fg-3 hover:text-red disabled:opacity-40"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
            <Collapse open={isOpen}>
              <div className="border-t border-line/70 p-3">
                {renderNestedForm(itemSchema, item, (nextItem) => updateRow(idx, nextItem))}
              </div>
            </Collapse>
          </div>
        );
      })}
      {toolbar}
    </div>
  );
}
