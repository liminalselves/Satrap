import type { Service } from '@/api/contracts';
import type { Tone } from '@/components/kit';
import type { ApiSessionState } from '@/stores/useApiSessionStore';
import type { BackendOperation, BackendRunState } from '@/stores/useBackendStore';
import type { ServiceSample } from '@/stores/useServiceHealthStore';

export interface ServiceHealthRowStatus {
  tone: Tone;
  label: string;
  live: boolean;
  mutedDot: boolean;
  showRtt: boolean;
  detail?: string;
}

const OPERATION_LABELS: Record<BackendOperation, string> = {
  start: '启动中',
  stop: '停止中',
  restart: '重启中',
};

/**
 * 综合会话建立状态、健康采样与后端运行态, 区分「后端未运行」与「服务出错 / 连接失败」
 */
export function resolveServiceHealthRow(
  serviceId: Service,
  session: ApiSessionState | undefined,
  sample: ServiceSample | undefined,
  backend: { runState: BackendRunState; operation: BackendOperation | null },
): ServiceHealthRowStatus {
  const detail = session?.error || sample?.error || undefined;

  if (serviceId === 'backend') {
    if (backend.operation) {
      return {
        tone: 'orange',
        label: OPERATION_LABELS[backend.operation],
        live: true,
        mutedDot: false,
        showRtt: false,
      };
    }
    if (backend.runState === 'stopped') {
      return {
        tone: 'neutral',
        label: '未运行',
        live: false,
        mutedDot: true,
        showRtt: false,
      };
    }
  }

  if (session?.state === 'password_required') {
    return {
      tone: 'orange',
      label: '需要密码',
      live: false,
      mutedDot: false,
      showRtt: false,
      detail,
    };
  }

  if (session?.state === 'ready') {
    if (sample?.health?.healthy === false || sample?.error) {
      return {
        tone: 'red',
        label: '服务出错',
        live: false,
        mutedDot: false,
        showRtt: false,
        detail: sample?.error || '健康检查报告运行异常',
      };
    }
    return {
      tone: 'green',
      label: '已连接',
      live: false,
      mutedDot: false,
      showRtt: true,
    };
  }

  if (!session || session.state === 'checking') {
    return {
      tone: 'orange',
      label: '连接中',
      live: true,
      mutedDot: false,
      showRtt: false,
    };
  }

  if (session.errorKind === 'http') {
    return {
      tone: 'red',
      label: '服务出错',
      live: false,
      mutedDot: false,
      showRtt: false,
      detail,
    };
  }

  if (session.errorKind === 'timeout') {
    return {
      tone: 'red',
      label: '连接超时',
      live: false,
      mutedDot: false,
      showRtt: false,
      detail,
    };
  }

  return {
    tone: 'red',
    label: '连接失败',
    live: false,
    mutedDot: false,
    showRtt: false,
    detail,
  };
}
