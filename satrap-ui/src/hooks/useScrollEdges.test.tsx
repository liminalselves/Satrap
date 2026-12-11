import { describe, expect, it } from 'vitest';
import { computeScrollEdges } from './useScrollEdges';

describe('computeScrollEdges', () => {
  it('内容未溢出时四向均返回 false', () => {
    expect(computeScrollEdges({
      scrollTop: 0,
      scrollHeight: 400,
      clientHeight: 400,
      scrollLeft: 0,
      scrollWidth: 320,
      clientWidth: 320,
    })).toEqual({ top: false, bottom: false, left: false, right: false });
  });

  it('停留在顶部且底部仍有溢出时仅 bottom 为 true', () => {
    expect(computeScrollEdges({
      scrollTop: 0,
      scrollHeight: 900,
      clientHeight: 400,
    })).toEqual({ top: false, bottom: true, left: false, right: false });
  });

  it('滚动到中间位置时 top 与 bottom 均为 true', () => {
    expect(computeScrollEdges({
      scrollTop: 120,
      scrollHeight: 900,
      clientHeight: 400,
    })).toEqual({ top: true, bottom: true, left: false, right: false });
  });

  it('滚动到底部时仅 top 为 true', () => {
    expect(computeScrollEdges({
      scrollTop: 500,
      scrollHeight: 900,
      clientHeight: 400,
    })).toEqual({ top: true, bottom: false, left: false, right: false });
  });

  it('忽略 2px 以内的亚像素与缩放误差', () => {
    expect(computeScrollEdges({
      scrollTop: 2,
      scrollHeight: 900,
      clientHeight: 400,
      scrollLeft: 1.5,
      scrollWidth: 600,
      clientWidth: 598,
    })).toEqual({ top: false, bottom: true, left: false, right: false });
  });

  it('正确计算横向滚动溢出边界', () => {
    expect(computeScrollEdges({
      scrollTop: 0,
      scrollHeight: 200,
      clientHeight: 200,
      scrollLeft: 40,
      scrollWidth: 720,
      clientWidth: 320,
    })).toEqual({ top: false, bottom: false, left: true, right: true });
  });
});
