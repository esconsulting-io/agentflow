import { startupStatus } from "./startup-status";
import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import {installModelAccess,providers,openModels,external, keyMode} from './model-access-fixture';
import {modelAccessDeferred} from '../fixtures/model-access-api';

test('local/model.page.open',async({page})=>{
 const api=await installModelAccess(page);await page.goto('/configuration/agents');await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Model Access',exact:true}).click();
 await expect(page.getByRole('heading',{name:'Model Access',exact:true, level: 1})).toBeVisible();await expect(providers(page)).toBeVisible();expect(api.calls.some(c=>c.view==='config')).toBe(true);
 const reads=api.calls.filter(c=>c.view==='config'||c.view==='catalog').length;api.host.state='target-selection';await page.reload();await expect(page.getByText('Choose a workspace before loading model settings.',{exact:true})).toBeVisible();expect(api.calls.filter(c=>c.view==='config'||c.view==='catalog')).toHaveLength(reads);
});
test('local/model.settings.loading',async({page})=>{
 const api=await installModelAccess(page),pending=modelAccessDeferred();
 await openModels(page);await expect(providers(page)).toBeVisible();
 api.beforeRead=view=>view==='catalog'?pending.promise:Promise.resolve();
 try {
  const catalogRequested=page.waitForRequest('**/demo/model-access.json?view=catalog');
  await page.reload({waitUntil:'domcontentloaded'});await catalogRequested;
  await expect(startupStatus(page)).toBeVisible();
  await expect(page.locator('.startup-destination')).toHaveCSS('clip-path','inset(50%)');
  await expect(providers(page)).toHaveCount(0);
  await expect(page.getByText('No supported models are available.',{exact:true})).toHaveCount(0);
 } finally { pending.resolve(); }
 await expect(providers(page)).toBeVisible();
 await expect(startupStatus(page)).toHaveCount(0);
 await expect(page.getByText('Loading model access…',{exact:true})).toHaveCount(0);
});

test('Model Access shows one loading state before all settings are ready', async ({ page }) => {
 const api = await installModelAccess(page), pending = modelAccessDeferred();
 api.beforeRead = view => view === 'catalog' ? pending.promise : Promise.resolve();
 await page.goto('/configuration/agents');
 try {
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Model Access', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Loading model access…' })).toHaveCount(1);
  await expect(page.locator('acorn-view-result acorn-loading-indicator')).toBeVisible();
  await expect(providers(page)).toHaveCount(0);
 } finally { pending.resolve(); }
 await expect(page.getByRole('tablist', { name: 'Model Access settings' })).toHaveCount(0);
 await expect(page.getByRole('region', { name: 'Model source settings' })).toBeVisible();
 await expect(providers(page)).toBeVisible();
 await expect(page.getByRole('region', { name: 'Embedding settings' })).toBeVisible();
});

test('Model Access can retry a failed settings read by keyboard and restores focus to the settings', async ({ page }) => {
 const api = await installModelAccess(page);
 api.failure.set('catalog', 503);
 await page.goto('/configuration/agents');
 await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Model Access', exact: true }).click();
 const retry = page.getByRole('button', { name: 'Retry model access', exact: true });
 await expect(retry).toBeVisible();
 await expect(providers(page)).toHaveCount(0);
 api.failure.delete('catalog');
 await retry.press('Enter');
 await expect(providers(page)).toBeVisible();
 await expect(page.getByRole('form', { name: 'Model credential source' })).toBeFocused();
});

