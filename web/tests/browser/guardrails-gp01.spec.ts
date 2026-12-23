import { availabilityButton, expectAvailability } from './availability-actions';
import {expect,test} from '@playwright/test';
import {installGuardrails,guardrailsTable,openGuardrails} from './guardrails-fixture';
import {guardrailsDeferred} from '../fixtures/guardrails-api';
test.use({viewport:{width:1600,height:1000}});

const demoGuardrails = [
  {name: 'PII detection', available: false, enabled: true},
  {name: 'Adherence detection', available: true, enabled: false},
  {name: 'Maximum response length', available: false, enabled: true},
];

for (const view of [
  {name: 'scoped', tenant: false, column: 'Available', field: 'available'},
  {name: 'tenant', tenant: true, column: 'Enabled', field: 'enabled'},
] as const) {
  test(`local/guardrail.catalog.demo-fixture.${view.name}`, async ({page}) => {
    await page.route('**/api/runtime-config', async route => {
      const response = await route.fetch();
      const config = await response.json();
      await route.fulfill({json: {...config, mode: 'preview', agentflow: {...config.agentflow, enabled: false}}});
    });
    await openGuardrails(page, view.tenant);

    const table = guardrailsTable(page);
    await expect(table.getByRole('columnheader', {name: 'Availability', exact: true})).toBeVisible();
    await expect(table.getByRole('button',{name:/ availability,/})).toHaveCount(demoGuardrails.length);
    for (const guardrail of demoGuardrails) {
      const control = availabilityButton(table, guardrail.name);
      await expectAvailability(control, guardrail[view.field]);
    }
  });
}

test('local/guardrail.page.open',async({page})=>{const api=await installGuardrails(page);await openGuardrails(page);await expect(guardrailsTable(page).getByRole('button',{name:'PII detection',exact:true})).toBeVisible();expect(api.calls.some(c=>c.view==='list')).toBe(true);await expect(page.getByRole('heading',{name:'Guardrails is coming next',exact:true})).toHaveCount(0);});
test('local/guardrail.permissions.pending',async({page})=>{const api=await installGuardrails(page),held=guardrailsDeferred();api.beforeRead=view=>view==='host'?held.promise:Promise.resolve();await openGuardrails(page);const access=page.getByRole('status').filter({hasText:'Checking guardrail access…'});await expect(access).toHaveCount(1);await expect(page.locator('acorn-view-result acorn-loading-indicator')).toBeVisible();await expect(guardrailsTable(page)).toHaveCount(0);expect(api.calls.filter(c=>c.view==='list')).toHaveLength(0);await expect(page.getByText('Tenant admin permission required to edit.',{exact:true})).toHaveCount(0);held.resolve();await expect(guardrailsTable(page)).toBeVisible();});
test('local/guardrail.catalog.load',async({page})=>{await installGuardrails(page);await openGuardrails(page);await expect(guardrailsTable(page).getByRole('columnheader')).toHaveText(['Guardrail','Model','Availability','Evaluator']);await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(3);await expect(guardrailsTable(page).getByRole('row',{name:/Maximum response length/})).toContainText('Deterministic');await expectAvailability(guardrailsTable(page).getByRole('row',{name:/PII detection/}).getByRole('button',{name:/ availability,/}), true);});
test('local/guardrail.catalog.readonly',async({page})=>{const api=await installGuardrails(page);api.host.canManageTenant=false;await openGuardrails(page);await expect(guardrailsTable(page).getByRole('button',{name:/ availability,/}).first()).toBeDisabled();await page.getByRole('searchbox',{name:'Search guardrails',exact:true}).fill('PII');await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(1);expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/guardrail.catalog.capability',async({page})=>{const api=await installGuardrails(page);api.host.list=false;await openGuardrails(page);await expect(page.getByText('Guardrail settings are unavailable.',{exact:true})).toBeVisible();expect(api.calls.filter(c=>c.view==='list')).toHaveLength(0);api.host.list=true;api.host.update=false;await openGuardrails(page);await expect(guardrailsTable(page).getByRole('button',{name:/ availability,/}).first()).toBeDisabled();});
test('local/guardrail.catalog.search',async({page})=>{await installGuardrails(page);await openGuardrails(page);const q=page.getByRole('searchbox',{name:'Search guardrails',exact:true});for(const term of ['  PII  ','sensitive information','pii_detection','openai/mini']){await q.fill(term);await expect(guardrailsTable(page).getByRole('button',{name:'PII detection',exact:true})).toBeVisible();}await q.fill('maximum_response_length');await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(1);});
test('local/guardrail.catalog.search.clear',async({page})=>{await installGuardrails(page);await openGuardrails(page);const q=page.getByRole('searchbox',{name:'Search guardrails',exact:true});await q.fill('missing');await page.getByRole('button',{name:'Clear search',exact:true}).click();await expect(q).toHaveValue('');await expect(q).toBeFocused();await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(3);});
test('local/guardrail.catalog.sort',async({page})=>{await installGuardrails(page);await openGuardrails(page);const t=guardrailsTable(page);await t.getByRole('button',{name:'Sort by Guardrail',exact:true}).click();await expect(t.locator('tbody tr').first()).toContainText('Adherence');await t.getByRole('button',{name:'Sort by Guardrail',exact:true}).press('Enter');await expect(t.locator('tbody tr').first()).toContainText('PII');await t.getByRole('button',{name:'Sort by Guardrail',exact:true}).click();await expect(t.getByRole('columnheader').first()).not.toHaveAttribute('aria-sort');await expect(t.getByRole('button',{name:'Sort by Enabled',exact:true})).toHaveCount(0);});
test('local/guardrail.catalog.empty',async({page})=>{const api=await installGuardrails(page);api.guardrails=[];await openGuardrails(page);await expect(page.getByRole('heading',{name:'No guardrails available',exact:true})).toBeVisible();await expect(page.getByRole('button',{name:/Create guardrail/})).toHaveCount(0);});
test('local/guardrail.catalog.no-match',async({page})=>{await installGuardrails(page);await openGuardrails(page);await page.getByRole('searchbox',{name:'Search guardrails',exact:true}).fill('missing');await expect(page.getByRole('heading',{name:'No matching guardrails found',exact:true})).toBeVisible();});
test('local/guardrail.catalog.error',async({page})=>{const api=await installGuardrails(page);api.failure.set('list',503);await openGuardrails(page);await expect(page.getByRole('alert')).toContainText('Couldn’t load guardrails.');await expect(page.getByRole('heading',{name:'No guardrails available',exact:true})).toHaveCount(0);});
test('local/guardrail.catalog.retry',async({page})=>{const api=await installGuardrails(page);api.failure.set('list',503);await openGuardrails(page);await expect(page.getByRole('alert')).toBeVisible();api.failure.clear();await page.getByRole('button',{name:'Retry loading guardrails',exact:true}).click();await expect(guardrailsTable(page).getByRole('button',{name:'PII detection',exact:true})).toBeVisible();});
test('local/guardrail.catalog.response.invalid',async({page})=>{const api=await installGuardrails(page);api.malformed.add('list');await openGuardrails(page);await expect(page.getByRole('alert')).toContainText('Couldn’t load guardrails.');api.malformed.clear();await page.getByRole('button',{name:'Retry loading guardrails',exact:true}).click();await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(3);});
