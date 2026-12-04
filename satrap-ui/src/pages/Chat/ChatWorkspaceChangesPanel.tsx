import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  CheckCircle2,
  FileCode2,
  FileMinus2,
  FilePlus2,
  FolderGit2,
  GitBranch,
  GitCompare,
  History,
  RefreshCw,
  RotateCcw,
  Trash2,
} from 'lucide-react';
import {
  chatApi,
  type WorktreeDiffResponse,
  type WorktreeItem,
  type WorkspaceChangesResponse,
  type WorkspaceTaskChangeItem,
  type WorkspaceTaskSummary,
  type WorkspaceUndoResponse,
} from '@/api/chat';
import { Badge, type Tone } from '@/components/kit/Badge';
import { cn } from '@/utils/cn';

type ChangesTab = 'task' | 'workspace' | 'worktree';

const OP_META: Record<string, { label: string; tone: Tone }> = {
  create: { label: '新建', tone: 'teal' },
  modify: { label: '修改', tone: 'accent' },
  move: { label: '移动', tone: 'orange' },
  delete: { label: '删除', tone: 'red' },
  A: { label: '新建', tone: 'teal' },
  M: { label: '修改', tone: 'accent' },
  D: { label: '删除', tone: 'red' },
  R: { label: '重命名', tone: 'orange' },
};

function UnifiedDiffViewer({
  title,
  patch,
  truncated,
  onClose,
}: {
  title: string;
  patch: string;
  truncated?: boolean;
  onClose?: () => void;
}) {
  const lines = useMemo(() => (patch ? patch.split('\n') : []), [patch]);
  return (
    <div className="animate-rise rounded-xl border border-line/70 bg-glass p-2.5 space-y-2" data-diff-viewer>
      <div className="flex items-center justify-between gap-2">
        <span className="truncate font-mono text-[11px] font-semibold text-fg">{title}</span>
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            className="text-[11px] text-fg-3 hover:text-fg"
          >
            收起
          </button>
        )}
      </div>
      {lines.length === 0 ? (
        <div className="text-[11px] text-fg-4">无文本差异内容（可能是空文件或二进制文件）</div>
      ) : (
        <pre className="max-h-72 overflow-auto rounded-lg bg-surface-2 p-2 font-mono text-[10.5px] leading-4">
          {lines.map((line, idx) => {
            const cls =
              line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ')
                ? 'text-fg-3'
                : line.startsWith('@@')
                  ? 'text-accent'
                  : line.startsWith('+')
                    ? 'bg-[rgb(var(--rgb-teal)/0.12)] text-teal'
                    : line.startsWith('-')
                      ? 'bg-[rgb(var(--rgb-red)/0.12)] text-red'
                      : 'text-fg-2';
            return (
              <div key={idx} className={cn('whitespace-pre-wrap break-all px-1', cls)}>
                {line || ' '}
              </div>
            );
          })}
        </pre>
      )}
      {truncated && (
        <div className="text-[10.5px] text-orange">差异内容超过上限，已截断展示</div>
      )}
    </div>
  );
}

export interface ChatWorkspaceChangesPanelProps {
  conversationId: string;
  canUseWorktree: boolean;
  onToast?: (message: string, tone?: 'success' | 'error' | 'warning' | 'info') => void;
}

