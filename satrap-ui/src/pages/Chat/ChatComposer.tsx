import {
  forwardRef,
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
} from 'react';
import { ArrowUp, ChevronDown, Cpu, GitBranch, Paperclip, Send, Square } from 'lucide-react';
import type { PluginFrontendPluginItem } from '@/api/types';
import { PluginFrontendSlot } from '@/components/common/PluginFrontendSlot';
import { useScrollEdges } from '@/hooks/useScrollEdges';
import { cn } from '@/utils/cn';
import { isImeComposing } from '@/utils/overlayStack';
import { ThinkDial } from './ThinkDial';

export interface ChatComposerHandle {
  setText: (text: string) => void;
  clear: () => void;
  focus: () => void;
}

export const ChatComposer = memo(forwardRef<ChatComposerHandle, {
  accept: string;
  onFileSelect: (event: ChangeEvent<HTMLInputElement>) => void;
  hasPendingUserInput: boolean;
  attachmentDisabled: boolean;
  attachmentTitle: string;
  pendingAttachmentsCount: number;
  think: string;
  thinkingOptions: { value: string; label: string }[];
  onThinkChange: (value: string) => void;
  modelName: string;
  chatBarItems: PluginFrontendPluginItem[];
  onPluginAction: (pluginName: string, action: string, params: Record<string, unknown>) => Promise<void>;
  optionsOpen: boolean;
  onToggleOptions: () => void;
  generating: boolean;
  modelReady: boolean;
  steerable?: boolean;
  onSteer?: (rawContent: string) => void | Promise<void>;
  canUseWorktree?: boolean;
  workspaceMode?: 'shared' | 'worktree';
  onWorkspaceModeChange?: (mode: 'shared' | 'worktree') => void;
  onSend: (rawContent: string) => void | Promise<void>;
  onStop: () => void;
}>(function ChatComposer({
  accept,
  onFileSelect,
  hasPendingUserInput,
  attachmentDisabled,
  attachmentTitle,
  pendingAttachmentsCount,
  think,
  thinkingOptions,
  onThinkChange,
  modelName,
  chatBarItems,
  onPluginAction,
  optionsOpen,
  onToggleOptions,
  generating,
  modelReady,
  steerable = false,
  onSteer,
  canUseWorktree = false,
  workspaceMode = 'shared',
  onWorkspaceModeChange,
  onSend,
  onStop,
}, ref) {
  const [input, setInput] = useState('');
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  useScrollEdges(textareaRef, [input]);

  useImperativeHandle(ref, () => ({
    setText: (text: string) => setInput(text),
    clear: () => setInput(''),
    focus: () => textareaRef.current?.focus(),
  }), []);

  // 自动调整输入框高度
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [input]);

  // 键盘发送: Enter 发送 (或生成中提交补充指令), Shift+Enter 换行 (中文 IME 组合输入态下回车不误发送)
  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (isImeComposing(e)) return;
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        if (hasPendingUserInput) return;
        if (generating) {
          if (steerable && onSteer && input.trim()) void onSteer(input);
        } else {
          void onSend(input);
        }
      }
    },
    [hasPendingUserInput, generating, steerable, onSteer, onSend, input],
  );

  const canSend = input.trim().length > 0 || pendingAttachmentsCount > 0;
  const canSteer = generating && steerable && Boolean(onSteer) && input.trim().length > 0 && !hasPendingUserInput;

  return (
    <div className="chat-float-composer relative rounded-[22px] p-2 transition-shadow duration-300 focus-within:!shadow-[var(--shadow-2),0_0_0_4px_rgb(var(--rgb-accent)/0.12)]">
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={accept}
        onChange={onFileSelect}
        className="hidden"
      />
      <textarea
        ref={textareaRef}
        value={input}
        onChange={(e) => setInput(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={hasPendingUserInput
          ? '请先回答上方的工具问题'
          : generating
            ? (steerable ? '生成中 · 输入补充指令, Enter 追加到下一模型请求' : '正在生成回复, 请稍候或点击停止…')
            : '输入消息, Enter 发送, Shift+Enter 换行'}
        disabled={hasPendingUserInput || (generating && !steerable)}
        rows={1}
        className="scroll fade-edges fade-edges-sm block max-h-[200px] w-full resize-none bg-transparent px-3 pb-1 pt-2.5 text-[14.5px] leading-7 text-fg outline-none placeholder:text-fg-4 disabled:opacity-50"
      />
      <div className="flex flex-wrap items-center gap-1.5 px-1 pt-1">
        <button
          type="button"
          title={attachmentTitle}
          aria-label="附件"
          disabled={attachmentDisabled}
          onClick={() => fileInputRef.current?.click()}
          className="ctl ctl-ghost ctl-icon ctl-sm"
        >
          <Paperclip className="h-4 w-4" />
        </button>
        <ThinkDial
          value={think}
          options={thinkingOptions}
          disabled={hasPendingUserInput}
          onChange={onThinkChange}
        />
        <span className="chip tint-accent hidden max-w-[160px] items-center gap-1.5 sm:inline-flex">
          <Cpu className="h-3 w-3 shrink-0" />
          <span className="truncate">{modelName}</span>
        </span>
        {canUseWorktree && onWorkspaceModeChange && !generating && (
          <button
            type="button"
            title={workspaceMode === 'worktree' ? '本轮将在独立 Git Worktree 中执行 (点击切回项目工作区)' : '本轮将直接在项目共享工作区执行 (点击切换为独立 Git Worktree)'}
            aria-pressed={workspaceMode === 'worktree'}
            onClick={() => onWorkspaceModeChange(workspaceMode === 'worktree' ? 'shared' : 'worktree')}
            className={cn(
              'chip inline-flex cursor-pointer items-center gap-1 transition-colors',
              workspaceMode === 'worktree'
                ? 'border-[rgb(var(--rgb-teal)/0.45)] bg-[rgb(var(--rgb-teal)/0.14)] text-teal'
                : 'text-fg-2 hover:bg-glass-hover',
            )}
          >
            <GitBranch className="h-3 w-3 shrink-0" />
            <span>{workspaceMode === 'worktree' ? '独立 Worktree' : '项目工作区'}</span>
          </button>
        )}
        <PluginFrontendSlot
          items={chatBarItems}
          displayFilter="inline"
          compact
          onInvokeAction={onPluginAction}
        />
        <div className="ml-auto flex items-center gap-1.5">
          <button
            type="button"
            onClick={onToggleOptions}
            className={cn('ctl ctl-ghost ctl-icon ctl-sm', optionsOpen && 'text-accent')}
            title={optionsOpen ? '收起选项' : '展开选项'}
            aria-label={optionsOpen ? '收起选项' : '展开选项'}
            disabled={hasPendingUserInput}
          >
            <ChevronDown className={cn('h-4 w-4 transition-transform duration-300', optionsOpen && 'rotate-180')} />
          </button>
          {generating ? (
            <div className="flex items-center gap-1.5">
              {steerable && onSteer && (
                <button
                  type="button"
                  title="补充指令"
                  aria-label="补充指令"
                  disabled={!canSteer}
                  onClick={() => void onSteer(input)}
                  className={cn(
                    'grid h-9 w-9 place-items-center rounded-full transition-all duration-300',
                    canSteer
                      ? 'bg-[rgb(var(--rgb-accent))] text-white shadow-[0_6px_20px_-4px_rgb(var(--rgb-accent)/0.8)] hover:scale-105 active:scale-95'
                      : 'bg-glass-hover text-fg-4 opacity-50',
                  )}
                >
                  <Send className="h-3.5 w-3.5" />
                </button>
              )}
              <button
                type="button"
                title="停止生成"
                aria-label="停止生成"
                onClick={onStop}
                className="grid h-9 w-9 place-items-center rounded-full border border-[var(--glass-border-strong)] bg-glass-hover text-fg transition hover:scale-105 active:scale-95"
              >
                <Square className="h-3.5 w-3.5 fill-current" />
              </button>
            </div>
          ) : (
            <button
              type="button"
              title="发送"
              aria-label="发送"
              onClick={() => void onSend(input)}
              disabled={!modelReady || !canSend}
              className={cn(
                'grid h-9 w-9 place-items-center rounded-full transition-all duration-300 [transition-timing-function:var(--ease-spring)]',
                canSend
                  ? 'bg-[rgb(var(--rgb-accent))] text-white shadow-[0_6px_20px_-4px_rgb(var(--rgb-accent)/0.8)] hover:scale-110 active:scale-95'
                  : 'bg-glass-hover text-fg-4',
                (!modelReady || !canSend) && 'opacity-50',
              )}
            >
              <ArrowUp className="h-4 w-4" strokeWidth={2.5} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}));
