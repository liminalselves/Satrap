import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ThinkDial, clampLevelIndex } from './ThinkDial';

describe('Chat/ThinkDial', () => {
  it('单档位模型时下标恒钳制到 0, 不会越界崩溃', () => {
    expect(clampLevelIndex(0, 1)).toBe(0);
    expect(clampLevelIndex(1, 1)).toBe(0);
    expect(clampLevelIndex(99, 1)).toBe(0);
    expect(clampLevelIndex(-1, 1)).toBe(0);
  });

  it('多档位模型按 [0, count - 1] 钳制', () => {
    expect(clampLevelIndex(-2, 4)).toBe(0);
    expect(clampLevelIndex(2, 4)).toBe(2);
    expect(clampLevelIndex(5, 4)).toBe(3);
  });

  it('仅有 default + 单一显式档位时可正常渲染触发器', () => {
    const options = [
      { value: 'default', label: '默认' },
      { value: 'high', label: '高' },
    ];
    const defaultMarkup = renderToStaticMarkup(<ThinkDial value="default" options={options} onChange={() => undefined} />);
    expect(defaultMarkup).toContain('思考强度: 默认');
    const highMarkup = renderToStaticMarkup(<ThinkDial value="high" options={options} onChange={() => undefined} />);
    expect(highMarkup).toContain('思考强度: 高');
  });
});
