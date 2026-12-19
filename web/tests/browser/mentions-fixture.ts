import {expect,test,type Page} from '@playwright/test';

test.afterEach(async({page})=>{
  const errors=await page.evaluate(()=>(window as unknown as {mentionPreviewBrowserErrors?:string[]}).mentionPreviewBrowserErrors);
  if(errors)expect(errors).toEqual([]);
});

export function mentionDeferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}

export function mentionSeed() {
  return {
    host: { state: 'ready', canManageTenant: true },
    mention_types: [
      { id: 'mt-priority-A', key: 'priority', label: 'Priority', description: 'Choose the urgency of a support case.', trigger: '@', icon: 'keyword-tag', icon_color: 'gray', provider_key: 'static', is_enabled: true, is_system: false, locked: false },
      { id: 'mt-account-A', key: 'account', label: 'Account', description: 'Find customer records.', trigger: '#', icon: 'building', icon_color: 'blue', provider_key: 'crm', is_enabled: true, is_system: true, locked: true },
      { id: 'mt-external-A', key: 'crm_case', label: 'Support case', description: 'Find current issues.', trigger: '/', icon: 'task', icon_color: 'green', provider_key: 'crm', is_enabled: false, is_system: false, locked: false },
    ],
    providers: [{ key: 'static', label: 'Manual choices' }, { key: 'crm', label: 'Customer records' }],
  };
}

export async function installMentions(page: Page) {
  await page.addInitScript(()=>{const errors:string[]=[];Object.assign(window,{mentionPreviewBrowserErrors:errors});window.addEventListener('error',event=>errors.push(event.message));});
  const data = mentionSeed();
  const calls: { view: string; context: string | null; enabledOnly: string | null; method: string; id?: string | null; includeSourceConfig?: string | null }[] = [];
  const failure = new Set<string>(), malformed = new Set<string>();
  const api = { data, calls, failure, malformed, beforeRead: async (_view: string) => {} };
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.route('**/*mentions-preview*.json*', async route => {
    const url = new URL(route.request().url()), view = url.searchParams.get('view') ?? 'host';
    calls.push({ view, context: url.searchParams.get('context'), enabledOnly: url.searchParams.get('enabled_only'), method: route.request().method() });
    await api.beforeRead(view);
    if (failure.has(view)) await route.fulfill({ status: 503, body: 'Explicit fixture failure' });
    else await route.fulfill({ json: { [view]: malformed.has(view) ? { invalid: true } : structuredClone(data[view as keyof typeof data]) } });
  });
  return api;
}

export const mentionTable = (page: Page) => page.getByRole('table', { name: 'Mention types', exact: true });
export const mentionQuery = (page: Page) => page.getByRole('searchbox', { name: 'Search mention types', exact: true });
