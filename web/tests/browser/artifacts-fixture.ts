import type {Page} from '@playwright/test';
import {artifactsApi} from '../fixtures/artifacts-api';
export async function installArtifacts(page:Page){
 const api=artifactsApi();
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/artifacts.json*',async route=>{const request=route.request(),url=new URL(request.url()),view=url.searchParams.get('view')??'host',body=request.postDataJSON();api.calls.push({view,method:request.method(),body,url});if(request.method()==='POST'){await api.beforeWrite(body);const error=api.failures.get(view);if(error){await route.fulfill({status:error,body:'Explicit rejection'});return;}const result=api.write(body);await route.fulfill(api.afterWriteError?{status:503,body:'Response lost after acceptance'}:{json:{result}});return;}const snapshot=api.read(view,url);await api.beforeRead(view,url);const error=api.failures.get(view);try{await route.fulfill(error?{status:error,body:'Explicit fixture failure'}:{json:{result:api.malformed.has(view)?{invalid:true}:snapshot}});}finally{await api.afterRead(view,url);}});
 return api;
}
export const typesTable=(page:Page)=>page.getByRole('table',{name:'Artifact types',exact:true});
export const artifactSearch=(page:Page)=>page.getByRole('searchbox',{name:'Search artifact types',exact:true});
export async function openArtifacts(page:Page){await page.goto('/configuration/artifacts');}
export async function proposeArtifactScope(page:Page,scope:'tenant'|'support'|'operations'){
 await page.getByRole('button',{name:/^Switch product and scope\. Current:/}).filter({visible:true}).press('Enter');
 const picker=page.locator('[data-acorn-popover-content]:visible').filter({has:page.getByRole('heading',{name:'Switch product and scope',exact:true})});
 await picker.getByRole('combobox',{name:scope==='tenant'?'Product':scope==='support'?'Team':'Department',exact:true}).click();
 await page.getByRole('option',{name:scope==='tenant'?'Tenant level':scope==='support'?'Support':'Operations',exact:true}).click();
 await picker.getByRole('button',{name:'Apply context',exact:true}).click();
}
export async function chooseArtifactScope(page:Page,scope:'tenant'|'support'|'operations'){await proposeArtifactScope(page,scope);await page.getByRole('button',{name:new RegExp(`^Switch product and scope\\. Current:.*${scope==='tenant'?'Tenant':scope==='support'?'Support':'Operations'}`),includeHidden:true}).first().waitFor({state:'attached'});}
