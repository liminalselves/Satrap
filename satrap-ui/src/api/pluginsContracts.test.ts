import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { controlClient } from './control';
import { pluginHealthApi } from './contracts';

vi.mock('./control', () => ({ controlClient: { get: vi.fn() } }));
vi.mock('./contracts', () => ({ pluginHealthApi: { list: vi.fn() } }));

const pluginFixture = (name = 'demo') => ({
  name,
  version: '1.0.0',
  description: 'desc',
  author: 'satrap',
  source: 'builtin' as const,
  config_schema: {},
  capabilities: { tools: {}, skills: {}, mcp: {}, handlers: {}, commands: {} },
  usage_count: 1,
  edictum_configs: [],
  chat_enabled: true,
  execution_enabled: true,
  host_revision: 1,
  health: {
    state: 'healthy' as const,
    reason: 'ok' as const,
    as_of: 123,
    coverage: { complete: true, expected_services: ['Chat'], sources: [{ service: 'Chat', state: 'available' as const, as_of: 123 }] },
    instances: [],
  },
});

const versionsPayload = (token = 'v1') => ({
  ok: true,
  resources: {
    plugin_catalog: { change_token: token, state: 'available' },
    edictum_configs: { change_token: token, state: 'available' },
    chat_plugins: { change_token: token, state: 'available' },
  },
});

describe('pluginCatalogHealthRead', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.resetAllMocks();
  });

  it('冷启动通过单次 /config/snapshot?resource=plugin_catalog&include=health 读取目录与健康, 热读取只探测一次版本', async () => {
    const plugins = [pluginFixture('alpha')];
    vi.mocked(controlClient.get).mockImplementation(async (url, config) => {
      if (url === '/config/snapshot') {
        expect(config?.params).toEqual({ resource: 'plugin_catalog', include: 'health' });
        return { data: { data: plugins, versions: versionsPayload('t1').resources } };
      }
      if (url === '/config/versions') {
        return { data: versionsPayload('t1') };
      }
      throw new Error(`unexpected GET ${url}`);
    });

    const { pluginCatalogHealthRead } = await import('./pluginsContracts');
    const first = await pluginCatalogHealthRead.read();
    expect(first).toEqual(plugins);
    expect(controlClient.get).toHaveBeenCalledTimes(1);
    expect(pluginHealthApi.list).not.toHaveBeenCalled();

    const second = await pluginCatalogHealthRead.read();
    expect(second).toBe(first);
    expect(controlClient.get).toHaveBeenCalledTimes(2);
    expect(controlClient.get).toHaveBeenLastCalledWith('/config/versions', expect.objectContaining({
      params: { resources: 'chat_plugins,edictum_configs,plugin_catalog' },
    }));
  });

  it('当 /config/snapshot 返回 404 时自动回退到 /config/versions + /config/plugins?include=health', async () => {
    const plugins = [pluginFixture('legacy')];
    vi.mocked(controlClient.get).mockImplementation(async (url) => {
      if (url === '/config/snapshot') {
        throw new AxiosError('Not Found', 'ERR_BAD_REQUEST', {} as InternalAxiosRequestConfig, undefined, {
          status: 404, statusText: 'Not Found', headers: {}, config: {} as InternalAxiosRequestConfig, data: {},
        });
      }
      if (url === '/config/versions') {
        return { data: versionsPayload('t2') };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    vi.mocked(pluginHealthApi.list).mockResolvedValue({ plugins });

    const { pluginCatalogHealthRead } = await import('./pluginsContracts');
    const result = await pluginCatalogHealthRead.read();
    expect(result).toEqual(plugins);
    expect(pluginHealthApi.list).toHaveBeenCalledTimes(1);
    expect(controlClient.get).toHaveBeenCalledWith('/config/versions', expect.anything());
  });
});
