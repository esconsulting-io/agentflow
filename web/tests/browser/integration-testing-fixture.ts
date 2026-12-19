import type {Page} from '@playwright/test';
import {installIntegrationSettings} from './integration-settings-fixture';
export async function installIntegrationTesting(page:Page){
 const settings=await installIntegrationSettings(page);
 const service={settings,calls:[] as Record<string,any>[],result:{ok:true,error:null} as {ok:boolean;error:string|null},failure:null as number|null,disconnectAfter:false,malformed:false,persistTestMetadata:true,before:async()=>{},sync:settings.sync};
 await page.route('**/demo/tools/manage.json*',async route=>{
  if(route.request().method()!=='POST'){await route.fallback();return;}const call=route.request().postDataJSON();if(call.operation!=='test-integration'){await route.fallback();return;}
  service.calls.push(structuredClone(call));await service.before();const record=settings.records.get(call.integration_id);if(!record){await route.fulfill({status:404,json:{message:'Unavailable integration.'}});return;}
  if(service.failure){await route.fulfill({status:service.failure,json:{message:'Sensitive upstream failure should not be echoed.'}});return;}
  if(service.persistTestMetadata){record.last_tested_at=new Date().toISOString() as any;record.last_test_error=service.result.ok?null:'Connection failed.';}settings.sync();if(service.disconnectAfter){service.disconnectAfter=false;await route.abort('failed');return;}await route.fulfill({json:service.malformed?{accepted:true}:structuredClone(service.result)});
 });return service;
}
