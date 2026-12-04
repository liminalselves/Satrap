import type { EdictumPluginConfigField } from '@/api/types';
import { useId } from 'react';
import { AlertCircle, Link2Off, Lock, RotateCcw } from 'lucide-react';
import { cn } from '@/utils/cn';
import { Input, NumericInput, Textarea } from '@/components/kit';
import { Select as KitSelect } from '@/components/kit/Select';
import { effectiveValues, fieldVisible, groupFields, validTime } from './configFieldLayout';
import { buildDefaultObject, ListConfigField, LlmsConfigField } from './StructuredConfigFields';

export interface ConfigOption { value: string; label: string; scope?: string }
export type ModelOptions = Record<string, ConfigOption[]>;

interface Props {
  schema: Record<string, EdictumPluginConfigField>;
  values: Record<string, unknown>;
  inherited?: Record<string, unknown>;
  sources?: Record<string, string>;
  modelOptions?: ModelOptions;
  knowledgeBases?: ConfigOption[];
  modelState?: 'loading' | 'error' | 'ready';
  knowledgeState?: 'loading' | 'error' | 'ready';
  sessionMode?: boolean;
  namedMode?: boolean;
  disabled?: boolean;
  /** schema 为空时的提示文案 */
  emptyText?: string;
  /** 固定单列布局, 用于窄面板 */
  singleColumn?: boolean;
  /** 按字段覆盖来源文案; 提供时总是显示, 优先于 sessionMode/namedMode 的固定文案 */
  sourceText?: Record<string, string>;
  onChange: (key: string, value: unknown) => void;
  onReset?: (key: string) => void;
}

const MODEL_TYPES = ['llm', 'embed', 'rerank', 'asr', 'img'];
const KNOWLEDGE_TYPES = ['knowledge_base', 'knowledge_bases'];
const WIDE_TYPES = ['textarea', 'knowledge_bases', 'llms', 'object', 'list', 'text'];

function inheritedLabel(source?: string) {
  if (source === 'named') return '继承命名配置';
  if (source === 'global') return '继承全局配置';
  return '继承默认值';
}

