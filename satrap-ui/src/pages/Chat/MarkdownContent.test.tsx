import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import MarkdownContent from './MarkdownContent';
import { hasMathSyntax, splitStreamingMarkdownBlocks } from './markdownBlocks';

describe('pages/Chat/MarkdownContent', () => {
  it('外链默认在新标签页安全打开, 锚点跳转保持页内导航', () => {
    const markup = renderToStaticMarkup(
      <MarkdownContent content={'查看 [官方文档](https://example.com/docs) 或 [跳至章节](#details)'} />,
    );
    expect(markup).toContain('<a href="https://example.com/docs" target="_blank" rel="noopener noreferrer">官方文档</a>');
    expect(markup).toContain('<a href="#details">跳至章节</a>');
  });

  it('按需检测数学语法标记', () => {
    expect(hasMathSyntax('普通 Markdown 文本')).toBe(false);
    expect(hasMathSyntax('行内公式 $E = mc^2$')).toBe(true);
    expect(hasMathSyntax('$$\nx + y = z\n$$')).toBe(true);
  });

  it('流式分块仅切分已闭合顶级块且不打断代码块与公式块', () => {
    const multi = splitStreamingMarkdownBlocks('第一段内容。\n\n第二段内容。\n\n正在输出');
    expect(multi).toEqual({
      stable: ['第一段内容。', '第二段内容。'],
      tail: '正在输出',
    });

    const openFence = splitStreamingMarkdownBlocks('前缀。\n\n```ts\nconst a = 1;\n\nconst b = 2;');
    expect(openFence).toEqual({
      stable: ['前缀。'],
      tail: '```ts\nconst a = 1;\n\nconst b = 2;',
    });

    const closedFence = splitStreamingMarkdownBlocks('```ts\nconst a = 1;\n\nconst b = 2;\n```\n\n尾段');
    expect(closedFence).toEqual({
      stable: ['```ts\nconst a = 1;\n\nconst b = 2;\n```'],
      tail: '尾段',
    });

    const mathBlock = splitStreamingMarkdownBlocks('$$\na = 1\n\nb = 2\n$$\n\n总结');
    expect(mathBlock).toEqual({
      stable: ['$$\na = 1\n\nb = 2\n$$'],
      tail: '总结',
    });

    const refLink = splitStreamingMarkdownBlocks('参见 [文档][ref]\n\n[ref]: https://example.com');
    expect(refLink).toEqual({
      stable: [],
      tail: '参见 [文档][ref]\n\n[ref]: https://example.com',
    });
  });

  it('流式分段渲染输出完整结构', () => {
    const markup = renderToStaticMarkup(
      <MarkdownContent streaming content={'第一段\n\n第二段 [外链](https://example.com)'} />,
    );
    expect(markup).toContain('<p>第一段</p>');
    expect(markup).toContain('<a href="https://example.com" target="_blank" rel="noopener noreferrer">外链</a>');
  });
});