/** 聊天右侧文件变更、按任务安全撤销与 Worktree 审查面板 */
export function ChatWorkspaceChangesPanel({
  conversationId,
  canUseWorktree,
  onToast,
}: ChatWorkspaceChangesPanelProps) {
  const [tab, setTab] = useState<ChangesTab>('task');
  const [loading, setLoading] = useState(false);

  const [taskResponse, setTaskResponse] = useState<WorkspaceChangesResponse | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string>('');
  const [undoPreview, setUndoPreview] = useState<WorkspaceUndoResponse | null>(null);
  const [undoBusy, setUndoBusy] = useState(false);

  const [wsResponse, setWsResponse] = useState<WorkspaceChangesResponse | null>(null);
  const [selectedFileDiff, setSelectedFileDiff] = useState<{ path: string; patch: string; truncated?: boolean } | null>(null);
  const [fileDiffLoading, setFileDiffLoading] = useState(false);

  const [worktrees, setWorktrees] = useState<WorktreeItem[]>([]);
  const [worktreeSupported, setWorktreeSupported] = useState(canUseWorktree);
  const [selectedWorktreeDiff, setSelectedWorktreeDiff] = useState<WorktreeDiffResponse | null>(null);
  const [worktreeBusyId, setWorktreeBusyId] = useState<string | null>(null);

  const notify = useCallback(
    (msg: string, tone: 'success' | 'error' | 'warning' | 'info' = 'info') => {
      onToast?.(msg, tone);
    },
    [onToast],
  );

  const loadTaskChanges = useCallback(async (taskId?: string) => {
    if (!conversationId || conversationId === '__draft__') return;
    setLoading(true);
    setUndoPreview(null);
    try {
      const res = await chatApi.getWorkspaceChanges(conversationId, {
        scope: 'task',
        taskId: taskId || undefined,
      });
      setTaskResponse(res);
      if (res.task_id) {
        setSelectedTaskId(res.task_id);
      } else if (res.tasks && res.tasks.length > 0 && !taskId) {
        setSelectedTaskId(res.tasks[0].task_id);
      }
    } catch (err) {
      setTaskResponse({
        ok: false,
        scope: 'task',
        error: err instanceof Error ? err.message : '读取任务变更失败',
      });
    } finally {
      setLoading(false);
    }
  }, [conversationId]);

  const loadWorkspaceChanges = useCallback(async () => {
    if (!conversationId || conversationId === '__draft__') return;
    setLoading(true);
    try {
      const res = await chatApi.getWorkspaceChanges(conversationId, { scope: 'workspace' });
      setWsResponse(res);
    } catch (err) {
      setWsResponse({
        ok: false,
        scope: 'workspace',
        error: err instanceof Error ? err.message : '读取 Git 工作区变更失败',
      });
    } finally {
      setLoading(false);
    }
  }, [conversationId]);

  const loadWorktrees = useCallback(async () => {
    if (!conversationId || conversationId === '__draft__') return;
    setLoading(true);
    try {
      const res = await chatApi.listWorktrees(conversationId);
      setWorktreeSupported(res.supported);
      setWorktrees(res.worktrees || []);
    } catch {
      setWorktrees([]);
    } finally {
      setLoading(false);
    }
  }, [conversationId]);

  const refreshCurrentTab = useCallback(async () => {
    if (tab === 'task') await loadTaskChanges(selectedTaskId || undefined);
    else if (tab === 'workspace') await loadWorkspaceChanges();
    else await loadWorktrees();
  }, [tab, selectedTaskId, loadTaskChanges, loadWorkspaceChanges, loadWorktrees]);

  useEffect(() => {
    setSelectedTaskId('');
    setUndoPreview(null);
    setSelectedFileDiff(null);
    setSelectedWorktreeDiff(null);
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId || conversationId === '__draft__') return;
    if (tab === 'task') void loadTaskChanges(selectedTaskId || undefined);
    else if (tab === 'workspace') void loadWorkspaceChanges();
    else void loadWorktrees();
  }, [tab, conversationId, selectedTaskId, loadTaskChanges, loadWorkspaceChanges, loadWorktrees]);

  const handlePreviewUndo = async (taskId: string) => {
    setUndoBusy(true);
    try {
      const res = await chatApi.undoWorkspaceTask(conversationId, {
        task_id: taskId,
        operation: 'preview',
      });
      if (!res.ok) {
        notify(res.error || '无法生成撤销预览', 'error');
        return;
      }
      setUndoPreview(res);
    } catch (err) {
      notify(err instanceof Error ? err.message : '无法生成撤销预览', 'error');
    } finally {
      setUndoBusy(false);
    }
  };

  const handleApplyUndo = async () => {
    if (!undoPreview?.task_id || !undoPreview.preview_id) return;
    setUndoBusy(true);
    try {
      const res = await chatApi.undoWorkspaceTask(conversationId, {
        task_id: undoPreview.task_id,
        operation: 'apply',
        preview_id: undoPreview.preview_id,
      });
      if (!res.ok) {
        notify(res.error || '执行撤销失败', 'error');
        return;
      }
      notify('已按任务安全撤销文件修改', 'success');
      setUndoPreview(null);
      await loadTaskChanges(undoPreview.task_id);
    } catch (err) {
      notify(err instanceof Error ? err.message : '执行撤销失败', 'error');
    } finally {
      setUndoBusy(false);
    }
  };

  const handleInspectWorkspaceFile = async (relPath: string) => {
    setFileDiffLoading(true);
    try {
      const res = await chatApi.getWorkspaceChanges(conversationId, {
        scope: 'workspace',
        path: relPath,
      });
      setSelectedFileDiff({
        path: relPath,
        patch: res.diff || '',
        truncated: res.truncated,
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : '读取单文件差异失败', 'error');
    } finally {
      setFileDiffLoading(false);
    }
  };

  const handleViewWorktreeDiff = async (worktreeId: string) => {
    setWorktreeBusyId(worktreeId);
    try {
      const res = await chatApi.manageWorktree(conversationId, worktreeId, 'diff');
      if (!res.ok) {
        notify(res.error || '读取 Worktree 补丁失败', 'error');
        return;
      }
      setSelectedWorktreeDiff(res);
    } catch (err) {
      notify(err instanceof Error ? err.message : '读取 Worktree 补丁失败', 'error');
    } finally {
      setWorktreeBusyId(null);
    }
  };

  const handleReleaseWorktree = async (worktreeId: string) => {
    setWorktreeBusyId(worktreeId);
    try {
      const res = await chatApi.manageWorktree(conversationId, worktreeId, 'release');
      if (!res.ok) {
        notify(res.error || '回收 Worktree 失败', 'error');
        return;
      }
      notify('已回收干净 Worktree', 'success');
      if (selectedWorktreeDiff?.worktree_id === worktreeId) {
        setSelectedWorktreeDiff(null);
      }
      await loadWorktrees();
    } catch (err) {
      notify(err instanceof Error ? err.message : '回收 Worktree 失败', 'error');
    } finally {
      setWorktreeBusyId(null);
    }
  };

  const tasks: WorkspaceTaskSummary[] = taskResponse?.tasks ?? [];
  const taskChanges = (taskResponse?.changes ?? []) as WorkspaceTaskChangeItem[];
  const wsChanges = (wsResponse?.changes ?? []) as Array<{ path: string; status: string }>;
  const untracked = wsResponse?.untracked ?? [];

  return (
    <div className="space-y-3" data-workspace-changes-panel>
      <div className="flex items-center justify-between gap-1.5">
        <div className="flex flex-1 gap-1 rounded-xl border border-line/60 bg-surface-2/60 p-1">
          {([
            ['task', '按任务'],
            ['workspace', 'Git 变更'],
            ['worktree', 'Worktree'],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setTab(key)}
              className={cn(
                'flex-1 cursor-pointer rounded-lg px-2 py-1 text-[11px] font-medium transition-colors',
                tab === key ? 'bg-glass text-fg shadow-xs' : 'text-fg-3 hover:text-fg-2',
              )}
            >
              {label}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={() => void refreshCurrentTab()}
          disabled={loading}
          title="刷新变更视图"
          aria-label="刷新变更视图"
          className="ctl ctl-ghost ctl-icon h-7 w-7"
        >
          <RefreshCw className={cn('h-3.5 w-3.5', loading && 'animate-spin')} />
        </button>
      </div>

      {tab === 'task' && (
        <div key="task" className="animate-tab-in space-y-2.5">
          {taskResponse?.ok === false && taskResponse.error && (
            <div className="rounded-xl border border-line/60 bg-glass p-3 text-xs text-fg-3">
              {taskResponse.error}
            </div>
          )}

          {tasks.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[11px] font-medium text-fg-3">本会话有变更的任务</div>
              <div className="space-y-1">
                {tasks.map((item) => {
                  const active = item.task_id === (selectedTaskId || taskResponse?.task_id);
                  return (
                    <button
                      key={item.task_id}
                      type="button"
                      onClick={() => setSelectedTaskId(item.task_id)}
                      className={cn(
                        'flex w-full cursor-pointer items-center justify-between gap-2 rounded-xl border px-2.5 py-2 text-left transition-colors',
                        active
                          ? 'border-[rgb(var(--rgb-accent)/0.45)] bg-[rgb(var(--rgb-accent)/0.08)]'
                          : 'border-line/60 bg-glass hover:bg-glass-hover',
                      )}
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <History className="h-3.5 w-3.5 shrink-0 text-accent" />
                          <span className="font-mono text-[11px] font-medium text-fg">
                            #{item.task_id.slice(0, 8)}
                          </span>
                          <span className="num text-[10.5px] text-fg-3">
                            {item.file_count} 次变更
                          </span>
                        </div>
                        {item.files_preview.length > 0 && (
                          <div className="mt-0.5 truncate font-mono text-[10px] text-fg-3">
                            {item.files_preview.join(', ')}
                          </div>
                        )}
                      </div>
                      <div className="shrink-0">
                        {item.undone ? (
                          <Badge tone="neutral" className="text-[10px]">
                            已撤销
                          </Badge>
                        ) : item.undoable ? (
                          <Badge tone="teal" className="text-[10px]">
                            可撤销
                          </Badge>
                        ) : (
                          <Badge tone="neutral" className="text-[10px]">
                            {item.status}
                          </Badge>
                        )}
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {(selectedTaskId || taskResponse?.task_id) && (
            <div className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] font-medium text-fg-2">
                  任务文件回执 #{(selectedTaskId || taskResponse?.task_id || '').slice(0, 8)}
                </span>
                {taskResponse?.undoable && (
                  <button
                    type="button"
                    disabled={undoBusy}
                    onClick={() => void handlePreviewUndo(selectedTaskId || taskResponse?.task_id || '')}
                    className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-orange/40 bg-[rgb(var(--rgb-orange)/0.12)] px-2 py-1 text-[11px] text-orange hover:bg-[rgb(var(--rgb-orange)/0.2)]"
                  >
                    <RotateCcw className="h-3 w-3" />
                    {undoBusy ? '准备中…' : '预览撤销'}
                  </button>
                )}
              </div>

              {undoPreview && (
                <div
                  data-undo-preview
                  className="rounded-xl border border-orange/40 bg-[rgb(var(--rgb-orange)/0.08)] p-2.5 space-y-2"
                >
                  <div className="text-xs font-medium text-orange">
                    确认撤销该任务的以下净变更？
                  </div>
                  {(undoPreview.files ?? []).length > 0 && (
                    <ul className="space-y-1 text-[11px] text-fg-2">
                      {(undoPreview.files ?? []).map((file, idx) => (
                        <li key={idx} className="font-mono break-all">
                          {file.path}
                          {file.operation ? ` (${file.operation})` : ''}
                        </li>
                      ))}
                    </ul>
                  )}
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      disabled={undoBusy}
                      onClick={() => void handleApplyUndo()}
                      className="inline-flex cursor-pointer items-center gap-1 rounded-lg bg-orange px-2.5 py-1 text-[11px] font-medium text-white hover:opacity-90"
                    >
                      {undoBusy ? '撤销中…' : '确认撤销'}
                    </button>
                    <button
                      type="button"
                      disabled={undoBusy}
                      onClick={() => setUndoPreview(null)}
                      className="inline-flex cursor-pointer items-center rounded-lg border border-line bg-glass px-2.5 py-1 text-[11px] text-fg-2"
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}

              {taskChanges.length === 0 ? (
                <div className="text-xs text-fg-4">该任务暂无可见文件变更</div>
              ) : (
                <div className="space-y-1.5">
                  {taskChanges.map((change, idx) => {
                    const meta = OP_META[change.operation] ?? { label: change.operation, tone: 'neutral' as Tone };
                    return (
                      <div
                        key={`${change.path}:${idx}`}
                        className="rounded-lg border border-line/50 bg-surface-2/60 p-2 space-y-1"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-mono text-[11px] text-fg">
                            {change.new_path ? `${change.path} → ${change.new_path}` : change.path}
                          </span>
                          <Badge tone={meta.tone} className="shrink-0 text-[10px]">
                            {meta.label}
                          </Badge>
                        </div>
                        <div className="flex items-center gap-2 text-[10px] text-fg-4">
                          <span>{change.actor === 'subagent' ? '子代理' : '主代理'}</span>
                          <span>·</span>
                          <span className="font-mono">{change.tool}</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {tasks.length === 0 && taskResponse?.ok !== false && (
            <div className="rounded-xl border border-line/60 bg-glass p-4 text-center text-xs text-fg-4">
              {loading ? '正在加载任务变更…' : '本会话暂无记录在案的编程工具文件修改'}
            </div>
          )}
        </div>
      )}

      {tab === 'workspace' && (
        <div key="workspace" className="animate-tab-in space-y-2.5">
          {wsResponse?.ok === false && (
            <div className="rounded-xl border border-line/60 bg-glass p-3 text-xs text-fg-3">
              {wsResponse.error || '当前工作区未启用 Git 或不可用'}
            </div>
          )}

          {wsResponse?.ok !== false && wsResponse?.note && (
            <div className="text-[11px] text-fg-3 px-0.5">{wsResponse.note}</div>
          )}

          {wsChanges.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[11px] font-medium text-fg-3">已跟踪变更 ({wsChanges.length})</div>
              {wsChanges.map((entry) => {
                const meta = OP_META[entry.status?.[0] || 'M'] ?? { label: entry.status, tone: 'neutral' as Tone };
                return (
                  <button
                    key={entry.path}
                    type="button"
                    onClick={() => void handleInspectWorkspaceFile(entry.path)}
                    disabled={fileDiffLoading}
                    className="flex w-full cursor-pointer items-center justify-between gap-2 rounded-xl border border-line/60 bg-glass px-2.5 py-2 text-left transition-colors hover:bg-glass-hover"
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      {entry.status?.startsWith('D') ? (
                        <FileMinus2 className="h-3.5 w-3.5 shrink-0 text-red" />
                      ) : (
                        <FileCode2 className="h-3.5 w-3.5 shrink-0 text-accent" />
                      )}
                      <span className="truncate font-mono text-[11px] text-fg">{entry.path}</span>
                    </div>
                    <Badge tone={meta.tone} className="shrink-0 text-[10px]">
                      {meta.label}
                    </Badge>
                  </button>
                );
              })}
            </div>
          )}

          {untracked.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[11px] font-medium text-fg-3">未跟踪文件 ({untracked.length})</div>
              {untracked.map((filePath) => (
                <div
                  key={filePath}
                  className="flex items-center justify-between gap-2 rounded-xl border border-line/60 bg-glass px-2.5 py-2"
                >
                  <div className="flex min-w-0 items-center gap-1.5">
                    <FilePlus2 className="h-3.5 w-3.5 shrink-0 text-teal" />
                    <span className="truncate font-mono text-[11px] text-fg">{filePath}</span>
                  </div>
                  <Badge tone="teal" className="shrink-0 text-[10px]">
                    未跟踪
                  </Badge>
                </div>
              ))}
            </div>
          )}

          {selectedFileDiff && (
            <UnifiedDiffViewer
              title={selectedFileDiff.path}
              patch={selectedFileDiff.patch}
              truncated={selectedFileDiff.truncated}
              onClose={() => setSelectedFileDiff(null)}
            />
          )}

          {wsResponse?.ok !== false && wsChanges.length === 0 && untracked.length === 0 && (
            <div className="rounded-xl border border-line/60 bg-glass p-4 text-center text-xs text-fg-4">
              {loading ? (
                '正在检查 Git 工作区…'
              ) : (
                <div className="space-y-1">
                  <CheckCircle2 className="mx-auto h-5 w-5 text-fg-4" />
                  <div>当前工作区相对 HEAD 暂无修改</div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {tab === 'worktree' && (
        <div key="worktree" className="animate-tab-in space-y-2.5">
          {!worktreeSupported ? (
            <div className="rounded-xl border border-line/60 bg-glass p-4 text-center text-xs text-fg-4">
              仅绑定 Git 项目工作区的会话支持受管独立 Worktree
            </div>
          ) : worktrees.length === 0 ? (
            <div className="rounded-xl border border-line/60 bg-glass p-4 text-center text-xs text-fg-4">
              {loading ? (
                '正在加载受管 Worktree…'
              ) : (
                <div className="space-y-1">
                  <FolderGit2 className="mx-auto h-5 w-5 text-fg-4" />
                  <div>当前会话尚未创建独立 Worktree</div>
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-2">
              {worktrees.map((wt) => {
                const canRelease = !wt.in_use && !wt.dirty && !wt.has_commits;
                const busy = worktreeBusyId === wt.worktree_id;
                return (
                  <div
                    key={wt.worktree_id}
                    className="rounded-xl border border-line/60 bg-glass p-2.5 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-1.5">
                        <GitBranch className="h-3.5 w-3.5 shrink-0 text-teal" />
                        <span className="font-mono text-[11px] font-semibold text-fg">
                          {wt.worktree_id.slice(0, 10)}
                        </span>
                      </div>
                      <div className="flex items-center gap-1">
                        {wt.in_use && (
                          <Badge tone="accent" className="text-[10px]">
                            使用中
                          </Badge>
                        )}
                        {wt.dirty || wt.has_commits ? (
                          <Badge tone="orange" className="text-[10px]">
                            有改动 ({wt.changed_count})
                          </Badge>
                        ) : (
                          <Badge tone="neutral" className="text-[10px]">
                            干净
                          </Badge>
                        )}
                      </div>
                    </div>

                    <div className="font-mono text-[10px] text-fg-3">
                      基准提交: {wt.base_commit.slice(0, 10)}
                    </div>

                    <div className="flex flex-wrap gap-1.5">
                      <button
                        type="button"
                        disabled={busy || !wt.exists}
                        onClick={() => void handleViewWorktreeDiff(wt.worktree_id)}
                        className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-line bg-surface-2 px-2 py-1 text-[11px] text-fg-2 hover:text-fg disabled:opacity-50"
                      >
                        <GitCompare className="h-3 w-3" />
                        查看补丁
                      </button>
                      <button
                        type="button"
                        disabled={busy || !canRelease}
                        title={canRelease ? '回收此干净工作树' : '存在未交付修改、独立提交或仍在运行的任务'}
                        onClick={() => void handleReleaseWorktree(wt.worktree_id)}
                        className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-line bg-surface-2 px-2 py-1 text-[11px] text-fg-2 hover:text-red disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        <Trash2 className="h-3 w-3" />
                        回收
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {selectedWorktreeDiff && (
            <UnifiedDiffViewer
              title={`Worktree ${selectedWorktreeDiff.worktree_id?.slice(0, 10) ?? ''}`}
              patch={selectedWorktreeDiff.patch || ''}
              truncated={selectedWorktreeDiff.truncated}
              onClose={() => setSelectedWorktreeDiff(null)}
            />
          )}
        </div>
      )}
    </div>
  );
}
