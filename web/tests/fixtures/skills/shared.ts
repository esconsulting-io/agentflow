import { expect, test, type Page } from '@playwright/test';

const browserErrors=new WeakMap<Page,string[]>();
export async function captureSkillsBrowserErrors(page:Page){
  if(browserErrors.has(page))return;
  const errors:string[]=[];browserErrors.set(page,errors);page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(()=>{const errors:string[]=[];Object.assign(window,{skillsBrowserErrors:errors});window.addEventListener('error',event=>errors.push(event.message));});
}
test.afterEach(async({page})=>{
  if(!browserErrors.has(page))return;
  expect(browserErrors.get(page),'uncaught Skills browser errors').toEqual([]);
  expect(await page.evaluate(()=>(window as unknown as {skillsBrowserErrors:string[]}).skillsBrowserErrors),'window Skills browser errors').toEqual([]);
});

export const skillRecords = [
  { id: 'skill-B', name: 'meeting-notes', description: 'Summarize meetings', source: 'User', tags: ['productivity'], agents: ['Meeting assistant'], available: false, scopeLabel: 'Tenant default' },
  { id: 'skill-System', name: 'system-planning', description: 'Built-in planning', source: 'System', tags: [], agents: [], available: true, scopeLabel: 'Tenant default' },
  { id: 'skill-A', name: 'appointment-scheduling', description: 'Plan appointments', source: 'User', tags: ['scheduling'], agents: ['MainAgent'], available: true, scopeLabel: 'Department override' },
];

export async function installSkills(page: Page) {
  await captureSkillsBrowserErrors(page);
  const api = {
    records: structuredClone(skillRecords),
    failures: 0,
    reads: [] as URL[],
    writes: [] as string[],
    beforeRead: async () => {},
  };
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  page.on('request', request => { if (!['GET', 'HEAD'].includes(request.method())) api.writes.push(request.url()); });
  await page.route('**/demo/catalogs/skills.json*', async route => {
    if(new URL(route.request().url()).searchParams.get('view')==='effective'){await route.fulfill({json:structuredClone(api.records)});return;}
    api.reads.push(new URL(route.request().url()));
    await api.beforeRead();
    if (api.failures > 0) {
      api.failures--;
      await route.fulfill({ status: 503, body: 'Explicit Skills fixture failure' });
    } else await route.fulfill({ json: structuredClone(api.records) });
  });
  return api;
}
