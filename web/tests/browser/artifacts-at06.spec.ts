import { availabilityButton, availabilityEditor, saveAvailability, expectAvailability } from './availability-actions';
import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import {installArtifacts,typesTable,chooseArtifactScope} from './artifacts-fixture';
import {artifactDeferred} from '../fixtures/artifacts-api';
const toggle=(page:import('@playwright/test').Page)=>availabilityButton(page,'Quarterly brief');
const dialog=(page:import('@playwright/test').Page)=>availabilityEditor(page);
async function tenant(page:import('@playwright/test').Page){await page.goto('/configuration/artifacts');await chooseArtifactScope(page,'tenant');}
test('local/artifact-type.availability.confirm',{ tag: '@viewport-matrix' }, async({page})=>{const api=await installArtifacts(page);await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await expect(dialog(page)).toContainText('Quarterly brief');await expect(dialog(page)).toContainText('Existing agent assignments remain in place.');await expect(dialog(page)).toContainText('tenant');expect(api.commands).toHaveLength(0);await expect(dialog(page).getByRole('switch')).toBeChecked();for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:844});await expect(dialog(page)).toBeInViewport();if(process.env.ARTIFACTS_SHOTS)await page.screenshot({path:`${process.env.ARTIFACTS_SHOTS}/at06-${width}.png`});}});
test('local/artifact-type.availability.cancel',async({page})=>{const api=await installArtifacts(page);await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await dialog(page).getByRole('button',{name:'Cancel',exact:true}).click();await expect(dialog(page)).toHaveCount(0);await expectAvailability(toggle(page), true);expect(api.commands).toHaveLength(0);});
test('local/artifact-type.availability.toggle',async({page})=>{const api=await installArtifacts(page);await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await saveAvailability(page);await expectAvailability(toggle(page), false);expect(api.commands).toHaveLength(1);expect(api.commands[0]).toMatchObject({mode:'tenant',id:'type-user',available:false});expect(api.types.find(t=>t.id==='type-user')?.available).toBe(false);await page.reload();await expectAvailability(toggle(page), false);});
test('local/artifact-type.availability.scope',async({page})=>{const api=await installArtifacts(page);await page.goto('/configuration/artifacts');await chooseArtifactScope(page,'support');await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await expect(dialog(page)).toContainText('Support');await saveAvailability(page);await expectAvailability(toggle(page), false);expect(api.commands[0]).toMatchObject({mode:'scope',id:'type-user',available:false,binding:{resource_type:'artifact_type',resource_id:'type-user',binding_action:'remove',binding_document:{enabled:false},provider_id:'demo',scope_type:'team',scope_id:'support'}});expect(api.types.find(t=>t.id==='type-user')?.available).toBe(true);await page.reload();await chooseArtifactScope(page,'support');await expectAvailability(toggle(page), false);});
test('local/artifact-type.availability.error',async({page})=>{const api=await installArtifacts(page);api.failures.set('availability',422);await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await saveAvailability(page);await expect(page.getByRole('alert')).toContainText('Couldn’t update artifact availability.');expect(api.commands).toHaveLength(0);api.failures.clear();await page.getByRole('button',{name:'Retry loading artifact types',exact:true}).click();await expectAvailability(toggle(page), true);expect(api.commands).toHaveLength(0);});
test('local/artifact-type.availability.sync',async({page})=>{const api=await installArtifacts(page);await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await saveAvailability(page);await expectAvailability(toggle(page), false);await page.getByRole('button',{name:'View Quarterly brief details',exact:true}).click();await expect(page.locator('acorn-panel[label="Artifact type details"]')).toContainText('Summarize renewal risks.');expect(api.calls.filter(c=>c.view==='type').every(c=>c.url.searchParams.get('id')==='type-user')).toBe(true);});
test('availability updates the filtered catalog and restores focus when the row leaves', async ({ page }) => {
 await installArtifacts(page);
 await tenant(page);
 const filters = page.getByRole('group', { name: 'Filter artifact types', exact: true });
 await filters.getByRole('button', { name: 'Availability', exact: true }).click();
 await page.getByRole('option', { name: 'Available', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(typesTable(page).locator('tbody tr')).toHaveCount(3);
 await toggle(page).click();
 await saveAvailability(page);
 await expect(dialog(page)).toHaveCount(0);
 await expect(typesTable(page).locator('tbody tr')).toHaveCount(2);
 await expect(toggle(page)).toHaveCount(0);
 await expect(page.getByRole('region', { name: 'Registered artifact types' })
   .getByRole('heading', { name: 'Artifacts', exact: true })).toBeFocused();
 await filters.getByRole('button', { name: 'Remove Availability filter', exact: true }).click();
 await expectAvailability(toggle(page), false);
});
test('local/artifact-type.availability.concurrent',async({page})=>{const api=await installArtifacts(page),hold=artifactDeferred();api.beforeWrite=()=>hold.promise;await tenant(page);await expect(toggle(page)).toBeVisible({timeout:2000});await toggle(page).click();await dialog(page).getByRole('switch').click();const confirm=dialog(page).getByRole('button',{name:'Save',exact:true});await confirm.dblclick();await expect(toggle(page)).toBeDisabled();await expect(dialog(page)).toBeHidden();expect(api.calls.filter(c=>c.view==='availability')).toHaveLength(1);hold.resolve();await expectAvailability(toggle(page), false);expect(api.commands).toHaveLength(1);});
test('AT06 manual preview: availability is session-local and does not require a backend',async({page})=>{await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});await page.goto('/configuration/artifacts');await expect(typesTable(page).locator('tbody tr')).toHaveCount(3);await toggle(page).click();await saveAvailability(page);await expectAvailability(toggle(page), false);await page.reload();await expectAvailability(toggle(page), true);});
