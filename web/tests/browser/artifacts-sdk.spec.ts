import { availabilityButton, availabilityEditor, saveAvailability, expectAvailability } from './availability-actions';
import {expect,test} from '@playwright/test';
import {connectArtifacts} from './artifacts-sdk-fixture';
import {sdkArtifactsApi} from '../fixtures/sdk-artifacts-api';
import {productId} from '../fixtures/sdk-agents-api';
const toggle=(page:import('@playwright/test').Page)=>availabilityButton(page,'Quarterly brief');
async function setup(context:import('@playwright/test').BrowserContext,page:import('@playwright/test').Page){
 const wire=sdkArtifactsApi();await connectArtifacts(context,page,wire);
 await expect(page.getByRole('table',{name:'Artifact types',exact:true})).toContainText('Quarterly brief',{timeout:30_000});return wire;
}
test('SDK Artifacts loads authenticated types and independently verifies availability after reload',async({page,context})=>{
 const demo:string[]=[];page.on('request',request=>{if(new URL(request.url()).pathname.startsWith('/demo/artifacts'))demo.push(request.url());});
 const wire=await setup(context,page);await toggle(page).click();await saveAvailability(page);
 await expectAvailability(toggle(page), false);expect(wire.types[1]!.available).toBe(false);await page.reload();await expectAvailability(toggle(page), false);
 expect(wire.calls.filter(call=>call.method==='PATCH').map(call=>call.body)).toEqual([{available:false}]);expect(demo).toEqual([]);
});
test('SDK Artifacts permission revocation rejects stale availability before mutation',async({page,context})=>{
 const wire=await setup(context,page);await toggle(page).click();wire.base.identity.admin=false;await saveAvailability(page);
 await expect(page.getByRole('alert')).toContainText('Couldn’t update artifact availability.');expect(wire.types[1]!.available).toBe(true);expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(0);
});
test('SDK Artifacts lost acknowledgement checks saved state without resubmitting',async({page,context})=>{
 const wire=await setup(context,page);wire.lostAfter.add('PATCH /api/v1/artifact-types/type-user');await toggle(page).click();await saveAvailability(page);
 await page.getByRole('button',{name:'Verify artifact availability',exact:true}).click();await expectAvailability(toggle(page), false);expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(1);
});
test('SDK scoped Artifacts writes a leaf binding and reloads effective availability without changing tenant membership',async({page,context})=>{
 const wire=sdkArtifactsApi();await connectArtifacts(context,page,wire,'provider=standalone&scopeType=product&scopeId='+productId);await expectAvailability(toggle(page), true);
 await toggle(page).click();await expect(availabilityEditor(page)).toContainText('Connected product');await saveAvailability(page);await expectAvailability(toggle(page), false);await page.reload();await expectAvailability(toggle(page), false);
 expect(wire.types[1]!.available).toBe(true);expect(wire.calls.filter(call=>call.method==='PUT').map(call=>call.body)).toEqual([{provider_id:'standalone',scope_type:'product',scope_id:productId,path:[{provider:'standalone',scope_type:'product',scope_id:productId}],resource_type:'artifact_type',resource_id:'type-user',binding_action:'remove',binding_document:{enabled:false}}]);expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(0);
});
test('SDK Artifacts idle sign-out leaves the catalog and reaches Auth0 logout',async({page,context})=>{
 await setup(context,page);let logout=false;
 await context.route('https://login.example.invalid/v2/logout**',async route=>{logout=true;await route.fulfill({status:302,headers:{location:new URL(page.url()).origin}});});
 await page.getByRole('button',{name:'Expand navigation',exact:true}).press('Enter');
 await page.getByRole('button',{name:'Sign out',exact:true}).press('Enter');
 await expect.poll(()=>logout).toBe(true);
 await expect(page.getByRole('button',{name:'Sign in',exact:true})).toBeVisible();
});
