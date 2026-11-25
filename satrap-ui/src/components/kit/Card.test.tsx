import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { Card } from './Card';

describe('components/kit/Card', () => {
  it('未传 onClick 的 interactive 卡片不输出可聚焦 tabindex, 避免与外层 Link 重复', () => {
    const wrapped = renderToStaticMarkup(<Card interactive>纯外观磁片</Card>);
    expect(wrapped).not.toContain('tabindex');
    expect(wrapped).not.toContain('role="button"');

    const clickable = renderToStaticMarkup(
      <Card interactive onClick={() => undefined}>可点击磁片</Card>,
    );
    expect(clickable).toContain('tabindex="0"');
    expect(clickable).toContain('role="button"');
  });
});
