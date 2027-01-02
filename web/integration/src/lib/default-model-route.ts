import type { ChatModelChoice } from './live-chat.js';

export function defaultModelRoute(id: string | undefined, models: readonly ChatModelChoice[]): string | undefined {
  if (!id?.includes('/') || id.startsWith('openrouter/')) return;
  const configured = models.find(model => model.id === id);
  if (!configured?.disabledReason) return;
  return models.find(model => model.id === 'openrouter/' + id && !model.disabledReason)?.id;
}
