import { isValidElement, type ComponentPropsWithoutRef, type ReactNode } from 'react';
import { CopyButton } from '@/components/ui/CopyButton';

function extractNodeText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractNodeText).join('');
  if (isValidElement<{ children?: ReactNode }>(node)) return extractNodeText(node.props.children);
  return '';
}

function MarkdownCodeBlock({ children, ...props }: ComponentPropsWithoutRef<'pre'>) {
  const text = extractNodeText(children).replace(/\n$/, '');
  return (
    <div className="markdown-code-block">
      <CopyButton
        text={text}
        title="复制代码"
        className="markdown-code-copy p-1.5"
      />
      <pre {...props}>{children}</pre>
    </div>
  );
}

function MarkdownLink({ href, children, node: _node, ...props }: ComponentPropsWithoutRef<'a'> & { node?: unknown }) {
  const openNewTab = typeof href === 'string' && href.trim().length > 0 && !href.startsWith('#');
  return (
    <a
      href={href}
      {...(openNewTab ? { target: '_blank', rel: 'noopener noreferrer' } : {})}
      {...props}
    >
      {children}
    </a>
  );
}

export const MARKDOWN_COMPONENTS = {
  pre: MarkdownCodeBlock,
  a: MarkdownLink,
};
