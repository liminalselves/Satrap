import { describe, expect, it } from 'vitest';
import type { ServiceHealth } from '@/api/contracts';
import type { ServiceSample } from '@/stores/useServiceHealthStore';
import { resolveServiceHealthRow } from './serviceHealthStatus';

function makeHealth(overrides: Partial<ServiceHealth> = {}): ServiceHealth {
  return {
    service: 'backend',
    running: true,
    healthy: true,
    runtime_id: 'rt-1',
    pid: 1234,
    started_at: 1000,
    uptime_seconds: 10,
    generated_at: 1010,
    python: '3.13',
    platform: 'win32',
    version: '0.2.0',
    revision: null,
    ...overrides,
  };
}

function makeSample(overrides: Partial<ServiceSample> = {}): ServiceSample {
  return {
    health: null,
    rtt_ms: null,
    error: null,
    checked_at: null,
    checking: false,
    ...overrides,
  };
}

describe('resolveServiceHealthRow', () => {
  it('后端明确处于停止态时返回中性未运行, 不误报连接失败', () => {
    const result = resolveServiceHealthRow(
      'backend',
      { state: 'error', errorKind: 'network', error: 'Failed to fetch' },
      makeSample({ error: '连接拒绝' }),
      { runState: 'stopped', operation: null },
    );

    expect(result).toEqual({
      tone: 'neutral',
      label: '未运行',
      live: false,
      mutedDot: true,
      showRtt: false,
    });
  });

  it('后端启停操作中返回对应过渡态', () => {
    const result = resolveServiceHealthRow(
      'backend',
      { state: 'error', errorKind: 'network' },
      undefined,
      { runState: 'stopped', operation: 'start' },
    );

    expect(result.tone).toBe('orange');
    expect(result.label).toBe('启动中');
    expect(result.live).toBe(true);
  });

  it('正常就绪且健康时返回已连接并允许展示延迟', () => {
    const result = resolveServiceHealthRow(
      'control',
      { state: 'ready' },
      makeSample({ health: makeHealth({ service: 'control', healthy: true }), rtt_ms: 14 }),
      { runState: 'stopped', operation: null },
    );

    expect(result).toEqual({
      tone: 'green',
      label: '已连接',
      live: false,
      mutedDot: false,
      showRtt: true,
    });
  });

  it('会话就绪但健康接口报错或返回不健康时显示服务出错', () => {
    const unhealthy = resolveServiceHealthRow(
      'chat',
      { state: 'ready' },
      makeSample({ health: makeHealth({ service: 'chat', healthy: false }) }),
      { runState: 'running', operation: null },
    );
    expect(unhealthy.tone).toBe('red');
    expect(unhealthy.label).toBe('服务出错');

    const sampleError = resolveServiceHealthRow(
      'backend',
      { state: 'ready' },
      makeSample({ error: 'HTTP 500' }),
      { runState: 'running', operation: null },
    );
    expect(sampleError.tone).toBe('red');
    expect(sampleError.label).toBe('服务出错');
    expect(sampleError.detail).toBe('HTTP 500');
  });

  it('区分 HTTP 出错、连接超时与网络连接失败', () => {
    const httpErr = resolveServiceHealthRow(
      'chat',
      { state: 'error', errorKind: 'http', status: 502, error: 'HTTP 502' },
      undefined,
      { runState: 'running', operation: null },
    );
    expect(httpErr.label).toBe('服务出错');
    expect(httpErr.detail).toBe('HTTP 502');

    const timeoutErr = resolveServiceHealthRow(
      'backend',
      { state: 'error', errorKind: 'timeout', error: '请求超时' },
      undefined,
      { runState: 'running', operation: null },
    );
    expect(timeoutErr.label).toBe('连接超时');

    const networkErr = resolveServiceHealthRow(
      'backend',
      { state: 'error', errorKind: 'network', error: 'Failed to fetch' },
      undefined,
      { runState: 'unknown', operation: null },
    );
    expect(networkErr.label).toBe('连接失败');
  });
});
