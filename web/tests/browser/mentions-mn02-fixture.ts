import { expect, type Page } from '@playwright/test';
import { installMentions } from './mentions-fixture';
import { clickSettledClose } from './drawer-actions';

export async function installMentionDetails(page: Page) {
  const api = await installMentions(page);
  const details: Record<string, Record<string, unknown>> = Object.fromEntries(api.data.mention_types.map(type => [type.id, {
    ...type, description: `Saved definition for ${type.label}.`, origin: type.is_system ? 'system' : 'user',
    source_config: type.provider_key === 'static' ? { options: [{ id: 'ch-low', name: 'Low' }, { id: 'ch-high', name: 'High', subtitle: 'Act today' }] } : { object_slug: 'cases', nested: { active: true } },
    display_config: {}, drawer_config: { kind: 'none' }, hover_config: {}, enrichment_config: {}, ref_config: {},
  }]));
  Object.assign(api.data.providers[0], { generic_search_available: true, generic_hydration_available: true, config_schema: { properties: {} } });
  Object.assign(api.data.providers[1], { generic_search_available: false, generic_hydration_available: false, config_schema: { properties: {
    object_slug: { type: 'string', description: 'The saved object.' }, nested: { type: 'object' }, required_missing: { type: 'string' }, optional_missing: { type: 'number' },
  }, required: ['object_slug', 'required_missing'] } });
  const failure = new Map<string, number>(), malformed = new Set<string>();
  const detailApi = { ...api, details, detailFailure: failure, detailMalformed: malformed, beforeDetail: async (_id: string) => {} };
  await page.route('**/*mentions-preview*.json*', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('view') !== 'detail') { await route.fallback(); return; }
    const id = url.searchParams.get('id') ?? '';
    api.calls.push({ view: 'detail', context: url.searchParams.get('context'), enabledOnly: null, method: route.request().method(), id, includeSourceConfig: url.searchParams.get('include_source_config') });
    const snapshot = structuredClone(details[id]);
    await detailApi.beforeDetail(id);
    if (failure.has(id)) await route.fulfill({ status: failure.get(id), body: 'Explicit detail fixture failure' });
    else await route.fulfill({ json: { detail: malformed.has(id) ? { invalid: true } : snapshot } });
  });
  return detailApi;
}
export const mentionPanel = (page: Page) => page.locator('[data-collection-detail="Mention type details"]');
export async function openMention(page: Page, name = 'Priority') {
  const current = mentionPanel(page);
  if (await current.count()) await clickSettledClose(current.getByRole('button', { name: 'Close mention details', exact: true }));
  const launcher = page.getByRole('button', { name: `View ${name} details`, exact: true });
  await expect(launcher).toBeVisible();
  await launcher.press('Enter');
}
