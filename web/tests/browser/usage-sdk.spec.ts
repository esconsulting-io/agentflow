import{test,expect}from'@playwright/test';
import{callbackFixture}from'./auth0-fixture';
import{sdkUsageApi}from'../fixtures/sdk-usage-api';
import{headline,chooseUsageRange,usageBreakdown}from'./fixtures/usage';
async function connect(context:import('@playwright/test').BrowserContext,page:import('@playwright/test').Page,base:import('../fixtures/cost-api').CostFixtureBase='P',tenantSwitching=false){
 const wire=sdkUsageApi(base);if(tenantSwitching){wire.control.standalone=true;await context.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,agentflow:{...config.agentflow,tenantSwitching:true}}});});}await context.route('**/api/agentflow/api/v1/**',async route=>{const request=route.request();try{const response=await wire.fetcher(request.url(),{method:request.method(),headers:request.headers(),body:request.postDataBuffer() as BodyInit|null});await route.fulfill({status:response.status,contentType:'application/json',body:await response.text()}).catch(()=>{});}catch{await route.abort('connectionreset').catch(()=>{});}});
 const auth=await callbackFixture(context),scope=wire.context.path?.scope,query=new URLSearchParams({...(tenantSwitching?{tenant:'cost-tenant-a'}:{}),provider:wire.context.provider.provider_id,scopeType:scope?.scope_type??'tenant',...(scope?{scopeId:scope.scope_id}:{})});await page.goto('/configuration/usage?'+query);await page.getByRole('button',{name:'Sign in',exact:true}).click();await auth.tokenRequested;auth.release();return wire;
}
test('sdk/usage.entry — callback, all native tabs and range use the live SDK', async ({context,page}) => {
 const wire=await connect(context,page);
 await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();
 await expect(page.getByText('Usage preview · Demo data',{exact:true})).toHaveCount(0);
 await expect.poll(async()=>{
  const title=page.locator('acorn-page-content').getByRole('heading',{name:'Usage',level:1,exact:true});
  const bounds=await title.boundingBox();
  const tabs=await page.getByRole('tablist',{name:'Usage sections',exact:true}).boundingBox();
  return tabs!.y-(bounds!.y+bounds!.height);
 }).toBeCloseTo(16,0);
 await page.getByRole('tab',{name:'Latency',exact:true}).click();
 await expect(page.getByRole('region',{name:'Request latency',exact:true})).toBeVisible();
 const weekly=wire.records.metrics['7d'];
 const tools=(weekly as typeof weekly&{by_tool:Record<string,unknown>[]}).by_tool;
 Object.assign(tools[0],{daily_counts:{'2026-11-17':12}});
 Object.assign(tools[1],{daily_counts:{'2026-11-18':12}});
 await chooseUsageRange(page,'Last 7 days');
 await page.getByRole('tab',{name:'Overview',exact:true}).click();
 await expect(headline(page).getByText('700',{exact:true})).toBeVisible();
 await page.getByRole('tab',{name:'Usage entities',exact:true}).click();
 const trend=page.getByRole('table',{name:'Tool calls over time',exact:true});
 await expect(trend.getByRole('columnheader',{name:'Find customer',exact:true})).toBeVisible();
 await usageBreakdown(page,'Tool calls over time').click();
 await expect(page.getByRole('table',{name:'Tool calls',exact:true})).toContainText('Find customer');
 await page.getByRole('tab',{name:'People & agents',exact:true}).click();
 await expect(page.getByRole('table',{name:'By user',exact:true})).toBeVisible();
 await page.getByRole('tab',{name:'Diagnostics',exact:true}).click();
 await expect(page.getByRole('region',{name:'Usage heatmap',exact:true})).toBeVisible();
 const metrics=wire.calls.filter(c=>c.path.endsWith('/metrics'));
 expect(metrics.map(c=>c.url.searchParams.get('range'))).toEqual(['30d','7d']);
 expect(wire.calls.find(c=>c.path==='/api/v1/tools')?.url.searchParams.get('include_unavailable')).toBe('true');
 expect(wire.calls.filter(c=>c.path.endsWith('/metrics')||c.path==='/api/v1/tools').every(c=>c.method==='GET')).toBe(true);
});
test('sdk/usage.scope — full ancestry and scoped presentation survive callback',async({context,page})=>{const wire=await connect(context,page,'XI');await expect(headline(page)).toBeVisible();await page.getByRole('tab',{name:'Usage entities',exact:true}).click();await usageBreakdown(page,'Model requests over time').click();await expect(page.getByRole('table',{name:'By model',exact:true}).getByRole('columnheader',{name:'Provider',exact:true})).toBeVisible();const call=wire.calls.find(c=>c.path.endsWith('/metrics'))!;expect(call.headers.get('x-agentflow-scope-id')).toBe(wire.context.path!.scope.scope_id);expect(JSON.parse(call.headers.get('x-agentflow-scope-path')!)).toEqual(wire.context.path!.path.map(r=>({provider:r.provider,scopeType:r.scope_type,scopeId:r.scope_id})));expect(wire.calls.find(c=>c.path==='/api/v1/tools')?.url.searchParams.get('include_unavailable')).toBe(null);});
test('sdk/usage.permission — a protected endpoint rejection removes prior data',async({context,page})=>{const wire=await connect(context,page);await expect(headline(page)).toBeVisible();wire.identities.get('local-fixture-access-token')!.admin=false;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(page.getByText('Only administrators can view usage here.',{exact:true})).toBeVisible();await expect(headline(page)).toHaveCount(0);});
test('sdk/usage.recovery — failed raw metrics can be retried without demo fallback',async({context,page})=>{const wire=await connect(context,page);await expect(headline(page)).toBeVisible();wire.failures.set('/api/v1/admin/usage/metrics',503);await chooseUsageRange(page,'Last 7 days');await expect(page.getByRole('button',{name:'Retry usage data',exact:true})).toBeVisible();await expect(headline(page)).toHaveCount(0);wire.failures.clear();await page.getByRole('button',{name:'Retry usage data',exact:true}).click();await expect(headline(page).getByText('700',{exact:true})).toBeVisible();});
test('sdk/usage.hosted-tenant-switching — the stable authenticated session survives A/B/A selected-client replacement',async({context,page})=>{
 const wire=await connect(context,page,'P',true);await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();
 async function changeTenant(name:string){
  const expand=page.getByRole('button',{name:'Expand navigation',exact:true});if(await expand.isVisible())await expand.click();
  await page.getByRole('button',{name:'Change tenant',exact:true}).click();await page.getByRole('combobox',{name:'Tenant',exact:true}).click();await page.getByRole('option',{name:new RegExp('^'+name+' · Admin$')}).click();await page.getByRole('button',{name:'Open tenant',exact:true}).click();
  const provider=page.getByRole('combobox',{name:'Hierarchy provider',exact:true}),open=page.getByRole('button',{name:'Open agents',exact:true});await expect.poll(async()=>await provider.count()>0||await open.isEnabled().catch(()=>false)).toBe(true);if(await provider.count()){await provider.click();await page.getByRole('option',{name:'Standalone',exact:true}).click();}await open.click();
  await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Usage',exact:true}).click();await expect(headline(page)).toBeVisible();
 }
 await changeTenant('cost-tenant-b');await expect(headline(page).getByText('77',{exact:true})).toBeVisible();await expect(headline(page).getByText('1,200',{exact:true})).toHaveCount(0);
 await changeTenant('cost-tenant-a');await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.path.endsWith('/metrics')).map(call=>call.headers.get('x-agentflow-tenant'))).toEqual(['cost-tenant-a','cost-tenant-b','cost-tenant-a']);
});

