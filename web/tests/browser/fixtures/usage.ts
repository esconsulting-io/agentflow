import {expect,type Page} from '@playwright/test';

export function usageDeferred(){let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});return{promise,resolve};}
export function usageFixture(){
 const since:Record<string,string>={"7d": "2026-11-11T17:00:00Z", "30d": "2026-10-19T17:00:00Z", "90d": "2026-08-20T17:00:00Z", "all": "2025-01-01T00:00:00Z"};
 const range=(range:string,requests:number)=>({range,since:since[range],totals:{requests,active_users:12,conversations:80,total_tokens:10000,success_rate:90,p95_request_duration_ms:2400,avg_request_duration_ms:850,p50_request_duration_ms:500,p95_tool_duration_ms:1900,avg_sub_agent_duration_ms:1800,avg_sub_agent_reasoning_duration_ms:300,avg_sub_agent_response_duration_ms:900,avg_sub_agent_nested_tool_duration_ms:400,avg_tool_calls_per_sub_agent_call:2.5,input_tokens:8000,output_tokens:2000,tool_calls:300,sub_agent_calls:120,requests_per_active_user:100,feedback_total:20,feedback_thumbs_up:15,feedback_thumbs_down:5,feedback_positive_rate:75,feedback_coverage:10,assistant_messages:200},by_day:[{date:'2026-11-17',requests:Math.floor(requests*0.6),tool_calls:160 as number|null,sub_agent_calls:75 as number|null,avg_request_duration_ms:800 as number|null,p95_request_duration_ms:2200 as number|null},{date:'2026-11-18',requests:requests-Math.floor(requests*0.6),tool_calls:140 as number|null,sub_agent_calls:45 as number|null,avg_request_duration_ms:900 as number|null,p95_request_duration_ms:2600 as number|null}]});
 const model={provider:'openai',model:'gpt-test',requests:12,total_tokens:100,success_rate:90,p95_duration_ms:2400};const call={calls:12,failed_calls:1,success_rate:90,avg_duration_ms:850,p95_duration_ms:2400,last_called_at:'2026-11-18T16:55:00Z',avg_reasoning_duration_ms:300,avg_response_duration_ms:900,avg_nested_tool_duration_ms:400,avg_tool_calls_per_call:2.5};
 const metrics={'7d':range('7d',700),'30d':range('30d',1200),'90d':range('90d',3600),all:range('all',10000)};for(const m of Object.values(metrics))Object.assign(m,{heatmap:[{day_of_week:0,day_label:'Mon',hour_utc:0,requests:3,tool_calls:2,sub_agent_calls:1,active_users:2},{day_of_week:0,day_label:'Mon',hour_utc:1,requests:0,tool_calls:0,sub_agent_calls:0,active_users:0}],by_model:[{...model},{...model,model:'other'}],by_tool:[{...call,tool_name:'lookup'},{...call,tool_name:'unknown'}],by_sub_agent:[{...call,sub_agent_name:'researcher'},{...call,sub_agent_name:'writer'}],by_user:[{user_id:'user-1',principal_type:'human',requests:12,conversations:2,tool_calls:3,failed_requests:1,avg_request_duration_ms:850}],by_agent:[{agent_id:'agent-1',agent_name:'Researcher',requests:12,conversations:2,tool_calls:3,failed_requests:1,avg_request_duration_ms:850}]});
 return{tools:[{name:'lookup',display_name:'Find customer'}],host:{enabled:true,state:'ready',canManageTenant:true as boolean|null,presentation:'scoped'},metrics};
}
export async function installUsage(page:Page){
 const records=usageFixture(),calls:Array<{view:string;range:string|null;method:string;url:URL}>=[];
 const api={records,calls,contexts:new Map<string,typeof records>(),beforeRead:async(_view:string,_url:URL)=>{},failures:new Set<string>()};
 await page.clock.install({time:new Date('2026-11-18T17:00:00Z')});
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.route('**/demo/usage/metrics.json*',async route=>{
  const url=new URL(route.request().url()),view=url.searchParams.get('view')??'metrics';calls.push({view,range:url.searchParams.get('range'),method:route.request().method(),url});const response=structuredClone(api.contexts.get(url.searchParams.get('scopeId')??'')??records),failed=api.failures.has(view);await api.beforeRead(view,url);
  await route.fulfill(failed?{status:503,json:{message:'Usage read unavailable.'}}:{json:response}).catch(()=>{});
 });
 return api;
}
export const headline=(page:Page)=>page.getByRole('group',{name:'Usage totals',exact:true});
export const usageRange=(page:Page)=>page.getByRole('combobox',{name:'Usage range',exact:true});
export async function chooseUsageRange(page:Page,label:string){await usageRange(page).click();await page.getByRole('option',{name:label,exact:true}).click();await expect(page.getByRole('listbox')).toHaveCount(0);}
export async function openUsage(page:Page){await page.goto('/configuration/usage');await expect(page.getByRole('heading',{name:'Usage',exact:true, level: 1})).toBeVisible();}

export function usageBreakdown(page: Page, chartTitle: string) {
 return page.getByRole('region', { name: chartTitle, exact: true }).locator('summary').filter({ hasText: 'View breakdown' });
}
