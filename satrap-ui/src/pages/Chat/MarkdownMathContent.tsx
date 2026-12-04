import { memo } from 'react';
import ReactMarkdown from 'react-markdown';
import rehypeKatex from 'rehype-katex';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import 'katex/dist/katex.min.css';
import { MARKDOWN_COMPONENTS } from './MarkdownComponents';

const MATH_REMARK_PLUGINS = [remarkGfm, remarkMath];
const MATH_REHYPE_PLUGINS = [rehypeKatex];

const MarkdownMathContent = memo(function MarkdownMathContent({ content }: { content: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={MATH_REMARK_PLUGINS}
      rehypePlugins={MATH_REHYPE_PLUGINS}
      components={MARKDOWN_COMPONENTS}
    >
      {content}
    </ReactMarkdown>
  );
});

export default MarkdownMathContent;
