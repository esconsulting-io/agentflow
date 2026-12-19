import {kbFileWire,kbChunkWire} from '../fixtures/sdk3-contract.ts';
import type { Page } from '@playwright/test';
import { expectActionMenuIcons } from './table-actions';
import { knowledgeBasesApi } from '../fixtures/knowledge-bases-api';
export async function installKnowledgeBases(page: Page) {
  const api = knowledgeBasesApi();
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.route('**/demo/catalogs/knowledge-bases.json*', async route => {
    const url = new URL(route.request().url());
    api.calls.push({ url, method: route.request().method() });
    if (url.searchParams.get('view') === 'host') {
      await route.fulfill({ json: { host: structuredClone(api.host) } });return;
    }
    const view = url.searchParams.get('view'), id = url.searchParams.get('id') ?? '';
    if (view) {
      let value = structuredClone(view === 'detail' ? api.details.get(id) : view === 'files' ? api.files.get(id) : api.contents.get(id));
      if(view==='files'&&Array.isArray(value))value=value.map(kbFileWire);if(view==='content'&&value&&typeof value==='object')value={filter:{source_file:null},...value,chunks:((value as {chunks?:Record<string,unknown>[]}).chunks??(value as {content?:Record<string,unknown>[]}).content??[]).map(kbChunkWire)};
      const failure = api.failures.get(`${view}:${id}`);await api.beforeView(view, id);
      await route.fulfill(failure || value === undefined ? { status: failure ?? 404, body: 'Unavailable' } : { json: { [view]: value } });return;
    }
    const scopeId = url.searchParams.get('scopeId') ?? 'tenant';
    const records = api.read(scopeId), failure = api.failure, malformed = api.malformed;
    await api.beforeRead(scopeId);
    if (failure) await route.fulfill({ status: failure, body: 'Unavailable' });
    else await route.fulfill({ json: url.searchParams.has('include_unavailable') ? { records: malformed ? [{ id: 'invalid' }] : records } : malformed ? [{ id: 'invalid' }] : records });
  });
  return api;
}
export const listCalls = (api: ReturnType<typeof knowledgeBasesApi>) => api.calls.filter(call => call.url.searchParams.get('view') !== 'host');

export const knowledgeBaseAction = (page: Page, name: string, action: 'Reindex' | 'Delete') =>
  page.getByRole('row').filter({ has: page.getByRole('button', { name: `Open ${name}`, exact: true }) })
    .getByRole('menuitem', { name: action, exact: true, includeHidden: true });

export async function chooseKnowledgeBaseAction(page: Page, name: string, action: 'Reindex' | 'Delete') {
  await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).press('Enter');
  await expectActionMenuIcons(page.getByRole('menu', { name: `Actions for ${name}`, exact: true }));
  await page.getByRole('menu', { name: `Actions for ${name}`, exact: true }).getByRole('menuitem', { name: action, exact: true }).click();
}
