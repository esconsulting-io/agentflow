import { expect, type Page } from '@playwright/test';
import { installMentionSaves } from './mentions-mn04-fixture';
import { mentionPanel, openMention } from './mentions-mn02-fixture';
export interface SearchRequest { id: string; query: string; limit: string; context: string; method: string }
export async function installMentionSearch(page: Page) {
  const api = await installMentionSaves(page);
  Object.assign(api.data.host, { canSearch: true });
  const requests: SearchRequest[] = [];
  const search = {
    before: async (_request: SearchRequest) => {},
    response: (_request: SearchRequest): unknown => [{ id: 'opt-17', name: 'Alpha', subtitle: '  First option  ' }, { id: 'opt-29', name: 'Beta', subtitle: '   ' }],
    fail: false,
  };
  await page.route('**/*mentions-preview*.json*', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('view') !== 'search') { await route.fallback(); return; }
    const request = { id: url.searchParams.get('id') ?? '', query: url.searchParams.get('query') ?? '', limit: url.searchParams.get('limit') ?? '', context: url.searchParams.get('context') ?? '', method: route.request().method() };
    requests.push(structuredClone(request));
    const snapshot = structuredClone(search.response(request)), failed = search.fail;
    await search.before(request);
    await route.fulfill(failed ? { status: 503, body: 'Explicit provider fixture failure' } : { json: { search: snapshot } }).catch(() => {});
  });
  return { ...api, requests, search };
}
const searchPanel = (page: Page) => page.locator('acorn-panel[label="Mention test"]');
export const searchLauncher = (page: Page) => mentionPanel(page).getByRole('button', { name: 'Open mention search test', exact: true });
export const searchSection = (page: Page) => searchPanel(page).getByRole('region', { name: 'Test search', exact: true });
export const searchQuery = (page: Page) => searchSection(page).getByRole('searchbox', { name: 'Search mention options', exact: true });
export async function launchSearch(page: Page) {
  await searchLauncher(page).click();
  await expect(searchQuery(page)).toBeVisible();
}
export async function closeSearch(page: Page) {
  await searchPanel(page).getByRole('button', { name: /^(Close mention test|Back to details)$/ }).click();
  await expect(searchSection(page)).toBeHidden();
}
export async function openSearch(page: Page, name = 'Priority') {
  await openMention(page, name);
  await launchSearch(page);
}
export async function runSearch(page: Page, query: string) {
  if (!await searchQuery(page).isVisible()) await launchSearch(page);
  await searchQuery(page).fill(query); await searchSection(page).getByRole('button', { name: 'Search', exact: true }).click();
}