test('sdk/usage.session-expired directs the user to sign in again and returns to Usage', async ({ context, page }) => {
 const wire = await connect(context, page);
 await expect(headline(page)).toBeVisible();

 const settings = '**/api/agentflow/api/v1/settings*';
 let denied = 0;
 await page.route(settings, route => {
  denied++;
  return route.fulfill({ status: 401, json: { message: 'Session expired' } });
 });
 await page.evaluate(() => window.dispatchEvent(new Event('focus')));
 const sessionMessage = 'Your session expired. Sign in again to view Usage.';
 const alert = page.getByRole('alert').filter({ hasText: sessionMessage });
 await expect(alert).toHaveText(sessionMessage);
 const signIn = page.getByRole('button', { name: 'Sign in', exact: true });
 await expect(signIn).toBeEnabled();
 await expect(page.getByRole('button', { name: 'Try again', exact: true })).toHaveCount(0);
 await expect(headline(page)).toHaveCount(0);
 expect(denied).toBe(1);

 await page.unroute(settings);
 const authorization = page.waitForRequest(request => request.isNavigationRequest() &&
  new URL(request.url()).pathname === '/authorize');
 await signIn.press('Enter');
 await authorization;
 await expect(headline(page).getByText('1,200', { exact: true })).toBeVisible();
 await expect(page).toHaveURL(/\/configuration\/usage(?:\?|$)/);
 await expect(alert).toHaveCount(0);

 wire.failures.set('/api/v1/admin/usage/metrics', 401);
 await chooseUsageRange(page, 'Last 7 days');
 await expect(alert).toHaveText(sessionMessage);
 await expect(signIn).toBeEnabled();
 await expect(headline(page)).toHaveCount(0);
});
