import {test,expect} from '@playwright/test';
import {editIntegration,integrationPanel as panel,saveIntegration} from './integration-settings-fixture';
import {installIntegrationTesting} from './integration-testing-fixture';

test('retrying only a rejected credential preserves a newer test result and readback recovery',async({page})=>{
 const service=await installIntegrationTesting(page);service.persistTestMetadata=false;
 service.settings.failure.set('configure-integration',{status:503,body:{message:'Known credential rejection.'}});
 await editIntegration(page);
 await panel(page).getByLabel('Name (required)',{exact:true}).fill('Metadata accepted');
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-replacement');
 await saveIntegration(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('The credential couldn’t be replaced');
 service.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();
 const facts=panel(page).getByRole('region',{name:'Saved integration status',exact:true});
 await expect(facts).toContainText('Verifying result');
 await saveIntegration(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('The credential couldn’t be replaced');
 await expect(facts).toContainText('Verifying result');
 await expect(panel(page).getByRole('button',{name:'Check saved integration',exact:true})).toBeVisible();
 service.settings.failure.delete('retrieve-integration');
 await panel(page).getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(facts).toContainText('Passed this session');
 await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('fixture-only-replacement');
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);
 expect(service.settings.calls.filter(call=>call.operation==='configure-integration')).toHaveLength(2);
 expect(service.calls).toHaveLength(1);
});
