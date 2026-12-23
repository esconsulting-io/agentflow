import { availabilityButton, changeAvailability, resetAvailability, expectAvailability } from './availability-actions';
import {expect,test,type Request} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import {sdkGuardrailsWire} from '../fixtures/sdk-guardrails-api';
import {productId} from '../fixtures/sdk-agents-api';
import {guardrailsDeferred} from '../fixtures/guardrails-api';
import { clickSettledClose } from './drawer-actions';
test.use({viewport:{width:1600,height:1000}});
async function capture(page:any,name:string){if(process.env.GUARDRAILS_SDK_CAPTURE_DIR)await page.screenshot({path:test.info().outputPath(`${name}.png`),fullPage:true});}
const panel=(page:any)=>page.locator('acorn-panel[label="Guardrail details"]');
const table=(page:any)=>page.getByRole('table',{name:'Guardrails',exact:true});
const observations=new WeakMap<object,{errors:string[];demoRequests:string[]}>();
test.afterEach(async({page})=>{const seen=observations.get(page);expect(seen?.errors??[],'uncaught browser errors').toEqual([]);expect(seen?.demoRequests??[],'live mode must never fetch demo Guardrails').toEqual([]);const errors=await page.evaluate(()=>(window as unknown as {guardrailsBrowserErrors?:string[]}).guardrailsBrowserErrors);if(errors)expect(errors,'window browser errors').toEqual([]);});
async function live(page:any,context:any,scoped=false,wire=sdkGuardrailsWire(),tenant?:string){
 await page.addInitScript(()=>{const errors:string[]=[];Object.assign(window,{guardrailsBrowserErrors:errors});window.addEventListener('error',event=>errors.push(event.message));});
 const errors:string[]=[],demoRequests:string[]=[];observations.set(page,{errors,demoRequests});page.on('pageerror',(error:Error)=>errors.push(error.message));page.on('request',(request:Request)=>{if(request.url().includes('/demo/guardrails'))demoRequests.push(request.url());});
 await connect(context,page,`provider=standalone&scopeType=${scoped?'product':'tenant'}${scoped?'&scopeId='+productId:''}${tenant?'&tenant='+tenant:''}`,api=>{api.fetcher=wire.fetcher;},'/configuration/guardrails');
 return {wire,errors};
}
test('SDK Guardrails tenant entry edits, validates, independently confirms Save and stages defaults',async({page,context})=>{
 const {wire,errors}=await live(page,context);await expect(table(page).locator('tbody tr')).toHaveCount(3);
 await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();
 const policy=panel(page).getByRole('textbox',{name:'Policy',exact:true}),save=panel(page).getByRole('button',{name:'Save',exact:true});await policy.fill('');await expect(save).toBeDisabled();await expect(panel(page).getByText('Policy is required.',{exact:true}).filter({visible:true})).toBeVisible();
 await policy.fill('SDK confirmed policy');await save.click();await expect(save).toHaveCount(0);expect(wire.inspect().records[0].policy).toBe('SDK confirmed policy');
 await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();await panel(page).getByRole('button',{name:'Reset to default',exact:true}).click();await expect(policy).toHaveValue('Protect personal information.');expect(wire.calls.filter(c=>c.method==='PATCH'&&c.path.includes('/guardrails/'))).toHaveLength(1);expect(errors).toEqual([]);await capture(page,'sdk-tenant-default-draft-wide');
 await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.locator('html').evaluate(el=>el.setAttribute('dir','rtl'));await save.scrollIntoViewIfNeeded();await expect(save).toBeInViewport({ratio:1});await expect(panel(page).getByRole('button',{name:'Clear changes',exact:true})).toBeInViewport({ratio:1});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await capture(page,'sdk-tenant-draft-narrow-rtl');
});

test('SDK tenant enablement preserves an invalid hidden configuration draft and changes only confirmed settings',async({page,context})=>{
 const fixture=sdkGuardrailsWire();fixture.state().records[0].available=true;const {wire}=await live(page,context,false,fixture);await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();await panel(page).getByRole('textbox',{name:'Policy',exact:true}).fill('');await clickSettledClose(panel(page).getByRole('button',{name:'Close guardrail details',exact:true}));
 const row=table(page).getByRole('row',{name:/PII detection/});await changeAvailability(row.getByRole('button',{name:/ availability,/}));await expectAvailability(row.getByRole('button',{name:/ availability,/}), false);await expect.poll(()=>wire.inspect().records[0].available).toBe(false);expect(wire.inspect().records[0].policy).toBe('Do not disclose personal data.');expect(wire.inspect().records[0].available).toBe(false);
 await row.getByRole('button',{name:'PII detection',exact:true}).click();await expect(panel(page).getByRole('textbox',{name:'Policy',exact:true})).toHaveValue('');expect(wire.calls.filter(c=>c.method==='PATCH').at(-1)!.body).toMatchObject({available:false,policy:'Do not disclose personal data.'});expect(wire.calls.filter(c=>c.method==='PATCH')).toHaveLength(1);
});

