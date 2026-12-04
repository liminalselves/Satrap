import { chatApi } from './chat';
import { controlClient } from './control';
import type {
  PluginFrontendActionResponse,
  PluginFrontendSlotName,
  PluginFrontendSlotResponse,
} from './types';

export interface PluginFrontendActionPayload {
  action: string;
  params?: Record<string, unknown>;
  slot?: PluginFrontendSlotName;
  conversation?: string;
  model?: string;
}

export const chatPluginFrontendApi = {
  getSlot: (
    slot: PluginFrontendSlotName,
    params?: { conversation?: string; model?: string; plugin?: string },
    signal?: AbortSignal,
  ): Promise<PluginFrontendSlotResponse> => chatApi.getPluginFrontendSlot(slot, params, signal),

  invokeAction: (name: string, body: PluginFrontendActionPayload): Promise<PluginFrontendActionResponse> =>
    chatApi.invokePluginFrontendAction(name, body),
};

export const controlPluginFrontendApi = {
  getSlot: async (
    name: string,
    slot: PluginFrontendSlotName = 'plugin-detail',
    signal?: AbortSignal,
  ): Promise<PluginFrontendSlotResponse> => {
    const response = await controlClient.get<PluginFrontendSlotResponse>(
      `/config/plugins/${encodeURIComponent(name)}/frontend`,
      { params: { slot }, signal },
    );
    return response.data;
  },

  invokeAction: async (name: string, body: PluginFrontendActionPayload): Promise<PluginFrontendActionResponse> => {
    const response = await controlClient.post<PluginFrontendActionResponse>(
      `/config/plugins/${encodeURIComponent(name)}/frontend/action`,
      { slot: 'plugin-detail', ...body },
      { timeout: 60000 },
    );
    return response.data;
  },
};
