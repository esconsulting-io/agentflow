import { startupStatus } from "./startup-status";
import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import type { Page } from '@playwright/test';
import {installArtifacts,openArtifacts,typesTable,artifactSearch} from './artifacts-fixture';
import {artifactDeferred} from '../fixtures/artifacts-api';
import { clickSettledClose } from './drawer-actions';

async function openArtifactCatalog(page: Page) {
 await openArtifacts(page);
 await expect(page.getByRole('heading', { name: 'Artifacts', exact: true, level: 2 })).toBeVisible({ timeout: 15_000 });
}

test('local/artifact-type.page.open',async({page})=>{
 const api=await installArtifacts(page);await openArtifacts(page);await expect(typesTable(page)).toBeVisible({timeout:15000});
 const reads=api.calls.filter(c=>c.view==='types').length;api.host.state='target-selection';await page.reload();await expect(page.getByText('Choose a workspace before loading artifact types.',{exact:true})).toBeVisible();expect(api.calls.filter(c=>c.view==='types')).toHaveLength(reads);
 for(const state of ['provisioning','verification-error']){api.host.state=state;await page.reload();await expect(state==='provisioning'?page.getByRole('heading',{name:'Preparing workspace…',exact:true}):page.getByText('Couldn’t verify artifact workspace.',{exact:true})).toBeVisible();await expect(typesTable(page)).toHaveCount(0);expect(api.calls.filter(c=>c.view==='types')).toHaveLength(reads);}
});
test('local/artifact-type.catalog.loading',async({page})=>{
 const api=await installArtifacts(page),hold=artifactDeferred();api.beforeRead=view=>view==='types'?hold.promise:Promise.resolve();await openArtifacts(page);
 await expect(startupStatus(page)).toBeVisible();await expect(artifactSearch(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'New artifact',exact:true})).toHaveCount(0);await expect(page.getByText('No artifact types registered',{exact:true})).toHaveCount(0);hold.resolve();await expect(typesTable(page).locator('tbody tr')).toHaveCount(4);
});
test('local/artifact-type.catalog.ready',{ tag: '@viewport-matrix' }, async({page})=>{
 const api=await installArtifacts(page);await page.setViewportSize({width:1440,height:844});await openArtifactCatalog(page);const table=typesTable(page);await expect(table).toBeVisible();await expect(table.getByRole('columnheader')).toHaveText(['Name','Description','Display mode','Source','Available']);await expect(table.locator('tbody tr')).toHaveCount(4);const unavailable=table.getByRole('row',{name:/Risk report/});await expect(unavailable.getByRole('switch',{name:'Make Risk report available',exact:true})).not.toBeChecked();await expect(unavailable.getByRole('cell').last()).toHaveText('');await expect(table.getByRole('row',{name:/fallback_name/})).toContainText('Panel');expect(api.calls.every(c=>c.method==='GET')).toBe(true);
 const record=page.getByRole('button',{name:'View Records table details',exact:true});
 await page.getByRole('link',{name:'Model Access',exact:true}).focus();
 let reached=false;for(let step=0;step<40&&!reached;step++){await page.keyboard.press('Tab');reached=await record.evaluate(node=>node===document.activeElement);}
 expect(reached,'The catalog record is reachable by Tab from workspace navigation').toBe(true);
 await page.keyboard.press('Enter');await expect(page.getByRole('heading',{name:'Records table',exact:true})).toBeVisible();await clickSettledClose(page.getByRole('button',{name:'Close artifact details',exact:true}));
 for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:844});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await expect(artifactSearch(page)).toBeVisible();if(process.env.ARTIFACTS_SHOTS)await page.screenshot({path:`${process.env.ARTIFACTS_SHOTS}/at01-${width}.png`});}
});
test('local/artifact-type.catalog.source',async({page})=>{
 const api=await installArtifacts(page);api.types=['user','custom','tenant','system','unknown'].map((origin,i)=>({...api.types[0],id:`type-${i}`,name:`record_${i}`,label:`Origin ${origin}`,origin,source:origin==='system'?'system':'custom',is_system:i===4?false:true}));await openArtifactCatalog(page);await expect(typesTable(page)).toBeVisible();
 for (const [origin, source] of [['user', 'User'], ['custom', 'User'], ['tenant', 'User'], ['unknown', 'User'], ['system', 'System']]) {
  const row = typesTable(page).getByRole('row', { name: new RegExp(`Origin ${origin}`) });
  const badge = row.getByRole('cell', { name: source, exact: true }).locator('acorn-badge');
  await expect(badge).toHaveCSS('font-size', '13px');
 }
});
test('local/artifact-type.catalog.empty',async({page})=>{const api=await installArtifacts(page);api.types=[];await openArtifactCatalog(page);await expect(page.getByRole('heading',{name:'No artifact types registered',exact:true})).toBeVisible();await expect(page.getByText('Register an artifact type to make it available to agents.',{exact:true})).toBeVisible();});
test('local/artifact-type.catalog.error',async({page})=>{const api=await installArtifacts(page);api.failures.set('types',503);await openArtifactCatalog(page);await expect(page.getByRole('alert')).toContainText('Couldn’t load artifact types.');await expect(page.getByRole('button',{name:'Retry loading artifact types',exact:true})).toBeVisible();await expect(page.getByRole('heading',{name:'No artifact types registered',exact:true})).toHaveCount(0);});
test('local/artifact-type.catalog.retry', async ({ page }) => {
 const api = await installArtifacts(page);
 api.malformed.add('types');
 await openArtifactCatalog(page);
 await expect(page.getByRole('alert')).toContainText('Couldn’t load artifact types.');
 api.malformed.clear();
 api.types[1].label = 'Confirmed fresh type';
 await page.getByRole('button', { name: 'Retry loading artifact types', exact: true }).click();
 await expect(typesTable(page).getByRole('row', { name: /Confirmed fresh type/ })).toBeVisible();
});
test('local/artifact-type.catalog.search',async({page})=>{const api=await installArtifacts(page);await openArtifactCatalog(page);await expect(artifactSearch(page)).toBeVisible();for(const q of ['  QUARTERLY  ','renewal risks','inline','user']){await artifactSearch(page).fill(q);await expect(typesTable(page).getByRole('row',{name:/Quarterly brief/})).toBeVisible();}await artifactSearch(page).fill('  ');await expect(typesTable(page).locator('tbody tr')).toHaveCount(4);expect(api.calls.filter(c=>c.view==='types')).toHaveLength(1);});
test('local/artifact-type.catalog.no-match',async({page})=>{await installArtifacts(page);await openArtifactCatalog(page);await artifactSearch(page).fill('no-matching-type');await expect(page.getByRole('heading',{name:'No matching artifact types',exact:true})).toBeVisible();await expect(page.getByText('Adjust your search to broaden the results.',{exact:true})).toBeVisible();});
test('local/artifact-type.catalog.clear', async ({ page }) => {
 const api = await installArtifacts(page);
 await openArtifactCatalog(page);
 const search = artifactSearch(page);
 await expect(search).toBeVisible();
 await search.fill('no-matching-type');
 await page.getByRole('button', { name: 'Clear search', exact: true }).click();
 await expect(search).toHaveValue('');
 await expect(search).toBeFocused();
 await expect(typesTable(page).locator('tbody tr')).toHaveCount(4);
 expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});

