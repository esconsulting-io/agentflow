import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {dismissNativeReload} from './native-reload';
import {connect} from './sdk-workspace-fixture';
import {productId} from '../fixtures/sdk-agents-api';
import {brandProfileWire} from '../fixtures/brand-profile';
const original={website_url:'https://example.org',favicon_url:'https://example.org/favicon.ico' as string|null,logo_url:'https://example.org/logo.svg' as string|null,icon_url:null as string|null};
const errors=new WeakMap<Page,string[]>();
test.beforeEach(async({page})=>{const seen:string[]=[];errors.set(page,seen);page.on('pageerror',e=>seen.push(e.message));page.on('console',m=>{if(m.type()==='warning')seen.push(m.text());});page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))seen.push('Unexpected demo request');});await page.addInitScript(()=>{Object.assign(window,{brandAssetErrors:[]});window.addEventListener('error',e=>(window as any).brandAssetErrors.push(e.message));});});
test.afterEach(async({page})=>{expect(errors.get(page)).toEqual([]);expect(await page.evaluate(()=>(window as any).brandAssetErrors??[])).toEqual([]);});
async function setup(context:BrowserContext,page:Page,prepare?:(wire:ReturnType<typeof state>)=>void,query?:string){
 const wire=state();prepare?.(wire);
 await connect(context,page,query,api=>{const fetcher=api.fetcher;api.fetcher=async(input,init)=>{const path=new URL(String(input)).pathname,method=init?.method??'GET';
  if(path.endsWith('/brand-profile')&&method==='GET')return Response.json(brandProfileWire());
  if(path.endsWith('/settings'))return Response.json({settings:{personalization:{nickname:'',role:'',location:'',about_user:''}},user_id:wire.owner,tenant_name:'sdk-tenant'});
  if(path.endsWith('/tenant/brand-assets')){const body=init?.body?JSON.parse(String(init.body)):{};wire.calls.push({method,body,headers:new Headers(init?.headers)});
   if(method==='PUT'){if(wire.status!==200)return Response.json({detail:'Fixture rejection'},{status:wire.status});if(wire.hold)await wire.hold;if(!wire.loseBefore)Object.assign(wire.assets,body);if(wire.lost||wire.loseBefore)api.lostResponses.add('PUT /api/v1/tenant/brand-assets');return Response.json(wire.assets);}
   return Response.json(wire.reads===200?wire.assets:{detail:'Fixture read failure'},{status:wire.reads});
  }return fetcher(input,init);
 };},'/context/brand');return wire;
}
function state(){return{assets:{...original},owner:'sdk-user',status:200,reads:200,lost:false,loseBefore:false,hold:null as Promise<void>|null,calls:[] as {method:string;body:Record<string,unknown>;headers:Headers}[]};}
const field=(page:Page,name:string)=>page.getByRole('textbox',{name,exact:true}),save=(page:Page)=>page.getByRole('button',{name:'Save assets',exact:true});
async function ready(page:Page){await expect(field(page,'Website URL')).toHaveValue(original.website_url,{timeout:15000});}
const writes=(wire:ReturnType<typeof state>)=>wire.calls.filter(c=>c.method==='PUT');
const assetsStatus=(page:Page)=>page.getByRole('region',{name:'Brand assets',exact:true}).getByRole('status');
test('Brand browser Back retains an unsaved draft on cancel and leaves only after explicit discard',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);await page.getByRole('link',{name:'About You',exact:true}).click();await expect(page.getByRole('textbox',{name:'Nickname',exact:true})).toHaveValue('');await page.getByRole('link',{name:'Brand',exact:true}).click();await ready(page);await expect(page).toHaveURL(/\/context\/brand/);await field(page,'Logo URL').fill('https://example.org/back-draft.svg');await expect(save(page)).toBeEnabled();await page.goBack();const keep=page.getByRole('button',{name:'Keep editing',exact:true});await keep.click();await expect(keep).toBeHidden();await expect(page).toHaveURL(/\/context\/brand/);await expect(save(page)).toBeEnabled();await expect(field(page,'Logo URL')).toHaveValue('https://example.org/back-draft.svg');await page.goBack();await page.getByRole('button',{name:'Discard local edits and leave',exact:true}).click();await expect(page).toHaveURL(/\/context\/about-you/);expect(writes(wire)).toHaveLength(0);
});
test('Brand selected product retains canonical tenant ownership and does not apply runtime scope overlays',async({context,page})=>{
 const wire=await setup(context,page,undefined,`provider=standalone&scopeType=product&scopeId=${productId}`);await ready(page);await expect(page.getByRole('form',{name:'Website and logos'}).getByText('Tenant-wide',{exact:true})).toBeVisible();await field(page,'Icon URL').fill('https://example.org/product-visible.svg');await save(page).click();await expect(page.getByRole('status').filter({hasText:'Brand assets saved.'})).toBeVisible();expect(wire.calls.every(c=>!c.headers.has('x-agentflow-scope-id')&&!c.headers.has('x-agentflow-scope-path'))).toBe(true);expect(new URL(page.url()).searchParams.get('scopeId')).toBe(productId);
});
test('Brand rejected assets retry only after an explicit action and website feedback does not invent scan progress',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);wire.status=422;await field(page,'Website URL').fill('https://new.example.org');await save(page).click();const retry=page.getByRole('button',{name:'Retry saving assets',exact:true});await expect(retry).toBeVisible();expect(writes(wire)).toHaveLength(1);wire.status=200;await retry.click();await expect(page.getByRole('status').filter({hasText:'The brand profile may update separately'})).toBeVisible();expect(writes(wire).map(c=>c.body)).toEqual([{website_url:'https://new.example.org'},{website_url:'https://new.example.org'}]);
});
test('Brand deliberate sign out retains Stay signed in and clears unknown local information without replaying the write',async({context,page})=>{
 const wire=await setup(context,page);await context.route('https://login.example.invalid/v2/logout**',route=>route.fulfill({contentType:'text/html',body:'<h1>Synthetic logout complete</h1>'}));await ready(page);wire.lost=true;await field(page,'Icon URL').fill('https://example.org/unknown.svg');await save(page).click();await expect(page.getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await page.getByRole('button',{name:'Expand navigation',exact:true}).click();await page.getByRole('button',{name:'Sign out',exact:true}).filter({visible:true}).click();await page.getByRole('button',{name:'Stay signed in',exact:true}).click();await expect(field(page,'Icon URL')).toHaveValue('https://example.org/unknown.svg');await page.getByRole('button',{name:'Sign out',exact:true}).filter({visible:true}).click();await page.getByRole('alertdialog',{name:'Sign out',exact:true}).getByRole('button',{name:'Sign out',exact:true}).click();await expect(page.getByRole('heading',{name:'Synthetic logout complete',exact:true})).toBeVisible();expect(writes(wire)).toHaveLength(1);
});
test('Brand canonical asset Save uses a sparse nullable SDK update and independent readback, then survives reload',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);
 const favicon=field(page,'Favicon URL');
 await expect(page.getByText('Cleared when saved.',{exact:true})).toHaveCount(0);
 await field(page,'Logo URL').fill('https://example.org/new.svg');await favicon.fill('');
 await expect(favicon).toHaveAccessibleDescription('Cleared when saved.');
 await expect(page.getByText('Cleared when saved.',{exact:true})).toHaveCount(1);
 await save(page).click();
 await expect(page.getByRole('status').filter({hasText:'Brand assets saved.'})).toBeVisible();
 await expect(page.getByText('Cleared when saved.',{exact:true})).toHaveCount(0);
 await expect(page.getByRole('heading',{name:'Website and logos',exact:true})).toBeFocused();
 expect(writes(wire).map(c=>c.body)).toEqual([{favicon_url:null,logo_url:'https://example.org/new.svg'}]);
 expect(wire.calls.every(c=>!c.headers.has('x-agentflow-scope-id'))).toBe(true);
 expect(wire.assets.website_url).toBe(original.website_url);
 await page.screenshot({path:test.info().outputPath('brand-assets-saved.png'),fullPage:true});
 await field(page,'Icon URL').fill('https://example.org/not-saved.svg');await expect(assetsStatus(page)).toContainText('Unsaved asset edits.');
 const leave=page.waitForEvent('dialog'),reload=page.reload();await(await leave).accept();await reload;
 await expect(field(page,'Logo URL')).toHaveValue('https://example.org/new.svg',{timeout:15000});await expect(favicon).toHaveValue('');
});
test('Brand invalid and unsafe URL schemes cannot dispatch and the form explains absolute URL input',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);const logo=field(page,'Logo URL');
 await expect(save(page)).toHaveCount(0);
 await logo.fill('javascript:alert(1)');
 await expect(save(page)).toBeDisabled();
 await expect(logo).toHaveAttribute('aria-invalid','true');
 await expect(logo).toHaveAccessibleDescription(/Enter an absolute http:\/\/ or https:\/\/ URL/);
 await expect(field(page,'Icon URL')).not.toHaveAttribute('aria-invalid','true');
 expect(writes(wire)).toHaveLength(0);
 await logo.fill('https://example.org/valid.svg');
 await expect(logo).not.toHaveAttribute('aria-invalid','true');
 await expect(save(page)).toBeEnabled();
});
test('Brand preflight conflicts retain edits and require explicit Use my edits while preserving unrelated current assets',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);await field(page,'Logo URL').fill('https://example.org/mine.svg');wire.assets.logo_url='https://example.org/concurrent.svg';wire.assets.favicon_url='https://example.org/concurrent.ico';await save(page).click();await expect(page.getByRole('definition').filter({hasText:'concurrent.svg'})).toBeVisible();await expect(field(page,'Logo URL')).toHaveValue('https://example.org/mine.svg');await expect(field(page,'Favicon URL')).toHaveValue('https://example.org/concurrent.ico');expect(writes(wire)).toHaveLength(0);await page.screenshot({path:'/tmp/standalone-brand-assets-conflict.png',fullPage:true});await page.getByRole('button',{name:'Use my edits',exact:true}).click();await expect(page.getByRole('status').filter({hasText:'Brand assets saved.'})).toBeVisible();expect(writes(wire).map(c=>c.body)).toEqual([{logo_url:'https://example.org/mine.svg'}]);expect(wire.assets.favicon_url).toBe('https://example.org/concurrent.ico');
});
test('Brand a lost applied acknowledgment confirms with reads and never repeats the asset update',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);wire.lost=true;await field(page,'Logo URL').fill('https://example.org/applied.svg');await save(page).click();await expect(page.getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await page.screenshot({path:'/tmp/standalone-brand-assets-uncertain.png',fullPage:true});await page.getByRole('button',{name:'Check saved state',exact:true}).click();await expect(page.getByRole('status').filter({hasText:'Brand assets confirmed saved.'})).toBeVisible();expect(writes(wire)).toHaveLength(1);
});
test('Brand unresolved outcomes keep edits through Back and leave only after explicit discard without replay',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);wire.loseBefore=true;await field(page,'Logo URL').fill('https://example.org/unknown.svg');await save(page).click();await page.getByRole('button',{name:'Check saved state',exact:true}).click();await expect(page.getByRole('alert').filter({hasText:'do not confirm'})).toBeVisible();await page.getByRole('link',{name:'Wiki',exact:true}).click();await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(field(page,'Logo URL')).toHaveValue('https://example.org/unknown.svg');await page.getByRole('link',{name:'Wiki',exact:true}).click();await page.getByRole('button',{name:'Discard local edits and leave',exact:true}).click();await expect(page).toHaveURL(/\/context\/wiki/);expect(writes(wire)).toHaveLength(1);
});
test('Brand a definite rejection preserves edits for explicit retry and a server permission denial disables further writes',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);wire.status=422;await field(page,'Logo URL').fill('https://example.org/retry.svg');await save(page).click();await expect(page.getByRole('button',{name:'Retry saving assets',exact:true})).toBeVisible();await expect(field(page,'Logo URL')).toHaveValue('https://example.org/retry.svg');wire.status=403;await page.getByRole('button',{name:'Retry saving assets',exact:true}).click();await expect(page.getByRole('alert').filter({hasText:'Brand changes require'})).toBeVisible();await expect(field(page,'Logo URL')).toBeDisabled();expect(writes(wire)).toHaveLength(2);
});
test('Brand read failures are retryable without inventing empty assets and owner changes clear a private draft before write',async({context,page})=>{
 const wire=await setup(context,page,w=>w.reads=503);await page.getByRole('button',{name:'Retry loading brand assets',exact:true}).click({trial:true});expect(await field(page,'Website URL').count()).toBe(0);wire.reads=200;await page.getByRole('button',{name:'Retry loading brand assets',exact:true}).click();await ready(page);await field(page,'Logo URL').fill('https://example.org/private.svg');wire.owner='replacement';await save(page).click();await expect(page.getByRole('alert').filter({hasText:'original Brand session ended'})).toBeVisible();await expect(field(page,'Logo URL')).toHaveCount(0);expect(writes(wire)).toHaveLength(0);
});
test('Brand narrow RTL retains native fields and keyboard Save without overflow and reload keeps the draft on cancel',async({context,page})=>{
 const wire=await setup(context,page);await ready(page);await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');
 const icon=field(page,'Icon URL');const clear=page.getByRole('button',{name:'Clear asset edits',exact:true});
 await icon.fill('https://example.org/icon.svg');await icon.focus();
 await page.keyboard.press('Tab');await expect(clear).toBeFocused();
 await page.keyboard.press('Tab');await expect(save(page)).toBeFocused();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.screenshot({path:test.info().outputPath('brand-asset-narrow-rtl.png'),fullPage:true});
 await dismissNativeReload(page);await expect(icon).toHaveValue('https://example.org/icon.svg');
 await clear.click();await expect(icon).toHaveValue('');await expect(save(page)).toHaveCount(0);
 await expect(page.getByRole('heading',{name:'Website and logos',exact:true})).toBeFocused();
 expect(writes(wire)).toHaveLength(0);
});
