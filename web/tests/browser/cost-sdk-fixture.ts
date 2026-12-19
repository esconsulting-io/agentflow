import type {BrowserContext,Page} from '@playwright/test';
import {callbackFixture} from './auth0-fixture.ts';
import {sdkCostApi} from '../fixtures/sdk-cost-api.ts';
import type {CostFixtureBase} from '../fixtures/cost-api';

export async function connectCost(context:BrowserContext,page:Page,options:{base?:CostFixtureBase;path?:string;query?:string;hash?:string;standalone?:boolean;tenantSwitching?:boolean;prepare?:(wire:ReturnType<typeof sdkCostApi>)=>void}={}){
 const wire=sdkCostApi(options.base);wire.control.standalone=options.standalone===true||options.tenantSwitching===true;options.prepare?.(wire);
 if(options.tenantSwitching)await context.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,agentflow:{...config.agentflow,tenantSwitching:true}}});});
 if(options.standalone)await context.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,agentflow:{...config.agentflow,tenantMode:'standalone'}}});});
 await context.route('**/api/agentflow/api/v1/**',async route=>{
  const request=route.request();try{
   const response=await wire.fetcher(request.url(),{method:request.method(),headers:request.headers(),body:request.postDataBuffer() as BodyInit | null});
   await route.fulfill({status:response.status,contentType:'application/json',body:await response.text()}).catch(()=>{});
  }catch{await route.abort('connectionreset').catch(()=>{});}
 });
 const auth=await callbackFixture(context),scope=wire.context.path?.scope;
 const query=new URLSearchParams({provider:wire.context.provider.provider_id,scopeType:scope?.scope_type??'tenant',...(scope?{scopeId:scope.scope_id}:{})});
 const search=options.query??String(query);await page.goto((options.path??'/configuration/cost')+(search?'?'+search:'')+(options.hash??''));
 await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();return {wire,auth};
}
