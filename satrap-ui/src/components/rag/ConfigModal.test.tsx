import { describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { ConfigModal } from './ConfigModal';
import type { Kb } from './types';

vi.mock('@/components/kit/Modal', () => ({
  Modal: ({ children, footer }: { children: ReactNode; footer?: ReactNode }) => (
    <div role="dialog">{children}<footer>{footer}</footer></div>
  ),
}));

const makeKb = (overrides: Partial<Kb> = {}): Kb => ({
  id: 'kb-empty',
  name: '空知识库',
  scope: 'global',
  platform: 'local',
  sessionId: '',
  isDefault: false,
  status: 'ready',
  documentCount: 0,
  chunkCount: 0,
  revision: 1,
  lastIndexedAt: null,
  createdAt: null,
  lastError: '',
  progress: null,
  phase: null,
  activeJobId: null,
  config: {
    embed: 'text-embedding-3-small',
    chunk_size: 800,
    chunk_overlap: 120,
    batch_size: 16,
    duplicate_policy: 'skip',
  },
  ...overrides,
});

describe('components/rag/ConfigModal', () => {
  it('空知识库允许点击重建索引, 避免修改模型或分块参数后死锁', () => {
    const markup = renderToStaticMarkup(
      <ConfigModal
        target={makeKb({ documentCount: 0, status: 'ready' })}
        context={{ platformId: 'local', label: '全局与 local 平台' }}
        modelOptions={{ embed: [{ value: 'text-embedding-3-small', label: 'text-embedding-3-small' }] }}
        onClose={() => undefined}
        onSave={async () => null}
        onRebuild={() => undefined}
      />,
    );
    const rebuildButton = markup.match(/<button[^>]*>[^<]*(?:<svg[\s\S]*?<\/svg>)?重建索引<\/button>/)?.[0];
    expect(rebuildButton).toBeTruthy();
    expect(rebuildButton).not.toContain('disabled');
  });

  it('正在索引中的知识库仍禁用重建索引按钮', () => {
    const markup = renderToStaticMarkup(
      <ConfigModal
        target={makeKb({ documentCount: 0, status: 'indexing' })}
        context={{ platformId: 'local', label: '全局与 local 平台' }}
        modelOptions={{ embed: [{ value: 'text-embedding-3-small', label: 'text-embedding-3-small' }] }}
        onClose={() => undefined}
        onSave={async () => null}
        onRebuild={() => undefined}
      />,
    );
    const rebuildButton = markup.match(/<button[^>]*>[^<]*(?:<svg[\s\S]*?<\/svg>)?重建索引<\/button>/)?.[0];
    expect(rebuildButton).toBeTruthy();
    expect(rebuildButton).toContain('disabled');
  });
});
