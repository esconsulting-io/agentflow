import {expect,type Page} from '@playwright/test';
import {costCapApi} from '../fixtures/cost-cap-api';
import type {CostFixtureBase} from '../fixtures/cost-api';
import {showCostSection} from './cost-fixture';
export async function installCaps(page:Page,base:CostFixtureBase='P'){
 const api=costCapApi(base);
 await page.route('**/api/runtime-config',async route=>{const res=await route.fetch(),config=await res.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/cost/**',async route=>{const req=route.request(),result=await api.fetch(new URL(req.url()),req.method(),req.postData()?JSON.parse(req.postData()!):null);if('loseResponse'in result&&result.loseResponse){await route.abort('connectionreset');return;}await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});return api;
}
export const budget=(page:Page)=>page.getByRole('region',{name:'Budget settings',exact:true});
export const cap=(page:Page)=>budget(page).getByRole('textbox',{name:'Monthly LLM budget cap in USD',exact:true});
export const edit=(page:Page)=>budget(page).getByRole('button',{name:'Edit cap',exact:true});
export const save=(page:Page)=>budget(page).getByRole('button',{name:'Save cap',exact:true});
export async function openBudget(page:Page){await page.goto('/configuration/cost#budget');await expect(page.getByRole('tab',{name:'Budget',exact:true})).toHaveAttribute('aria-selected','true');await expect(budget(page)).toBeVisible();await showCostSection(page,'Monthly cap');}
export async function openEditor(page:Page){await showCostSection(page,'Monthly cap');await edit(page).click();await expect(cap(page)).toBeVisible();}
