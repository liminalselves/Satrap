import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowLeft,
  Bot,
  CheckCircle2,
  ChevronDown,
  Clock,
  GitBranch,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Terminal,
  Wrench,
  XCircle,
} from 'lucide-react';
import {
  chatApi,
  type ShellJobSummaryItem,
  type SubagentDetailResponse,
  type SubagentSummaryItem,
} from '@/api/chat';
import { Badge, type Tone } from '@/components/kit/Badge';
import { Collapse } from '@/components/kit/Collapse';
import { cn } from '@/utils/cn';

type ListFilter = 'all' | 'active' | 'attention' | 'shell';
type DetailTab = 'overview' | 'steps' | 'context';

const STATUS_META: Record<string, { label: string; tone: Tone }> = {
  queued: { label: '排队中', tone: 'neutral' },
  running: { label: '运行中', tone: 'accent' },
  cancelling: { label: '取消中', tone: 'orange' },
  needs_attention: { label: '待确认', tone: 'orange' },
  interrupted: { label: '已暂停', tone: 'orange' },
  completed: { label: '已完成', tone: 'teal' },
  failed: { label: '失败', tone: 'red' },
  cancelled: { label: '已取消', tone: 'neutral' },
  timed_out: { label: '已超时', tone: 'red' },
  starting: { label: '启动中', tone: 'neutral' },
  exited: { label: '已退出', tone: 'teal' },
};

const ACTIVE_STATUSES = new Set(['queued', 'running', 'cancelling', 'starting']);

function statusBadge(status: string): { label: string; tone: Tone } {
  return STATUS_META[status] ?? { label: status || '未知', tone: 'neutral' };
}

function statusPriority(status: string): number {
  if (status === 'needs_attention') return 0;
  if (status === 'running') return 1;
  if (status === 'queued') return 2;
  if (status === 'cancelling') return 3;
  if (status === 'interrupted') return 4;
  return 5;
}

export interface ChatSubagentsPanelProps {
  conversationId: string;
  agents: SubagentSummaryItem[];
  shellJobs: ShellJobSummaryItem[];
  loading: boolean;
  selectedAgentId: string | null;
  onSelectAgent: (agentId: string | null) => void;
  onRefresh: () => Promise<void> | void;
  onPauseAgent: (agentId: string) => Promise<void>;
  onManageRun: (
    runId: string,
    action: 'resume' | 'authorize_retry',
    opts?: { stepId?: string; agentId?: string },
  ) => Promise<void>;
}

