import {showCostSection} from './cost-fixture';
import {expect,type Page} from '@playwright/test';
import {costPartitionApi} from '../fixtures/cost-partition-api';
import type {CostFixtureBase} from '../fixtures/cost-api';
export async function installPartition(page:Page,base:CostFixtureBase='XP'){
 const api=costPartitionApi(base);await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/cost/**',async route=>{const req=route.request(),result=await api.fetch(new URL(req.url()),req.method(),req.postData()?JSON.parse(req.postData()!):null);if('loseResponse'in result&&result.loseResponse){await route.abort('connectionreset');return;}await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});return api;
}
export const partition=(page:Page)=>page.getByRole('region',{name:'Budget sharing',exact:true});
export const budgetRegion=(page:Page)=>page.getByRole('region',{name:'Budget settings',exact:true});
export async function openPartition(page:Page){await page.goto('/configuration/cost');await page.getByRole('tab',{name:'Budget',exact:true}).click();await expect(partition(page)).toBeVisible();await showCostSection(page,'Monthly cap');}