test('SDK Save rejection retains the draft for explicit retry; accepted write with failed readback requires Check',async({page,context})=>{
 const {wire}=await live(page,context);await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();const policy=panel(page).getByRole('textbox',{name:'Policy',exact:true}),save=panel(page).getByRole('button',{name:'Save',exact:true});await policy.fill('Retried SDK policy');
 wire.failures.set('PATCH /api/v1/guardrails/pii_detection',422);await save.click();await expect(panel(page).getByRole('alert')).toContainText('Couldn’t save guardrail.');await expect(policy).toHaveValue('Retried SDK policy');expect(wire.inspect().records[0].policy).toBe('Do not disclose personal data.');
 wire.failures.clear();wire.setBefore(async call=>{if(call.method==='PATCH')wire.failures.set('GET /api/v1/guardrails',503);});await save.click();const check=panel(page).getByRole('button',{name:'Check saved state',exact:true});await expect(check).toBeVisible();expect(wire.inspect().records[0].policy).toBe('Retried SDK policy');wire.failures.clear();await check.click();await expect(check).toHaveCount(0);await expect(save).toHaveCount(0);expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(2);
});

test('SDK revoked permission disables the open draft and a replacement actor gets fresh records',async({page,context})=>{
 const {wire}=await live(page,context);await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();const policy=panel(page).getByRole('textbox',{name:'Policy',exact:true});await policy.fill('Former actor draft');wire.identities.get('local-fixture-access-token')!.manage=false;await panel(page).getByRole('button',{name:'Save',exact:true}).click();await expect(policy).toBeDisabled();expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(0);
 wire.identities.set('local-fixture-access-token',{tenant:'guardrails-b',user:'replacement-user',manage:true});await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(panel(page)).toHaveCount(0);await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await expect(panel(page).getByText('Independently saved tenant B policy',{exact:true})).toBeVisible();await expect(panel(page).getByText('Former actor draft',{exact:true})).toHaveCount(0);
});

test('SDK malformed catalog is a retryable error with no demo fallback',async({page,context})=>{
 const wire=sdkGuardrailsWire();wire.setTransform((call,value)=>call.path==='/api/v1/guardrails'?{}:value);
 await live(page,context,false,wire);await expect(page.getByRole('alert')).toContainText('Couldn’t load guardrails.');await expect(page.getByRole('heading',{name:'No guardrails available',exact:true})).toHaveCount(0);wire.setTransform((_call,value)=>value);await page.getByRole('button',{name:'Retry loading guardrails',exact:true}).click();await expect(table(page).locator('tbody tr')).toHaveCount(3);
});

test('SDK standalone tenant replacement retains Keep editing and opens fresh authorized tenant records',async({page,context})=>{
 await context.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();config.agentflow.tenantMode='standalone';await route.fulfill({json:config});});const {wire}=await live(page,context,false,sdkGuardrailsWire(),'guardrails-a');
 await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();await panel(page).getByRole('textbox',{name:'Policy',exact:true}).fill('Tenant A local draft');await page.getByRole('button',{name:'Expand navigation',exact:true}).press('Enter');
 await page.getByRole('button',{name:'Change workspace',exact:true}).filter({visible:true}).press('Enter');await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(panel(page).getByRole('textbox',{name:'Policy',exact:true})).toHaveValue('Tenant A local draft');
 await page.getByRole('button',{name:'Change workspace',exact:true}).filter({visible:true}).press('Enter');await page.getByRole('button',{name:'Discard changes',exact:true}).click();await page.getByRole('combobox',{name:'Tenant',exact:true}).click();await page.getByRole('option',{name:'guardrails-b',exact:true}).click();await page.getByRole('button',{name:'Open tenant',exact:true}).click();
 await page.getByRole('combobox',{name:'Hierarchy provider',exact:true}).click();await page.getByRole('option',{name:'Standalone',exact:true}).click();await page.getByRole('button',{name:'Open Guardrails',exact:true}).click();await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await expect(panel(page).getByText('Independently saved tenant B policy',{exact:true})).toBeVisible();expect(new URL(page.url()).searchParams.get('tenant')).toBe('guardrails-b');
 expect(wire.calls.filter(call=>call.path==='/api/v1/guardrails').map(call=>call.headers.get('x-agentflow-tenant'))).toEqual(expect.arrayContaining(['guardrails-a','guardrails-b']));expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(0);expect(wire.inspect('guardrails-a').records[0].policy).toBe('Do not disclose personal data.');
});
test('SDK scoped Guardrails uses binding availability and local Reset with read-only detail',async({page,context})=>{
 const {wire,errors}=await live(page,context,true),row=table(page).getByRole('row',{name:/PII detection/});await expect(row).toBeVisible();await changeAvailability(row.getByRole('button',{name:/ availability,/}));await expectAvailability(row.getByRole('button',{name:/ availability,/}), true);await expect(row.getByRole('button',{name:/ availability,/})).toHaveAttribute('aria-description',/Overridden for/);await capture(page,'sdk-scoped-local-override');
 await resetAvailability(availabilityButton(row,'PII detection'));await expect(row.getByRole('button',{name:/ availability,/})).toHaveAttribute('aria-description',/from Tenant/);await expectAvailability(row.getByRole('button',{name:/ availability,/}), false);
 await row.getByRole('button',{name:'PII detection',exact:true}).click();await expect(panel(page)).toBeVisible();await expect(panel(page).getByRole('button',{name:'Edit configuration',exact:true})).toHaveCount(0);
 expect(wire.inspect().records[0].enabled).toBe(true);expect(wire.calls.filter(c=>c.path.includes('/guardrails/')&&c.method!=='GET')).toHaveLength(0);expect(errors).toEqual([]);
});