/** 聊天右侧子代理与后台 Shell 检查与控制面板 */
export function ChatSubagentsPanel({
  conversationId,
  agents,
  shellJobs,
  loading,
  selectedAgentId,
  onSelectAgent,
  onRefresh,
  onPauseAgent,
  onManageRun,
}: ChatSubagentsPanelProps) {
  const [filter, setFilter] = useState<ListFilter>('all');
  const [detailTab, setDetailTab] = useState<DetailTab>('overview');
  const [selectedRunId, setSelectedRunId] = useState<string>('');
  const [detail, setDetail] = useState<SubagentDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [expandedShellId, setExpandedShellId] = useState<string | null>(null);
  const [expandedStepIds, setExpandedStepIds] = useState<Record<string, boolean>>({});

  const selectedSummary = useMemo(
    () => (selectedAgentId ? agents.find((a) => a.agent_id === selectedAgentId) ?? null : null),
    [agents, selectedAgentId],
  );

  const loadDetail = useCallback(async (agentId: string, runId?: string) => {
    if (!conversationId || conversationId === '__draft__') return;
    setDetailLoading(true);
    setDetailError('');
    try {
      const res = await chatApi.getSubagentDetail(conversationId, agentId, runId || undefined);
      setDetail(res);
    } catch (error) {
      setDetailError(error instanceof Error ? error.message : '读取子代理详情失败');
    } finally {
      setDetailLoading(false);
    }
  }, [conversationId]);

  useEffect(() => {
    setSelectedRunId('');
    setDetailTab('overview');
    setExpandedStepIds({});
  }, [selectedAgentId]);

  useEffect(() => {
    if (!selectedAgentId) {
      setDetail(null);
      return;
    }
    void loadDetail(selectedAgentId, selectedRunId || undefined);
  }, [
    selectedAgentId,
    selectedRunId,
    selectedSummary?.status,
    selectedSummary?.step_count,
    selectedSummary?.run_id,
    loadDetail,
  ]);

  const sortedAgents = useMemo(
    () =>
      [...agents].sort((left, right) => {
        const diff = statusPriority(left.status) - statusPriority(right.status);
        if (diff !== 0) return diff;
        return (right.updated_at || 0) - (left.updated_at || 0);
      }),
    [agents],
  );

  const filteredAgents = useMemo(() => {
    if (filter === 'shell') return [];
    if (filter === 'active') return sortedAgents.filter((a) => ACTIVE_STATUSES.has(a.status));
    if (filter === 'attention') {
      return sortedAgents.filter(
        (a) => a.status === 'needs_attention' || a.status === 'interrupted' || a.status === 'failed',
      );
    }
    return sortedAgents;
  }, [filter, sortedAgents]);

  const showShellJobs = filter === 'all' || filter === 'shell';

  const handlePause = async (agentId: string) => {
    setActionBusy(`pause:${agentId}`);
    try {
      await onPauseAgent(agentId);
      if (selectedAgentId === agentId) {
        await loadDetail(agentId, selectedRunId || undefined);
      }
    } finally {
      setActionBusy(null);
    }
  };

  const handleRunAction = async (
    runId: string,
    action: 'resume' | 'authorize_retry',
    stepId?: string,
    agentId?: string,
  ) => {
    if (action === 'authorize_retry') {
      const confirmed = typeof window !== 'undefined'
        ? window.confirm('确认授权该不确定副作用步骤重试并继续恢复子代理执行？')
        : true;
      if (!confirmed) return;
    }
    setActionBusy(`${action}:${runId}`);
    try {
      await onManageRun(runId, action, { stepId, agentId });
      if (selectedAgentId) {
        await loadDetail(selectedAgentId, selectedRunId || undefined);
      }
    } finally {
      setActionBusy(null);
    }
  };

  const prevAgentIdRef = useRef<string | null>(selectedAgentId);
  const subViewAnim =
    prevAgentIdRef.current === selectedAgentId
      ? ''
      : !prevAgentIdRef.current && selectedAgentId
        ? 'animate-slide-in-right'
        : prevAgentIdRef.current && !selectedAgentId
          ? 'animate-slide-in-left'
          : 'animate-tab-in';
  useEffect(() => {
    prevAgentIdRef.current = selectedAgentId;
  }, [selectedAgentId]);

  if (selectedAgentId) {
    const agent = detail?.agent ?? selectedSummary;
    const status = agent?.status || 'queued';
    const meta = statusBadge(status);
    const runs = detail?.runs ?? [];
    const steps = detail?.steps ?? [];
    const messages = detail?.messages ?? [];
    const turnInputs = detail?.turn_inputs ?? [];
    const activeRunId = selectedRunId || agent?.run_id || runs[0]?.run_id || '';
    const attentionStep = steps.find(
      (s) => s.status === 'ambiguous' || s.status === 'failed' || s.status === 'needs_attention',
    );
    const canPause = status === 'running' || status === 'queued';
    const canResume = status === 'interrupted' || status === 'failed' || status === 'needs_attention';
    const needsAuthorize = status === 'needs_attention';

    return (
      <div key={selectedAgentId} className={cn('space-y-3', subViewAnim)} data-subagents-detail={selectedAgentId}>
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => onSelectAgent(null)}
            className="ctl ctl-ghost inline-flex h-7 items-center gap-1 px-2 text-xs text-fg-2"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            返回列表
          </button>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => void loadDetail(selectedAgentId, selectedRunId || undefined)}
              disabled={detailLoading}
              className="ctl ctl-ghost ctl-icon h-7 w-7"
              title="刷新详情"
              aria-label="刷新详情"
            >
              <RefreshCw className={cn('h-3.5 w-3.5', detailLoading && 'animate-spin')} />
            </button>
          </div>
        </div>

        <div className="rounded-xl border border-line/70 bg-glass p-2.5 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-1.5">
              <Bot className="h-3.5 w-3.5 shrink-0 text-accent" />
              <span className="truncate text-xs font-semibold text-fg">
                {agent?.role || '子代理'}
              </span>
              <span className="font-mono text-[10px] text-fg-4">
                #{selectedAgentId.slice(0, 8)}
              </span>
            </div>
            <Badge tone={meta.tone} className="text-[10px]">
              {meta.label}
            </Badge>
          </div>

          {agent?.worktree_id && (
            <div className="inline-flex items-center gap-1 rounded-md bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] text-fg-3">
              <GitBranch className="h-3 w-3 text-teal" />
              {agent.worktree_id.slice(0, 12)}
            </div>
          )}

          {runs.length > 1 && (
            <label className="flex items-center gap-2 text-[11px] text-fg-3">
              <span>运行轮次</span>
              <select
                value={activeRunId}
                onChange={(e) => setSelectedRunId(e.target.value)}
                className="min-w-0 flex-1 rounded-lg border border-line bg-surface-2 px-2 py-1 text-[11px] text-fg"
              >
                {runs.map((run, idx) => (
                  <option key={run.run_id} value={run.run_id}>
                    第 {runs.length - idx} 次 ({statusBadge(run.status).label})
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>

        {(canPause || canResume) && (
          <div className="rounded-xl border border-line/70 bg-glass p-2.5 space-y-2">
            {needsAuthorize && (
              <div className="flex items-start gap-1.5 text-[11px] text-orange">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>存在需要人工确认后才可重试或恢复的执行步骤</span>
              </div>
            )}
            <div className="flex flex-wrap gap-1.5">
              {canPause && (
                <button
                  type="button"
                  disabled={actionBusy === `pause:${selectedAgentId}`}
                  onClick={() => void handlePause(selectedAgentId)}
                  className="ctl ctl-ghost inline-flex h-7 items-center gap-1 border border-orange/40 bg-[rgb(var(--rgb-orange)/0.12)] px-2.5 text-[11px] text-orange hover:bg-[rgb(var(--rgb-orange)/0.2)]"
                >
                  <Pause className="h-3 w-3" />
                  {actionBusy === `pause:${selectedAgentId}` ? '暂停中…' : '暂停子代理'}
                </button>
              )}
              {needsAuthorize && activeRunId && (
                <button
                  type="button"
                  disabled={actionBusy === `authorize_retry:${activeRunId}`}
                  onClick={() => void handleRunAction(activeRunId, 'authorize_retry', attentionStep?.step_key, selectedAgentId)}
                  className="ctl ctl-ghost inline-flex h-7 items-center gap-1 border border-orange/40 bg-[rgb(var(--rgb-orange)/0.14)] px-2.5 text-[11px] text-orange hover:bg-[rgb(var(--rgb-orange)/0.22)]"
                >
                  <ShieldCheck className="h-3 w-3" />
                  {actionBusy === `authorize_retry:${activeRunId}` ? '提交中…' : '授权重试'}
                </button>
              )}
              {canResume && activeRunId && (
                <button
                  type="button"
                  disabled={actionBusy === `resume:${activeRunId}`}
                  onClick={() => void handleRunAction(activeRunId, 'resume', undefined, selectedAgentId)}
                  className="ctl ctl-ghost inline-flex h-7 items-center gap-1 border border-[rgb(var(--rgb-accent)/0.4)] bg-[rgb(var(--rgb-accent)/0.14)] px-2.5 text-[11px] text-accent hover:bg-[rgb(var(--rgb-accent)/0.22)]"
                >
                  <Play className="h-3 w-3" />
                  {actionBusy === `resume:${activeRunId}` ? '恢复中…' : '继续恢复'}
                </button>
              )}
            </div>
          </div>
        )}

        {detailError && (
          <div className="rounded-xl border border-red/30 bg-[rgb(var(--rgb-red)/0.08)] p-2.5 text-xs text-red">
            {detailError}
          </div>
        )}

        <div className="flex gap-1 rounded-xl border border-line/60 bg-surface-2/60 p-1">
          {([
            ['overview', '概览'],
            ['steps', `步骤 (${steps.length})`],
            ['context', `上下文 (${messages.length})`],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setDetailTab(key)}
              className={cn(
                'flex-1 cursor-pointer rounded-lg px-2 py-1 text-[11px] font-medium transition-colors',
                detailTab === key
                  ? 'bg-glass text-fg shadow-xs'
                  : 'text-fg-3 hover:text-fg-2',
              )}
            >
              {label}
            </button>
          ))}
        </div>

        {detailTab === 'overview' && (
          <div key="overview" className="animate-tab-in space-y-2.5">
            <div className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-1">
              <div className="text-[11px] font-medium text-fg-3">任务目标</div>
              <div className="whitespace-pre-wrap break-words text-xs leading-5 text-fg">
                {agent?.task || '无任务描述'}
              </div>
            </div>
            {agent?.summary && (
              <div className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-1">
                <div className="text-[11px] font-medium text-fg-3">执行摘要</div>
                <div className="whitespace-pre-wrap break-words text-xs leading-5 text-fg-2">
                  {agent.summary}
                </div>
              </div>
            )}
            {agent?.error && (
              <div className="rounded-xl border border-red/30 bg-[rgb(var(--rgb-red)/0.08)] p-2.5 space-y-1">
                <div className="text-[11px] font-medium text-red">错误信息</div>
                <div className="whitespace-pre-wrap break-words text-xs leading-5 text-red">
                  {agent.error}
                </div>
              </div>
            )}
            {turnInputs.length > 0 && (
              <div className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-1.5">
                <div className="text-[11px] font-medium text-fg-3">补充指令记录</div>
                {turnInputs.map((inp) => (
                  <div key={inp.input_id} className="flex items-start justify-between gap-2 rounded-lg bg-surface-2/70 px-2 py-1.5 text-[11px]">
                    <span className="min-w-0 break-words text-fg-2">{inp.text}</span>
                    <Badge tone="neutral" className="shrink-0 text-[10px]">
                      {inp.status}
                    </Badge>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {detailTab === 'steps' && (
          <div key="steps" className="animate-tab-in space-y-1.5">
            {steps.length === 0 ? (
              <div className="rounded-xl border border-line/60 bg-glass p-3 text-center text-xs text-fg-4">
                暂无执行步骤记录
              </div>
            ) : (
              steps.map((step, idx) => {
                const sm = statusBadge(step.status);
                const expanded = Boolean(expandedStepIds[step.step_key]);
                const hasPreview = Boolean(step.arguments_preview || step.result_preview);
                return (
                  <div key={step.step_key} className="rounded-xl border border-line/60 bg-glass p-2 space-y-1">
                    <button
                      type="button"
                      aria-expanded={hasPreview ? expanded : undefined}
                      onClick={() =>
                        setExpandedStepIds((prev) => ({ ...prev, [step.step_key]: !prev[step.step_key] }))
                      }
                      className="flex w-full cursor-pointer items-center justify-between gap-2 text-left"
                    >
                      <div className="flex min-w-0 items-center gap-1.5">
                        {hasPreview ? (
                          <ChevronDown className={cn('h-3 w-3 shrink-0 text-fg-3 transition-transform duration-200', !expanded && '-rotate-90')} />
                        ) : (
                          <Wrench className="h-3 w-3 shrink-0 text-fg-3" />
                        )}
                        <span className="num text-[10px] text-fg-4">#{idx + 1}</span>
                        <span className="truncate text-xs font-medium text-fg">
                          {step.tool_name || step.kind}
                        </span>
                      </div>
                      <Badge tone={sm.tone} className="shrink-0 text-[10px]">
                        {sm.label}
                      </Badge>
                    </button>
                    {hasPreview && (
                      <Collapse open={expanded}>
                        <div className="space-y-1 border-t border-line/40 pt-1.5 text-[11px]">
                          {step.arguments_preview && (
                            <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded-md bg-surface-2 p-1.5 font-mono text-[10.5px] text-fg-2">
                              {step.arguments_preview}
                            </pre>
                          )}
                          {step.result_preview && (
                            <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded-md bg-surface-2 p-1.5 font-mono text-[10.5px] text-fg-3">
                              {step.result_preview}
                            </pre>
                          )}
                        </div>
                      </Collapse>
                    )}
                  </div>
                );
              })
            )}
          </div>
        )}

        {detailTab === 'context' && (
          <div key="context" className="animate-tab-in space-y-2">
            {messages.length === 0 ? (
              <div className="rounded-xl border border-line/60 bg-glass p-3 text-center text-xs text-fg-4">
                暂无子代理对话上下文
              </div>
            ) : (
              messages.map((msg) => (
                <div key={msg.id} className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-1">
                  <div className="flex items-center justify-between text-[10.5px] text-fg-3">
                    <span className="font-semibold uppercase tracking-wide">{msg.role}</span>
                    {msg.tool_call_id && <span className="font-mono">{msg.tool_call_id.slice(0, 10)}</span>}
                  </div>
                  {msg.reasoning_content && (
                    <details className="text-[11px] text-fg-3">
                      <summary className="cursor-pointer select-none">思考过程</summary>
                      <div className="mt-1 whitespace-pre-wrap break-words rounded-md bg-surface-2 p-1.5 text-[11px]">
                        {msg.reasoning_content}
                      </div>
                    </details>
                  )}
                  {msg.content && (
                    <div className="whitespace-pre-wrap break-words text-xs leading-5 text-fg-2">
                      {msg.content}
                    </div>
                  )}
                  {msg.tool_calls && msg.tool_calls.length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-0.5">
                      {msg.tool_calls.map((tc, i) => (
                        <span
                          key={tc.id || i}
                          className="rounded-md bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] text-fg-3"
                        >
                          {tc.name || 'tool'}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              ))
            )}
          </div>
        )}
      </div>
    );
  }

  return (
    <div key="__list__" className={cn('space-y-3', subViewAnim)} data-subagents-list>
      <div className="flex items-center justify-between gap-1.5">
        <div className="flex flex-wrap gap-1">
          {([
            ['all', '全部'],
            ['active', '进行中'],
            ['attention', '待处理'],
            ['shell', 'Shell'],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setFilter(key)}
              className={cn(
                'cursor-pointer rounded-lg px-2 py-1 text-[11px] font-medium transition-colors',
                filter === key
                  ? 'bg-[rgb(var(--rgb-accent)/0.16)] text-accent'
                  : 'text-fg-3 hover:bg-glass-hover hover:text-fg-2',
              )}
            >
              {label}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={() => void onRefresh()}
          disabled={loading}
          title="刷新任务列表"
          aria-label="刷新任务列表"
          className="ctl ctl-ghost ctl-icon h-7 w-7"
        >
          <RefreshCw className={cn('h-3.5 w-3.5', loading && 'animate-spin')} />
        </button>
      </div>

      <div key={filter} className="animate-tab-in space-y-2">
      {filteredAgents.length > 0 && (
        <div className="space-y-2">
          {filteredAgents.map((agent) => {
            const meta = statusBadge(agent.status);
            const canPause = agent.status === 'running' || agent.status === 'queued';
            return (
              <div
                key={agent.agent_id}
                onClick={() => onSelectAgent(agent.agent_id)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    onSelectAgent(agent.agent_id);
                  }
                }}
                className="w-full cursor-pointer rounded-xl border border-line/60 bg-glass p-2.5 text-left transition-colors hover:bg-glass-hover"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <Bot className="h-3.5 w-3.5 shrink-0 text-accent" />
                    <span className="truncate text-xs font-semibold text-fg">
                      {agent.role || '子代理'}
                    </span>
                    <span className="font-mono text-[10px] text-fg-4">
                      #{agent.agent_id.slice(0, 6)}
                    </span>
                  </div>
                  <Badge tone={meta.tone} className="shrink-0 text-[10px]">
                    {meta.label}
                  </Badge>
                </div>

                <div className="mt-1 line-clamp-2 text-[11.5px] leading-4 text-fg-2">
                  {agent.task}
                </div>

                <div className="mt-2 flex items-center justify-between gap-2 text-[10.5px] text-fg-3">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="num flex items-center gap-0.5">
                      <Clock className="h-3 w-3" />
                      {agent.step_count ?? 0} 步
                    </span>
                    {agent.current_tool && (
                      <span className="truncate font-mono text-fg-2">
                        {agent.current_tool}
                      </span>
                    )}
                    {agent.worktree_id && (
                      <span className="inline-flex items-center gap-0.5 font-mono">
                        <GitBranch className="h-2.5 w-2.5 text-teal" />
                        {agent.worktree_id.slice(0, 6)}
                      </span>
                    )}
                  </div>

                  {canPause && (
                    <button
                      type="button"
                      disabled={actionBusy === `pause:${agent.agent_id}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        void handlePause(agent.agent_id);
                      }}
                      className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-md border border-orange/40 bg-[rgb(var(--rgb-orange)/0.12)] px-1.5 py-0.5 text-[10.5px] text-orange hover:bg-[rgb(var(--rgb-orange)/0.22)]"
                    >
                      <Pause className="h-2.5 w-2.5" />
                      {actionBusy === `pause:${agent.agent_id}` ? '暂停中' : '暂停'}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {showShellJobs && shellJobs.length > 0 && (
        <div className="space-y-1.5">
          <div className="px-0.5 text-[11px] font-medium text-fg-3">后台 Shell</div>
          {shellJobs.map((job) => {
            const meta = statusBadge(job.status);
            const expanded = expandedShellId === job.job_id;
            return (
              <div
                key={job.job_id}
                className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-1.5"
              >
                <button
                  type="button"
                  aria-expanded={expanded}
                  onClick={() => setExpandedShellId(expanded ? null : job.job_id)}
                  className="flex w-full cursor-pointer items-center justify-between gap-2 text-left"
                >
                  <div className="flex min-w-0 items-center gap-1.5">
                    <ChevronDown className={cn('h-3 w-3 shrink-0 text-fg-4 transition-transform duration-200', !expanded && '-rotate-90')} />
                    <Terminal className="h-3.5 w-3.5 shrink-0 text-fg-2" />
                    <span className="truncate font-mono text-[11px] text-fg">
                      {job.job_id.slice(0, 12)}
                    </span>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    {job.exit_code !== null && job.exit_code !== undefined && (
                      <span className="num text-[10px] text-fg-4">exit {job.exit_code}</span>
                    )}
                    <Badge tone={meta.tone} className="text-[10px]">
                      {meta.label}
                    </Badge>
                  </div>
                </button>
                <Collapse open={expanded}>
                  <div className="space-y-1 border-t border-line/40 pt-1.5">
                    {job.error && (
                      <div className="text-[11px] text-red">{job.error}</div>
                    )}
                    {job.stdout && (
                      <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-all rounded-md bg-surface-2 p-1.5 font-mono text-[10.5px] text-fg-2">
                        {job.stdout}
                      </pre>
                    )}
                    {job.stderr && (
                      <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-all rounded-md bg-[rgb(var(--rgb-red)/0.08)] p-1.5 font-mono text-[10.5px] text-red">
                        {job.stderr}
                      </pre>
                    )}
                    {!job.stdout && !job.stderr && !job.error && (
                      <div className="text-[11px] text-fg-4">暂无输出片段</div>
                    )}
                  </div>
                </Collapse>
              </div>
            );
          })}
        </div>
      )}

      {filteredAgents.length === 0 && (!showShellJobs || shellJobs.length === 0) && (
        <div className="rounded-xl border border-line/60 bg-glass p-4 text-center text-xs text-fg-4">
          {loading ? (
            '正在加载子代理与后台任务…'
          ) : filter === 'all' ? (
            <div className="space-y-1">
              <CheckCircle2 className="mx-auto h-5 w-5 text-fg-4" />
              <div>当前会话暂无子代理或后台命令记录</div>
            </div>
          ) : (
            <div className="space-y-1">
              <XCircle className="mx-auto h-5 w-5 text-fg-4" />
              <div>当前筛选条件下暂无任务</div>
            </div>
          )}
        </div>
      )}
      </div>
    </div>
  );
}
