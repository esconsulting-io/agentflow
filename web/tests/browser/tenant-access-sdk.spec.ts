import {providerDrawer} from './model-access-fixture';
import { viewportWidths } from './viewport-lanes';
import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import {modelAccessSdkWire} from '../fixtures/sdk-model-access-api';
import { clickSettledClose } from './drawer-actions';

async function standalone(context:BrowserContext,page:Page,query='provider=standalone&scopeType=tenant',path='/configuration/agents',tenantSwitching=false){
 const wire=modelAccessSdkWire({standalone:true}),guarded:string[]=[];
 await context.route('**/api/runtime-config',async route=>{const response=await route.fetch();const config=await response.json();if(tenantSwitching)config.agentflow.tenantSwitching=true;else config.agentflow.tenantMode='standalone';await route.fulfill({json:config});});
 const result=await connect(context,page,query,api=>{const core=api.fetcher;api.fetcher=async(input,init)=>{
  const path=new URL(String(input)).pathname,tenant=new Headers(init?.headers).get('x-agentflow-tenant');
  if(path.endsWith('/standalone/access/tenants')||path.endsWith('/settings')||path.includes('/llm/config'))return wire.fetcher(input,init);
  guarded.push(path);if(!tenant||wire.grants.get(tenant)!=='admin')return Response.json({detail:'Synthetic signed tenant grant required'},{status:403});
  return core(input,init);
 };},path);
 return{...result,wire,guarded};
}
test('standalone SDK entry chooses a server-authorized tenant before any product or Model data',async({page,context})=>{
 const {wire,guarded}=await standalone(context,page);await expect(page.getByRole('button',{name:'Sign in',exact:true})).toHaveCount(0);
 await expect(page.getByRole('heading',{name:'Choose your workspace',exact:true})).toBeVisible();
 await expect(page.getByRole('combobox',{name:'Tenant',exact:true})).toBeVisible();expect(guarded).toEqual([]);
 await page.getByRole('combobox',{name:'Tenant',exact:true}).click();await page.getByRole('option',{name:'standalone_dev_a',exact:true}).click();
 await page.getByRole('button',{name:'Open tenant',exact:true}).click();await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Model Access',exact:true}).click();
 await expect(page.getByRole('table',{name:'Model providers',exact:true})).toBeVisible();expect(new URL(page.url()).searchParams.get('tenant')).toBe('standalone_dev_a');
 expect(wire.calls.filter(call=>call.path.includes('/llm/config')).every(call=>call.tenantHeader==='standalone_dev_a'&&Object.keys(call.scopeHeaders).length===0)).toBe(true);
});
test('main tenant switching restores an authorized Model Access deep link without scope headers',async({page,context})=>{
 const {wire}=await standalone(context,page,'tenant=standalone_dev_a&provider=standalone&scopeType=tenant','/configuration/model-access',true);
 await expect(page.getByRole('table',{name:'Model providers',exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Open Anthropic',exact:true}).click();
 await expect(providerDrawer(page).getByText('Tenant: standalone_dev_a',{exact:true})).toBeVisible();
 const reads=wire.calls.filter(call=>call.path.includes('/llm/config'));
 expect(reads.some(call=>call.path==='/api/v1/llm/config')).toBe(true);
 expect(reads.every(call=>call.tenantHeader==='standalone_dev_a'&&Object.keys(call.scopeHeaders).length===0)).toBe(true);
 expect(wire.calls.filter(call=>call.method!=='GET')).toEqual([]);
});

for(const width of viewportWidths([1440,390]))test(`standalone native tenant keyboard flow and provider target remain clear at ${width}`,{ tag: '@viewport-matrix' }, async({page,context})=>{
 await page.setViewportSize({width,height:900});const {wire}=await standalone(context,page,'provider=standalone&scopeType=tenant','/configuration/model-access');wire.state('standalone_dev_a').config.mode='byo';
 const tenant=page.getByRole('combobox',{name:'Tenant',exact:true});await expect(tenant).toBeVisible();
 await page.getByRole('button',{name:'Sign out',exact:true}).focus();await page.keyboard.press('Tab');await expect(tenant).toBeFocused();
 await tenant.press('Enter');await page.getByRole('option',{name:'standalone_dev_a',exact:true}).press('Enter');await tenant.press('Tab');await expect(page.getByRole('button',{name:'Open tenant',exact:true})).toBeFocused();
 await page.screenshot({path:test.info().outputPath(`native-tenant-${width}.png`)});await page.keyboard.press('Enter');
 await page.getByRole('table',{name:'Model providers',exact:true}).getByRole('button',{name:'Open OpenAI',exact:true}).click();const panel=providerDrawer(page);
 await expect(panel.getByLabel('API key',{exact:true})).toHaveValue('');await page.screenshot({path:test.info().outputPath(`native-provider-${width}.png`)});
 await expect(panel.getByText('Tenant: standalone_dev_a',{exact:true})).toBeVisible();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+1)).toBe(true);
});
test('standalone SDK entry refuses an unlisted restored tenant instead of loading a fallback tenant',async({page,context})=>{
 const {wire,guarded}=await standalone(context,page,'tenant=not-in-server-grants&provider=standalone&scopeType=tenant');
 await expect(page.getByRole('alert')).toContainText(/authorized tenant|tenant.*access/i);await expect(page.getByRole('table',{name:'Model providers',exact:true})).toHaveCount(0);
 expect(guarded).toEqual([]);expect(wire.calls.filter(call=>call.path.includes('/llm/config'))).toEqual([]);
});

test('standalone tenant replacement and guarded browser history clear credential drafts and independently reload the authorized tenant',async({page,context})=>{
 const {wire}=await standalone(context,page,'tenant=standalone_dev_a&provider=standalone&scopeType=tenant');
 const a=wire.state('standalone_dev_a'),b=wire.state('standalone_dev_b');a.config.mode='byo';b.config.mode='byo';b.config.configurations[0].key_last_four='BETA';const beforeA=a.inspect(),beforeB=b.inspect();
 const navigation=()=>page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Model Access',exact:true});
 const panel=()=>providerDrawer(page);
 const openProvider=async()=>{await page.getByRole('table',{name:'Model providers',exact:true}).getByRole('button',{name:'Open OpenAI',exact:true}).click();await expect(panel().getByLabel('API key',{exact:true})).toBeVisible();};
 await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();await navigation().click();await page.getByRole('button',{name:'Expand navigation',exact:true}).click();await openProvider();await panel().getByLabel('API key',{exact:true}).fill('fixture-only-tenant-a-draft');
 const close=panel().getByRole('button',{name:'Close provider details',exact:true});
 await expect(page.getByRole('button',{name:'Change workspace',exact:true})).toHaveCount(0);
 await clickSettledClose(close);const providerDecision=page.getByRole('alertdialog',{name:'Unsaved provider changes',exact:true});
 await providerDecision.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(panel().getByLabel('API key',{exact:true})).toHaveValue('fixture-only-tenant-a-draft');
 await clickSettledClose(close);await providerDecision.getByRole('button',{name:'Discard changes',exact:true}).click();
 await page.getByRole('button',{name:'Change workspace',exact:true}).click();
 const decision=page.getByRole('alertdialog',{name:'Unsaved model access changes',exact:true});
 await page.getByRole('combobox',{name:'Tenant',exact:true}).click();await page.getByRole('option',{name:'standalone_dev_b',exact:true}).click();await page.getByRole('button',{name:'Open tenant',exact:true}).click();
 await page.getByRole('combobox',{name:'Hierarchy provider',exact:true}).click();await page.getByRole('option',{name:'Standalone',exact:true}).click();await page.getByRole('button',{name:'Open Model Access',exact:true}).click();
 await openProvider();await expect(panel().getByText('Tenant: standalone_dev_b',{exact:true})).toBeVisible();await expect(panel()).toContainText('BETA');await expect(panel().getByLabel('API key',{exact:true})).toHaveValue('');await panel().getByLabel('API key',{exact:true}).fill('fixture-only-tenant-b-draft');
 await page.goBack();await expect(decision).toBeVisible();expect(new URL(page.url()).searchParams.get('tenant')).toBe('standalone_dev_b');
 await decision.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();
 await navigation().click();await openProvider();await expect(panel()).toContainText('FAKE');await expect(panel().getByLabel('API key',{exact:true})).toHaveValue('');expect(new URL(page.url()).searchParams.get('tenant')).toBe('standalone_dev_a');
 expect(a.inspect()).toEqual(beforeA);expect(b.inspect()).toEqual(beforeB);expect(wire.calls.filter(call=>call.method!=='GET')).toEqual([]);
});