for (const scoped of [false, true]) {
 test(`SDK Guardrails ${scoped?'scoped':'tenant'} availability updates while saving and rolls back on rejection`, async ({page,context}) => {
  const fixture=sdkGuardrailsWire();
  if(!scoped)fixture.state().records[0].available=true;
  const {wire}=await live(page,context,scoped,fixture);
  const row=table(page).getByRole('row',{name:/PII detection/}),control=row.getByRole('button',{name:/ availability,/});
  const method=scoped?'PUT':'PATCH';
  const path=scoped?'/api/v1/admin/scopes/resource-bindings':'/api/v1/guardrails/pii_detection';
  const writes=()=>wire.calls.filter(call=>call.method===method&&call.path===path);
  const held=guardrailsDeferred();
  wire.setBefore(async call=>{if(call.method===method&&call.path===path)await held.promise;});
  wire.failures.set(`${method} ${path}`,422);

  const initial=scoped?false:true;
  await expectAvailability(control, initial);
  await changeAvailability(control);
  try {
   await expect.poll(()=>writes().length).toBe(1);
   await expectAvailability(control, !initial);
   await expect(control).toBeDisabled();
   if(scoped)await expect(row.getByRole('button',{name:/ availability,/})).toHaveAttribute('aria-description',/from Tenant/);
  } finally {
   held.resolve();
  }
  const alert=scoped?page.getByRole('alert').filter({hasText:'Couldn’t update scoped guardrail availability.'}):row.getByRole('alert');
  await expect(alert).toBeVisible();
  await expectAvailability(control, initial);
  expect(writes()).toHaveLength(1);

  wire.failures.clear();
  if(scoped)await page.getByRole('button',{name:'Retry guardrails',exact:true}).click();
  await expect(control).toBeEnabled();
  await changeAvailability(control);
  await expect(control).toBeEnabled();
  await expectAvailability(control, !initial);
  if(scoped)await expect(row.getByRole('button',{name:/ availability,/})).toHaveAttribute('aria-description',/Overridden for/);
  await expect(alert).toHaveCount(0);
  expect(writes()).toHaveLength(2);
 });
}

test('SDK Guardrails availability stays optimistic until an unconfirmed write is checked', async ({page,context}) => {
 const fixture=sdkGuardrailsWire();
 fixture.state().records[0].available=true;
 const {wire}=await live(page,context,false,fixture);
 const control=availabilityButton(table(page),'PII detection');
 const writePath='/api/v1/guardrails/pii_detection';
 wire.outcomes.set(`PATCH ${writePath}`,'lost-before');
 await expectAvailability(control, true);
 await changeAvailability(control);
 const check=page.getByRole('button',{name:'Check saved state: PII detection',exact:true});
 await expect(check).toBeVisible();
 await expectAvailability(control, false);
 await expect(control).toBeDisabled();
 await check.click();
 await expectAvailability(control, true);
 await expect(control).toBeEnabled();
 expect(wire.calls.filter(call=>call.method==='PATCH'&&call.path===writePath)).toHaveLength(1);
});

test('SDK Guardrails lost response stays unconfirmed and Check never repeats the mutation',async({page,context})=>{
 const {wire,errors}=await live(page,context);await table(page).getByRole('button',{name:'PII detection',exact:true}).click();await panel(page).getByRole('button',{name:'Edit configuration',exact:true}).click();await panel(page).getByRole('textbox',{name:'Policy',exact:true}).fill('Applied response lost');wire.outcomes.set('PATCH /api/v1/guardrails/pii_detection','lost-after');await panel(page).getByRole('button',{name:'Save',exact:true}).click();
 const check=panel(page).getByRole('button',{name:'Check saved state',exact:true});await expect(check).toBeVisible();await capture(page,'sdk-unknown-outcome-recovery');await check.click();await expect(check).toHaveCount(0);await expect(panel(page).getByText('Applied response lost',{exact:true})).toBeVisible();expect(wire.calls.filter(c=>c.method==='PATCH')).toHaveLength(1);expect(errors).toEqual([]);
});
