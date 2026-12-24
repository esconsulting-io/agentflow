import {test,expect,type Page} from '@playwright/test';
import {editIntegration,integrationPanel as panel,saveIntegration} from './integration-settings-fixture';
import {installIntegrationTesting} from './integration-testing-fixture';

const route='/configuration/tools?section=integrations';
const savedStatus=(page:Page)=>panel(page).getByRole('region',{name:'Saved integration status',exact:true});
const inventoryRow=(page:Page)=>page.getByRole('table',{name:'Integrations',exact:true}).getByRole('row').filter({hasText:'Inventory API'});

test('invalid metadata preserves the session result until a write is accepted',async({page})=>{
 const service=await installIntegrationTesting(page);service.persistTestMetadata=false;
 await editIntegration(page);await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();
 await expect(savedStatus(page)).toContainText('Passed this session');
 await panel(page).getByLabel('Name (required)',{exact:true}).fill('');await saveIntegration(page).click();
 await expect(panel(page).getByLabel('Name (required)',{exact:true})).toHaveAttribute('aria-invalid','true');
 await expect(inventoryRow(page)).toContainText('Passed this session');
 await expect(savedStatus(page)).toContainText('Passed this session');
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(0);
 service.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 await panel(page).getByLabel('Name (required)',{exact:true}).fill('Updated inventory');await saveIntegration(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('Couldn’t confirm the saved changes');
 const updated=page.getByRole('table',{name:'Integrations',exact:true}).getByRole('row').filter({hasText:'Updated inventory'});
 await expect(updated).toContainText('No saved result');await expect(updated).not.toContainText('this session');
 await expect(savedStatus(page)).toContainText('No saved result');await expect(savedStatus(page)).not.toContainText('this session');
 service.settings.failure.clear();
 await panel(page).getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);
 expect(service.calls).toHaveLength(1);
});

test('a rejected metadata save preserves pending test verification and its recovery',async({page})=>{
 const service=await installIntegrationTesting(page);service.persistTestMetadata=false;
 service.result={ok:false,error:'Connection failed.'};
 service.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 await editIntegration(page);await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();
 await expect(savedStatus(page)).toContainText('Verifying result');
 service.settings.failure.set('update-integration',{status:503,body:{message:'Save rejected.'}});
 await panel(page).getByLabel('Name (required)',{exact:true}).fill('Retained draft');await saveIntegration(page).click();
 await expect(panel(page).getByRole('alert').filter({hasText:'The integration request was rejected.'})).toBeVisible();
 await expect(inventoryRow(page)).toContainText('Verifying result');
 await expect(savedStatus(page)).toContainText('Verifying result');
 service.settings.failure.clear();
 await panel(page).getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(savedStatus(page)).toContainText('Failed this session');
 await expect(inventoryRow(page)).toContainText('Failed this session');
 await expect(panel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Retained draft');
 expect(service.calls).toHaveLength(1);
});

test('phone row activation restores the activated row after closing details',async({page})=>{
 await installIntegrationTesting(page);await page.setViewportSize({width:390,height:844});await page.goto(route);
 const row=inventoryRow(page);await row.focus();await page.keyboard.press('Enter');
 await expect(panel(page)).toBeVisible();await page.keyboard.press('Escape');
 await expect(panel(page)).toHaveCount(0);await expect(row).toBeFocused();
});