test('fast Model Access reload skips the startup logo', async ({ page }) => {
  const api = await installModelAccess(page);
  await openModels(page);
  await expect(providers(page)).toBeVisible();

  const time = new Date('2026-01-01T00:00:00Z');
  await page.clock.install({ time });
  await page.clock.pauseAt(new Date(time.getTime() + 1000));
  const catalog = modelAccessDeferred();
  api.beforeRead = view => view === 'catalog' ? catalog.promise : Promise.resolve();
  try {
    const requested = page.waitForRequest('**/demo/model-access.json?view=catalog');
    await page.reload({ waitUntil: 'domcontentloaded' });
    await requested;
    await page.clock.runFor(399);
    await expect(startupStatus(page)).toHaveCount(0);
  } finally {
    catalog.resolve();
  }
  await expect(providers(page)).toBeVisible();
  await page.clock.runFor(400);
  await expect(startupStatus(page)).toHaveCount(0);
});
test('local/model.settings.load',async({page})=>{
 const api=await installModelAccess(page);await openModels(page);await expect(providers(page).locator('tbody tr')).toHaveCount(5);await expect(keyMode(page)).toHaveText('Platform keys');
 expect(api.calls.filter(c=>c.view==='config'||c.view==='catalog').map(c=>c.view).sort()).toEqual(['catalog','config']);
});
test('local/model.settings.retry',async({page})=>{
 const api=await installModelAccess(page);api.failure.set('config',503);await openModels(page);await expect(page.getByRole('alert')).toContainText('Couldn’t load model access.');api.failure.clear();api.config.mode='byo';await page.getByRole('button',{name:'Retry model access',exact:true}).click();await expect(providers(page)).toBeVisible();await expect(keyMode(page)).toHaveText('Bring your own keys');
 for(const view of ['config','catalog']){api.malformed.add(view);await page.reload();await expect(page.getByRole('alert')).toContainText('Couldn’t load model access.');api.malformed.clear();await page.getByRole('button',{name:'Retry model access',exact:true}).click();await expect(providers(page)).toBeVisible();}
});
test('local/model.permissions.read-only',async({page})=>{
 const api=await installModelAccess(page);api.host.canManageTenant=false;await openModels(page);await expect(page.getByText('Contact an admin to manage organization model providers.',{exact:true})).toBeVisible();await expect(providers(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'Save settings',exact:true})).toHaveCount(0);
 api.host.canManageTenant=null;await page.reload();await expect(page.getByText('Contact an admin to manage organization model providers.',{exact:true})).toBeVisible();await expect(providers(page)).toHaveCount(0);api.host.canManageTenant=true;await page.reload();await expect(providers(page)).toBeVisible();
});
test('local/model.providers.overview',async({page})=>{
 const api=await installModelAccess(page);await openModels(page);await expect(providers(page).getByRole('columnheader')).toHaveText(['Name','Access','Models']);await expect(providers(page).getByRole('row',{name:/OpenAI/})).toContainText('On');api.config.mode='byo';await page.reload();await expect(providers(page).getByRole('columnheader')).toHaveText(['Name','Key','Models']);await expect(providers(page).getByRole('row',{name:/OpenAI/})).toContainText('Saved');await expect(providers(page).getByRole('row',{name:/Anthropic/})).toContainText('Missing');
});
test('local/model.external-keys.review',async({page})=>{
 const api=await installModelAccess(page);api.config.mode='byo';await openModels(page);await expect(external(page).getByRole('columnheader')).toHaveText(['Provider','Tenant key','Platform key']);await expect(external(page).locator('tbody tr')).toHaveCount(3);await expect(external(page).getByRole('row',{name:/Maps/})).toContainText('Missing');expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/model.providers.sort',{ tag: '@viewport-matrix' }, async({page})=>{
 await installModelAccess(page);await openModels(page);const table=providers(page);await table.getByRole('button',{name:'Sort by Name',exact:true}).click();await expect(table.getByRole('columnheader',{name:'Sort by Name',exact:true})).toHaveAttribute('aria-sort','ascending');await expect(table.locator('tbody th').first()).toContainText('Amazon Bedrock');await table.getByRole('button',{name:'Sort by Name',exact:true}).press('Enter');await expect(table.locator('tbody th').first()).toContainText('xAI');
 for(const label of ['Access','Models']){await table.getByRole('button',{name:`Sort by ${label}`,exact:true}).click();await expect(table.getByRole('columnheader',{name:`Sort by ${label}`,exact:true})).toHaveAttribute('aria-sort','ascending');}
 for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:width===390?844:1000});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await table.getByRole('button',{name:'Sort by Models',exact:true}).scrollIntoViewIfNeeded();await expect(table.getByRole('button',{name:'Sort by Models',exact:true})).toBeInViewport();if(process.env.MODEL_ACCESS_SHOTS)await page.screenshot({path:`${process.env.MODEL_ACCESS_SHOTS}/ma01-${width}.png`});}
});
