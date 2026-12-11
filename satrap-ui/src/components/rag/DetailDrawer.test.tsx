import { describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { DetailDrawer } from './DetailDrawer';
import type { Kb } from './types';

vi.mock('./Drawer', () => ({
  Drawer: ({ children }: { children: ReactNode }) => <div role="dialog">{children}</div>,
}));

const makeKb = (): Kb => ({
  id: 'kb-1',
  name: '产品手册',
  scope: 'global',
  platform: 'local',
  sessionId: '',
  isDefault: false,
  status: 'ready',
  documentCount: 2,
  chunkCount: 16,
  revision: 3,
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
});

const baseProps = {
  kb: makeKb(),
  docs: [],
  context: { platformId: 'local', via: 'control' as const },
  capabilities: {
    extensions: ['.txt', '.md'],
    max_file_bytes: 1024 * 1024,
    max_text_chars: 10000,
    missing_parsers: {},
    text_encoding: 'utf-8',
  },
  onClose: () => undefined,
  onImport: () => undefined,
  onEdit: () => undefined,
  onRebuild: () => undefined,
  onDelete: () => undefined,
  onDeleteDocument: () => undefined,
};

describe('components/rag/DetailDrawer', () => {
  it('文档目录加载中展示骨架和提示, 不误显示“还没有文档”', () => {
    const markup = renderToStaticMarkup(<DetailDrawer {...baseProps} docsLoading />);
    expect(markup).toContain('正在读取文档目录');
    expect(markup).not.toContain('还没有文档');
  });

  it('文档目录读取失败在抽屉内可见展示错误, 不误显示“还没有文档”', () => {
    const markup = renderToStaticMarkup(<DetailDrawer {...baseProps} docsError="目录接口超时" />);
    expect(markup).toContain('role="alert"');
    expect(markup).toContain('目录接口超时');
    expect(markup).not.toContain('还没有文档');
  });

  it('文档目录读取成功且为空时正常展示空态', () => {
    const markup = renderToStaticMarkup(<DetailDrawer {...baseProps} docsLoading={false} docsError="" />);
    expect(markup).toContain('还没有文档');
  });
});