test('main Artifacts filters combine with search and clear together', async ({ page }) => {
 const api = await installArtifacts(page);
 await page.setViewportSize({ width: 1440, height: 900 });
 await openArtifacts(page);
 const table = typesTable(page);
 await page.getByRole('button', { name: /^Show filters\b/ }).click();
 const filters = page.getByRole('group', { name: 'Filter artifact types', exact: true });
 await expect(table.getByRole('columnheader')).toHaveText(['Name', 'Description', 'Display mode', 'Source', 'Available']);

 await filters.getByRole('button', { name: 'Display mode', exact: true }).click();
 await page.getByRole('option', { name: 'Panel', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(table.locator('tbody tr')).toHaveCount(3);

 await filters.getByRole('button', { name: 'Source', exact: true }).click();
 await page.getByRole('option', { name: 'User', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(table.locator('tbody tr')).toHaveCount(2);
 await expect(table.getByRole('row', { name: /Risk report/ })).toBeVisible();

 await filters.getByRole('button', { name: 'Availability', exact: true }).click();
 await page.getByRole('option', { name: 'Unavailable', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(table.getByRole('row', { name: /Risk report/ })).toBeVisible();

 await page.setViewportSize({ width: 390, height: 844 });
 await expect(filters.getByRole('button', { name: 'Display mode: Panel' })).toBeVisible();
 expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
 await artifactSearch(page).fill('quarterly');
 await expect(page.getByRole('heading', { name: 'No matching artifact types', exact: true })).toBeVisible();
 await expect(page.getByText('Try a different search or clear your filters.', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Clear filters', exact: true }).click();
 await expect(artifactSearch(page)).toHaveValue('');
 await expect(table.locator('tbody tr')).toHaveCount(4);

 await filters.getByRole('button', { name: 'Availability', exact: true }).click();
 await page.getByRole('option', { name: 'Unavailable', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(table.locator('tbody tr')).toHaveCount(1);
 await expect(table.getByRole('row', { name: /Risk report/ })).toBeVisible();
 await filters.getByRole('button', { name: 'Remove Availability filter', exact: true }).click();

 await filters.getByRole('button', { name: 'Display mode', exact: true }).click();
 await page.getByRole('option', { name: 'Inline', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(table.locator('tbody tr')).toHaveCount(1);
 await expect(table.getByRole('row', { name: /Quarterly brief/ })).toBeVisible();
 expect(api.calls.filter(call => call.view === 'types')).toHaveLength(1);
});
