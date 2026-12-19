import {showCostSection} from './cost-fixture';
import {expect,type Page} from '@playwright/test';
import {costReportingApi} from '../fixtures/cost-reporting-api';
import type {CostFixtureBase} from '../fixtures/cost-api';
export async function installReporting(page:Page,base:CostFixtureBase='XT'){
 const api=costReportingApi(base);await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/cost/**',async route=>{const req=route.request(),result=await api.fetch(new URL(req.url()),req.method(),req.postData()?JSON.parse(req.postData()!):null);if('loseResponse'in result&&result.loseResponse){await route.abort('connectionreset');return;}await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});return api;
}
export const report=(page:Page,name='Account portfolio')=>page.getByRole('region',{name,exact:true});
export const accountTable=(page:Page)=>page.getByRole('table',{name:'Account costs',exact:true});
export async function openReport(page:Page,name='Account portfolio'){await page.goto('/configuration/cost');await showCostSection(page,'Selected range');await expect(report(page,name)).toBeVisible();}
export function manyAccounts(api:ReturnType<typeof costReportingApi>){const row=api.records.reporting.lineage[0];api.records.reporting.lineage=Array.from({length:25},(_,index)=>({...row,subject_id:api.base==='XH'&&index===0?row.subject_id:`opaque-account-${index+1}`,display_name:`Location ${String(25-index).padStart(2,'0')}`,direct_cost_usd:index+1,direct_cost_usd_exact:String(index+1),descendant_cost_usd:0,descendant_cost_usd_exact:'0',direct_requests:25-index}));api.records.reporting.rollups[0].cost_usd=425.5;api.records.reporting.rollups[0].cost_usd_exact='425.5';}
