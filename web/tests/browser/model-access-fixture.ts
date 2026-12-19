import type {Page} from '@playwright/test';
import {modelAccessApi} from '../fixtures/model-access-api';
export async function installModelAccess(page:Page){
 const api=modelAccessApi();
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/model-access.json*',async route=>{
   const url=new URL(route.request().url()),view=url.searchParams.get('view')??'host';api.calls.push({view,method:route.request().method(),body:null});
   const value=api.read(view),failure=api.failure.get(view),malformed=api.malformed.has(view);await api.beforeRead(view);
   await route.fulfill(failure?{status:failure,body:'Explicit fixture failure'}:{json:{[view]:malformed?{invalid:true}:value}});
 });
 return api;
}
export const providerDrawer=(page:Page)=>page.locator('[data-acorn-drawer-content][data-collection-detail="Model provider details"]');
export const providers=(page:Page,includeHidden=false)=>page.getByRole('table',{name:'Model providers',exact:true,includeHidden});
export const external=(page:Page)=>page.getByRole('table',{name:'External Provider Keys',exact:true});
export const keyMode=(page:Page,includeHidden=false)=>page.getByRole('combobox',{name:'Key mode',exact:true,includeHidden}).and(page.locator('button'));
export async function chooseKeyMode(page:Page,label:'Platform keys'|'Bring your own keys'){
 await keyMode(page).click();
 await page.getByRole('option',{name:label,exact:true}).click();
}
export async function openModels(page:Page){await page.goto('/configuration/model-access');}
