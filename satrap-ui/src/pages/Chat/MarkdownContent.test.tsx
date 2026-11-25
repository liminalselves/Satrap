import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import MarkdownContent from './MarkdownContent';

describe('pages/Chat/MarkdownContent', () => {
  it('外链默认在新标签页安全打开, 锚点跳转保持页内导航', () => {
    const markup = renderToStaticMarkup(
      <MarkdownContent content={'查看 [官方文档](https://example.com/docs) 或 [跳至章节](#details)'} />,
    );
    expect(markup).toContain('<a href="https://example.com/docs" target="_blank" rel="noopener noreferrer">官方文档</a>');
    expect(markup).toContain('<a href="#details">跳至章节</a>');
  });
});