export function PluginConfigFields({ schema, values, inherited = {}, sources = {}, modelOptions = {}, knowledgeBases = [], modelState = 'ready', knowledgeState = 'ready', sessionMode = false, namedMode = false, disabled = false, emptyText = '此插件没有可配置的参数', singleColumn = false, sourceText, onChange, onReset }: Props) {
  const prefix = useId();
  const allFields = Object.entries(schema);
  if (!allFields.length) {
    return <p className="rounded-xl border border-dashed border-line px-4 py-10 text-center text-[13px] text-fg-3">{emptyText}</p>;
  }
  // visible_when 只决定显示; 隐藏字段的显式值不清除, 后端仍会校验
  const effective = effectiveValues(schema, values, inherited);
  const sections = groupFields(allFields.filter(([, field]) => fieldVisible(field, effective)));
  const grouped = sections.some((section) => section.group);
  const renderGrid = (fields: Array<[string, EdictumPluginConfigField]>) => (
    <div className={cn('grid gap-x-5 gap-y-4', !singleColumn && 'sm:grid-cols-2')}>
      {fields.map(([key, field]) => {
        const fieldId = `${prefix}-${key}`;
        const fieldLabel = field.label || key;
        const overridden = Object.prototype.hasOwnProperty.call(values, key);
        const value = overridden ? values[key] : Object.prototype.hasOwnProperty.call(inherited, key) ? inherited[key] : field.default;
        const nullSelected = Boolean(field.nullable && value === null);
        const locked = disabled || (sessionMode && field.session_overridable === false);
        const modelField = MODEL_TYPES.includes(field.type);
        const knowledgeField = KNOWLEDGE_TYPES.includes(field.type);
        const optionState = modelField ? modelState : knowledgeField ? knowledgeState : 'ready';
        const optionLocked = locked || optionState !== 'ready';
        const stateLabel = optionState === 'loading' ? '正在读取选项…' : optionState === 'error' ? '选项读取失败' : '引用失效';
        const options: ConfigOption[] = modelField ? modelOptions[field.type] || [] : knowledgeField
          ? knowledgeBases.filter((item) => !field.scope || item.scope === field.scope)
          : (field.options || []).map((item) => ({ value: item, label: field.option_labels?.[item] || item }));
        const selections = Array.isArray(value) ? value.map(String) : value ? [String(value)] : [];
        const missing = selections.filter((item) => !options.some((option) => option.value === item));
        const wide = WIDE_TYPES.includes(field.type);
        const fallbackValue = () => field.type === 'number'
          ? (typeof field.default === 'number' ? field.default : field.minimum ?? 0)
          : field.type === 'object' && field.fields ? buildDefaultObject(field.fields)
            : ['knowledge_bases', 'llms', 'list'].includes(field.type) ? []
              : field.type === 'bool' ? false : field.default ?? '';

        const labelRow = (
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <label htmlFor={fieldId} className="flex flex-wrap items-center gap-1.5 text-[13px] font-medium text-fg-2">
                {fieldLabel}
                {field.required && <span className="text-red" aria-hidden>*</span>}
                {sessionMode && field.session_overridable === false && (
                  <span className="chip !h-[18px] !gap-1 !px-1.5 !text-[10.5px]"><Lock className="h-2.5 w-2.5" />不可覆盖</span>
                )}
              </label>
              {field.description && <p className="mt-0.5 text-[11.5px] leading-4 text-fg-3">{field.description}</p>}
            </div>
            <div className="flex flex-none flex-col items-end gap-1">
              {sourceText?.[key] ? (
                <span className={cn('whitespace-nowrap text-[11px]', overridden ? 'font-medium text-teal' : 'text-fg-4')}>{sourceText[key]}</span>
              ) : (sessionMode || namedMode) && (
                <span className={cn('whitespace-nowrap text-[11px]', overridden ? 'font-medium text-teal' : 'text-fg-4')}>
                  {overridden ? (namedMode ? '命名配置' : '会话自定义') : inheritedLabel(sources[key])}
                </span>
              )}
              {overridden && onReset && (
                <button type="button" disabled={locked} onClick={() => onReset(key)}
                  className="inline-flex items-center gap-1 text-[11px] font-medium text-teal transition hover:underline disabled:opacity-40">
                  <RotateCcw className="h-3 w-3" />恢复继承
                </button>
              )}
            </div>
          </div>
        );

        const nullableRow = field.nullable ? (
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11.5px] text-fg-3">
            <input
              type="checkbox"
              className="h-3.5 w-3.5 accent-[rgb(var(--rgb-teal))]"
              checked={value === null}
              disabled={locked}
              aria-label={`${fieldLabel} 使用空值`}
              onChange={(event) => onChange(key, event.target.checked ? null : fallbackValue())}
            />
            使用空值
          </label>
        ) : null;

        if (field.type === 'bool') {
          return (
            <div key={key} data-field={key} className="rounded-xl border border-line bg-glass px-3.5 py-3">
              <div className="flex items-center justify-between gap-4">
                {labelRow}
                <input
                  id={fieldId}
                  type="checkbox"
                  aria-label={fieldLabel}
                  className="h-4 w-4 flex-none accent-[rgb(var(--rgb-teal))]"
                  checked={Boolean(value)}
                  disabled={locked || nullSelected}
                  onChange={(event) => onChange(key, event.target.checked)}
                />
              </div>
              {nullableRow && <div className="mt-1.5">{nullableRow}</div>}
            </div>
          );
        }

        return (
          <div key={key} data-field={key} className={cn('space-y-1.5', wide && !singleColumn && 'sm:col-span-2')}>
            {labelRow}
            {nullableRow}
            {field.type === 'knowledge_bases' ? (
              <div className={cn('space-y-1 rounded-xl border border-line bg-glass p-2.5', nullSelected && 'opacity-50')}>
                {!options.length && (
                  <p className="px-1 py-2 text-[12.5px] text-fg-3">
                    {optionState === 'loading' ? '正在读取知识库选项…' : optionState === 'error' ? '知识库选项读取失败' : '没有可选择的知识库'}
                  </p>
                )}
                {[...options, ...missing.map((item) => ({ value: item, label: `${item} (${stateLabel})` }))].map((option) => (
                  <label key={option.value} className="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-[13px] text-fg-2 transition hover:bg-glass-hover">
                    <input
                      type="checkbox"
                      className="h-3.5 w-3.5 accent-[rgb(var(--rgb-teal))]"
                      disabled={optionLocked || nullSelected}
                      checked={selections.includes(option.value)}
                      onChange={(event) => onChange(key, event.target.checked ? [...selections, option.value] : selections.filter((selection) => selection !== option.value))}
                    />
                    <span className={cn('min-w-0 truncate', missing.includes(option.value) && 'text-orange')}>{option.label}</span>
                    {missing.includes(option.value) && <Link2Off className="ml-auto h-3 w-3 flex-none text-orange" />}
                  </label>
                ))}
              </div>
            ) : field.type === 'llms' ? (
              <LlmsConfigField
                options={modelOptions.llm || []}
                selections={selections}
                optionState={modelState}
                disabled={locked || nullSelected || modelState !== 'ready'}
                onChange={(next) => onChange(key, next)}
              />
            ) : field.type === 'object' && field.fields ? (
              <div className={cn('rounded-xl border border-line bg-glass p-3', nullSelected && 'opacity-50')}>
                <PluginConfigFields
                  schema={field.fields}
                  values={(typeof value === 'object' && value !== null && !Array.isArray(value) ? value : {}) as Record<string, unknown>}
                  modelOptions={modelOptions}
                  knowledgeBases={knowledgeBases}
                  modelState={modelState}
                  knowledgeState={knowledgeState}
                  disabled={locked || nullSelected}
                  singleColumn={singleColumn}
                  onChange={(subKey, subVal) => {
                    const currentObj = (typeof value === 'object' && value !== null && !Array.isArray(value)
                      ? value : buildDefaultObject(field.fields || {})) as Record<string, unknown>;
                    onChange(key, { ...currentObj, [subKey]: subVal });
                  }}
                />
              </div>
            ) : field.type === 'list' && field.item_schema ? (
              <ListConfigField
                field={field}
                items={Array.isArray(value) ? (value.filter((entry): entry is Record<string, unknown> => typeof entry === 'object' && entry !== null && !Array.isArray(entry))) : []}
                modelOptions={modelOptions}
                modelState={modelState}
                disabled={locked || nullSelected}
                onChange={(next) => onChange(key, next)}
                renderNestedForm={(nestedSchema, nestedValue, onUpdate) => (
                  <PluginConfigFields
                    schema={nestedSchema}
                    values={nestedValue}
                    modelOptions={modelOptions}
                    knowledgeBases={knowledgeBases}
                    modelState={modelState}
                    knowledgeState={knowledgeState}
                    disabled={locked || nullSelected}
                    singleColumn={singleColumn}
                    onChange={(subKey, subVal) => onUpdate({ ...nestedValue, [subKey]: subVal })}
                  />
                )}
              />
            ) : modelField || knowledgeField || field.type === 'select' ? (
              <>
                <KitSelect
                  id={fieldId}
                  aria-label={fieldLabel}
                  className={cn('field h-9 w-full', optionLocked && 'pointer-events-none opacity-55')}
                  disabled={optionLocked || nullSelected}
                  value={String(value ?? '')}
                  onChange={(value) => onChange(key, value)}
                >
                  <option value="">{optionState === 'loading' ? '正在读取选项…' : optionState === 'error' ? '选项读取失败' : field.required ? '请选择' : '不使用 / 未选择'}</option>
                  {missing.map((item) => <option key={item} value={item}>{item} ({stateLabel})</option>)}
                  {options.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
                </KitSelect>
                {optionState === 'loading' && <p className="text-[11.5px] text-fg-3">{stateLabel}</p>}
                {optionState === 'error' && <p role="alert" className="flex items-center gap-1 text-[11.5px] text-red"><AlertCircle className="h-3 w-3" />{stateLabel}</p>}
                {missing.length > 0 && optionState === 'ready' && <p className="flex items-center gap-1 text-[11.5px] text-orange"><Link2Off className="h-3 w-3" />{missing.join('、')} 引用已失效，请重新选择</p>}
              </>
            ) : field.type === 'textarea' ? (
              <Textarea
                id={fieldId}
                aria-label={fieldLabel}
                rows={4}
                className="font-mono text-[12.5px]"
                disabled={locked || nullSelected}
                value={String(value ?? '')}
                onChange={(event) => onChange(key, event.target.value)}
              />
            ) : field.type === 'time' ? (
              <>
                <Input
                  id={fieldId}
                  aria-label={fieldLabel}
                  type="text"
                  inputMode="numeric"
                  placeholder="HH:MM"
                  maxLength={5}
                  className="num"
                  aria-invalid={value !== '' && value !== null && !validTime(value)}
                  disabled={locked || nullSelected}
                  value={String(value ?? '')}
                  onChange={(event) => onChange(key, event.target.value)}
                />
                {value !== '' && value !== null && value !== undefined && !validTime(value) && (
                  <p role="alert" className="flex items-center gap-1 text-[11.5px] text-red"><AlertCircle className="h-3 w-3" />时间格式应为 HH:MM, 范围 00:00–24:00</p>
                )}
              </>
            ) : field.type === 'number' ? (
              <NumericInput
                id={fieldId}
                aria-label={fieldLabel}
                min={field.minimum ?? undefined}
                max={field.maximum ?? undefined}
                step={field.integer ? 1 : 'any'}
                disabled={locked || nullSelected}
                value={typeof value === 'number' ? value : ''}
                onValueChange={(next) => {
                  if (next !== undefined) onChange(key, next);
                }}
                onEmptyBlur={() => {
                  if (overridden && onReset) onReset(key);
                  else if (field.nullable) onChange(key, null);
                  else if (!field.required && field.default === undefined) onChange(key, undefined);
                }}
              />
            ) : (
              <Input
                id={fieldId}
                aria-label={fieldLabel}
                type="text"
                disabled={locked || nullSelected}
                value={String(value ?? '')}
                onChange={(event) => onChange(key, event.target.value)}
              />
            )}
            {sessionMode && field.session_overridable === false && <p className="text-[11px] text-fg-4">此参数不允许会话覆盖</p>}
            {field.type === 'number' && (field.minimum !== undefined || field.maximum !== undefined) && (
              <p className="num text-[11px] text-fg-4">范围 {field.minimum ?? '—'} – {field.maximum ?? '—'}{field.integer ? ' · 整数' : ''}</p>
            )}
          </div>
        );
      })}
    </div>
  );
  if (!grouped) return renderGrid(sections[0]?.fields ?? []);
  return (
    <div className="space-y-5">
      {sections.map((section) => (
        <section key={section.group || '_'} aria-label={section.group || '基本'} className="space-y-3">
          {section.group && (
            <h4 className="text-[11.5px] font-semibold uppercase tracking-wide text-fg-3">{section.group}</h4>
          )}
          {renderGrid(section.fields)}
        </section>
      ))}
    </div>
  );
}
