import { lazy, memo, Suspense, useMemo } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { MARKDOWN_COMPONENTS } from './MarkdownComponents';
import { hasMathSyntax, splitStreamingMarkdownBlocks } from './markdownBlocks';

const PLAIN_REMARK_PLUGINS = [remarkGfm];
const LazyMarkdownMathContent = lazy(() => import('./MarkdownMathContent'));

const PlainMarkdown = memo(function PlainMarkdown({ content }: { content: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={PLAIN_REMARK_PLUGINS}
      components={MARKDOWN_COMPONENTS}
    >
      {content}
    </ReactMarkdown>
  );
});

const MarkdownBlock = memo(function MarkdownBlock({ content }: { content: string }) {
  if (!hasMathSyntax(content)) {
    return <PlainMarkdown content={content} />;
  }
  return (
    <Suspense fallback={<PlainMarkdown content={content} />}>
      <LazyMarkdownMathContent content={content} />
    </Suspense>
  );
});

const MarkdownContent = memo(function MarkdownContent({
  content,
  streaming = false,
}: {
  content: string;
  streaming?: boolean;
}) {
  const split = useMemo(
    () => (streaming ? splitStreamingMarkdownBlocks(content) : null),
    [content, streaming],
  );

  if (split && split.stable.length > 0) {
    return (
      <div className="markdown-body">
        {split.stable.map((block, index) => (
          <MarkdownBlock key={index} content={block} />
        ))}
        <MarkdownBlock content={split.tail} />
      </div>
    );
  }

  return (
    <div className="markdown-body">
      <MarkdownBlock content={content} />
    </div>
  );
});

export default MarkdownContent;
