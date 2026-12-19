import {expect,test,type Page} from '@playwright/test';
import {guardrailsApi} from '../fixtures/guardrails-api';
const pageErrors=new WeakMap<Page,string[]>();
test.afterEach(async({page})=>{expect(pageErrors.get(page)??[],'uncaught browser errors').toEqual([]);const errors=await page.evaluate(()=>(window as unknown as {guardrailsBrowserErrors?:string[]}).guardrailsBrowserErrors);if(errors)expect(errors,'window browser errors').toEqual([]);});
export async function installGuardrails(page:Page){
 await page.addInitScript(()=>{const errors:string[]=[];Object.assign(window,{guardrailsBrowserErrors:errors});window.addEventListener('error',event=>errors.push(event.message));});
 const api=guardrailsApi(),errors:string[]=[];pageErrors.set(page,errors);page.on('pageerror',error=>errors.push(error.message));
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/guardrails.json*',async route=>{const url=new URL(route.request().url()),result=await api.read(url.searchParams.get('view')??'host',url.searchParams.get('context')??'');await route.fulfill({status:result.status,json:result.value});});
 await page.route('**/demo/guardrails/manage.json*',async route=>{const url=new URL(route.request().url()),result=await api.command(url.searchParams.get('operation')!,route.request().postDataJSON(),url.searchParams.get('context')??'');await route.fulfill({status:result.status,json:result.value});});
 return api;
}
export const guardrailsTable=(page:Page)=>page.getByRole('table',{name:'Guardrails',exact:true});
export async function switchGuardrailsScope(page:Page,label:string){
 const trigger=page.getByRole('button',{name:/^Switch product and scope\. Current:/}).filter({visible:true});await expect(trigger).toHaveAttribute('aria-expanded','false');await trigger.press('Enter');await expect(trigger).toHaveAttribute('aria-expanded','true');
 const picker=page.locator('[data-acorn-popover-content]:visible').filter({has:page.getByRole('heading',{name:'Switch product and scope',exact:true})});
 await picker.getByRole('combobox',{name:'Product',exact:true}).click();await page.getByRole('option',{name:label,exact:true}).click();await picker.getByRole('button',{name:'Apply context',exact:true}).click();
}
export async function openGuardrails(page:Page,tenant=true){await page.goto('/configuration/agents');if(tenant)await switchGuardrailsScope(page,'Tenant level');await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Guardrails',exact:true}).click();}
export const guardrailPanel=(page:Page)=>page.locator('acorn-panel[label="Guardrail details"]');
export async function openGuardrail(page:Page,name='PII detection'){
 await guardrailsTable(page).getByRole('button',{name,exact:true}).press('Enter');
 await expect(guardrailPanel(page).getByRole('heading',{name,exact:true})).toBeVisible();
}
export async function editGuardrail(page:Page){const edit=guardrailPanel(page).getByRole('button',{name:'Edit configuration',exact:true});if(await edit.isVisible())await edit.click();}
