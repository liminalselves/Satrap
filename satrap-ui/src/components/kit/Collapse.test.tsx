import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { Collapse } from '@/components/kit';
import { usePresence } from '@/hooks/usePresence';

function PresenceProbe({ open }: { open: boolean }) {
  const { mounted, state } = usePresence(open, 180);
  if (!mounted) return null;
  return <div data-presence={state}>内容</div>;
}

describe('Collapse', () => {
  it('在展开与收起态正确输出 data-open 与 aria-hidden', () => {
    const openHtml = renderToStaticMarkup(
      <Collapse open>
        <p>可见清单</p>
      </Collapse>,
    );
    expect(openHtml).toContain('collapse-grid');
    expect(openHtml).toContain('collapse-inner');
    expect(openHtml).toContain('data-open="1"');
    expect(openHtml).toContain('aria-hidden="false"');
    expect(openHtml).toContain('可见清单');

    const closedHtml = renderToStaticMarkup(
      <Collapse open={false}>
        <p>已收起清单</p>
      </Collapse>,
    );
    expect(closedHtml).toContain('data-open="0"');
    expect(closedHtml).toContain('aria-hidden="true"');
  });
});

describe('usePresence', () => {
  it('在服务端渲染时根据 open 决定是否挂载并返回状态', () => {
    expect(renderToStaticMarkup(<PresenceProbe open={false} />)).toBe('');
    const openHtml = renderToStaticMarkup(<PresenceProbe open />);
    expect(openHtml).toContain('data-presence="open"');
  });
});
