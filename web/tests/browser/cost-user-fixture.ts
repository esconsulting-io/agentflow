import {expect,type Page} from '@playwright/test';
import {tableAction,tableActionMenuButton,chooseTableAction} from './table-actions';
import {costUserApi} from '../fixtures/cost-user-api';
import type {CostFixtureBase} from '../fixtures/cost-api';
export async function installUsers(page:Page,base:CostFixtureBase='P'){
 const api = costUserApi(base);
 await page.route('**/api/runtime-config', async route => {
  const response = await route.fetch({ maxRetries: 1 });
  const config = await response.json();
  await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
 });
 await page.route('**/demo/cost/**',async route=>{const req=route.request(),result=await api.fetch(new URL(req.url()),req.method(),req.postData()?JSON.parse(req.postData()!):null);if('loseResponse'in result&&result.loseResponse){await route.abort('connectionreset');return;}await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});return api;
}
export const userTable=(page:Page)=>page.getByRole('table',{name:'User budgets',exact:true});
export const userEdit=(page:Page,id='cost-user-1')=>tableAction(page,`Edit monthly cap for ${id}`);
export const userMenuButton=(page:Page,id='cost-user-1')=>tableActionMenuButton(page,`Edit monthly cap for ${id}`);
export const chooseUserEdit=(page:Page,id='cost-user-1')=>chooseTableAction(page,`Edit monthly cap for ${id}`);
export const userEditor=(page:Page,base:CostFixtureBase='P',id='cost-user-1')=>page.getByRole(base==='P'?'dialog':'region',{name:`Monthly cap for ${id}`,exact:true});
export const userField=(page:Page,id='cost-user-1')=>page.getByRole('textbox',{name:`Monthly cap for ${id} in USD`,exact:true});
export async function userBudgets(page:Page){await page.goto('/configuration/cost');const tab=page.getByRole('tab',{name:'Budget',exact:true});await tab.click();await expect(tab).toHaveAttribute('aria-selected','true');}
export async function openUser(page:Page,base:CostFixtureBase='P',id='cost-user-1'){await chooseUserEdit(page,id);await expect(userEditor(page,base,id)).toBeVisible();await expect(userField(page,id)).toBeVisible();}
