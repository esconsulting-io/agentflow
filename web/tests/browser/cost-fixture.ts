import {expect,type Page} from '@playwright/test';
import { costApi, type CostFixtureBase } from '../fixtures/cost-api';
export async function installCost(page: Page,base:CostFixtureBase='P'){
 const api=costApi(base);
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/cost/**',async route=>{const request=route.request(),body=request.postData()?JSON.parse(request.postData()!):null,result=await api.fetch(new URL(request.url()),request.method(),body);await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});
 return api;
}
export const overview=(page:Page)=>page.getByRole('tabpanel',{name:'Overview',exact:true}).getByRole('region',{name:'Spend overview',exact:true});
export const recordedSpend=(page:Page)=>page.getByRole('tabpanel',{name:'Overview',exact:true}).getByRole('region',{name:'Recorded spending',exact:true});
export const budgetMetrics=(page:Page)=>page.getByRole('tabpanel',{name:'Budget',exact:true}).getByRole('region',{name:'Monthly budget use',exact:true});
export async function showCostSection(page: Page, label: string) {
 const budgetSection = ['This month','Calendar month budget use','Monthly budget use','Budget settings','Monthly cap','Funding source','Budget sharing','Default budget for each account','Current month’s budgets by user'].includes(label);
 const targetTab=page.getByRole('tab',{name:budgetSection?'Budget':'Overview',exact:true});
 await expect(targetTab).toBeVisible({timeout:15_000});
 if (budgetSection || label==='Selected range' || label==='Daily spend') {
  if (await targetTab.getAttribute('aria-selected')!=='true') await targetTab.click();
  await expect(targetTab).toHaveAttribute('aria-selected','true');
 }
 const name = label === 'Selected range' ? 'Spend overview' : label === 'This month' ? 'Monthly budget use' : label;
 const panel = page.getByRole('tabpanel', { name: budgetSection ? 'Budget' : 'Overview', exact: true });
 await expect(panel).toBeVisible({timeout:15_000});
 if(label==='Monthly cap'){
  await expect(panel.getByRole('heading',{name:'Monthly cap',exact:true})).toBeVisible({timeout:15_000});
  return;
 }
 await expect(panel.getByRole('region', { name, exact: true })).toBeVisible({timeout:15_000});
}
export async function showCostOverview(page:Page){await showCostSection(page,'Selected range');}
export async function showDailySpend(page:Page){await showCostSection(page,'Daily spend');}
export const trend=(page:Page)=>page.getByRole('figure',{name:'Daily cost trend',exact:true});
export const trendCard=(page:Page)=>page.getByRole('region',{name:'Daily spend',exact:true});
export const trendTable=(page:Page)=>trendCard(page).getByRole('table',{name:'Daily spend values',exact:true});
export async function showTrendTable(page:Page){await trendCard(page).getByRole('tab',{name:'Table',exact:true}).click();}
export const trendMenu=(page:Page)=>trendCard(page).getByRole('button',{name:'Daily spend chart actions',exact:true});
export const trendMode=(page:Page,name:string)=>trendCard(page).getByRole('menuitemradio',{name,exact:true});
export async function selectTrendMode(page:Page,name:string){await trendMenu(page).click();await trendMode(page,name).click();}
export async function openCost(page:Page){await page.goto('/configuration/cost');await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeVisible({timeout:15_000});}
export async function range(page:Page,label:string){await page.getByRole('combobox',{name:'Cost period',exact:true}).click();await page.getByRole('option',{name:label,exact:true}).click();}
