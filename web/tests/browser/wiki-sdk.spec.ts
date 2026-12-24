import { chooseDrawerAction, drawerActionTrigger } from './drawer-actions';
import {test,expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';

const observations=new WeakMap<Page,{errors:string[];demo:string[]}>();
test.use({viewport:{width:1440,height:1000}});
test.beforeEach(async({page})=>{const found={errors:[] as string[],demo:[] as string[]};observations.set(page,found);page.on('pageerror',e=>found.errors.push(e.message));page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))found.demo.push(r.url());});await page.addInitScript(()=>{window.__wikiErrors=[];window.addEventListener('error',e=>window.__wikiErrors!.push(e.message));});});
test.afterEach(async({page})=>{expect(observations.get(page)).toEqual({errors:[],demo:[]});if(!page.isClosed())expect(await page.evaluate(()=>window.__wikiErrors)).toEqual([]);});
declare global {interface Window {__wikiErrors?:string[]}}

type StoredPage={path:string;content:string;created_at:string;updated_at:string};
type WikiWire={owner:string;writeStatus:number;readStatus:number;listStatus:number;listDetail:string;loseSave:boolean;loseDelete:boolean;calls:{method:string;path:string;body:Record<string,unknown>|null;query:URLSearchParams}[];pages:Map<string,StoredPage>};
async function setup(context:BrowserContext,page:Page,prepare?:(wire:WikiWire)=>void,query?:string){
 await connect(context,page,query);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible({timeout:15000});
 const wire:WikiWire={owner:'sdk-user',writeStatus:200,readStatus:200,listStatus:200,listDetail:'Fixture list unavailable',loseSave:false,loseDelete:false,calls:[],pages:new Map([['team/intro.md',{path:'team/intro.md',content:'# Team intro\n\nFictitious saved project notes.',created_at:'2026-11-19T12:00:00Z',updated_at:'2026-11-19T12:01:00.123456Z'}]])};prepare?.(wire);let version=123456;
 await context.route('**/api/agentflow/api/v1/settings',r=>r.fulfill({json:{settings:{},user_id:wire.owner,tenant_name:'sdk-tenant'}}));
 await context.route('**/api/agentflow/api/v1/wiki/**',async route=>{
  const request=route.request(),url=new URL(request.url()),method=request.method(),body=request.postDataJSON() as Record<string,unknown>|null,path=method==='PUT'&&typeof body?.path==='string'?body.path:url.searchParams.get('path')??'';wire.calls.push({method,path:url.pathname,body,query:new URLSearchParams(url.search)});
  const reply=(status:number,json:unknown)=>route.fulfill({status,json}).catch(()=>{});
  if(url.pathname.endsWith('/tree')||url.pathname.endsWith('/search')){
   if(wire.listStatus!==200){await reply(wire.listStatus,{detail:wire.listDetail});return;}
   const query=url.searchParams.get('query')??'',values=[...wire.pages.values()].filter(v=>(v.path+' '+v.content).toLowerCase().includes(query.toLowerCase())),start=Number(url.searchParams.get('cursor')?.match(/^fixture-page-(\d+)$/)?.[1]??0),entries=values.slice(start,start+2),has_more=values.length>start+2,next_cursor=has_more?`fixture-page-${start+2}`:null;
   await reply(200,url.pathname.endsWith('/search')?{matches:entries.map(v=>({path:v.path,line_number:1,snippet:v.content,match_type:'content'})),has_more,next_cursor}:{entries:entries.map(v=>({kind:'page',path:v.path,size_chars:v.content.length,created_at:v.created_at,updated_at:v.updated_at})),has_more,next_cursor});return;
  }
  const previous=wire.pages.get(path);
  if(method==='PUT'||method==='DELETE'){
   if(wire.writeStatus!==200){await reply(wire.writeStatus,{detail:'Fixture write rejected'});return;}
   const expected=method==='PUT'?body?.expected_updated_at:url.searchParams.get('expected_updated_at');
   if(previous?expected!==previous.updated_at:expected!==undefined&&expected!==null){await reply(409,{detail:'Wiki page changed'});return;}
   if(method==='DELETE'){wire.pages.delete(path);if(wire.loseDelete){wire.loseDelete=false;await route.abort('connectionreset');}else await route.fulfill({status:204}).catch(()=>{});return;}
   if(typeof body?.content!=='string'||!path){await reply(422,{detail:'Missing page fields'});return;}
   const value={path,content:body.content,created_at:previous?.created_at??'2026-11-19T12:00:00Z',updated_at:`2026-11-19T12:02:00.${++version}`};wire.pages.set(path,value);
   if(wire.loseSave){wire.loseSave=false;await route.abort('connectionreset');}else await reply(200,value);return;
  }
  if(wire.readStatus!==200){await reply(wire.readStatus,{detail:'Fixture read unavailable'});return;}
  await reply(previous?200:404,previous??{detail:'Wiki page not found'});
 });
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Wiki',exact:true}).click();
 return wire;
}

test('Wiki browses actual SDK pages and opens saved Markdown without demo fallback',async({context,page})=>{
 const wire=await setup(context,page);const link=page.getByRole('link',{name:'team/intro.md',exact:true});await expect(link).toBeVisible();await link.click();
 const panel=page.locator('acorn-panel[label="Wiki page"]');await expect(panel.getByRole('heading',{name:'team/intro.md',exact:true})).toBeVisible();await expect(panel.getByRole('heading',{name:'Team intro',exact:true})).toBeVisible();await expect(panel).toContainText('Fictitious saved project notes.');expect(wire.calls.every(call=>call.method==='GET')).toBe(true);await panel.getByRole('button',{name:'Close Wiki page',exact:true}).click();await expect(link).toBeFocused();
});

test('Wiki page rows share a full-row hover and keyboard focus highlight', async ({ context, page }) => {
  await setup(context, page, wire => {
    wire.pages.set('team/planning.md', { ...wire.pages.get('team/intro.md')!, path: 'team/planning.md' });
  });
  const table = page.getByRole('table', { name: 'Wiki pages' });
  const firstLink = table.getByRole('link', { name: 'team/intro.md', exact: true });
  const secondLink = table.getByRole('link', { name: 'team/planning.md', exact: true });
  const firstRow = table.getByRole('row').filter({ has: page.getByRole('link', { name: 'team/intro.md', exact: true }) });
  const secondRow = table.getByRole('row').filter({ has: page.getByRole('link', { name: 'team/planning.md', exact: true }) });
  await expect(firstLink).toBeVisible();
  const firstDate = firstRow.getByRole('cell');
  const idle = await firstDate.evaluate(cell => getComputedStyle(cell).backgroundColor);
  await firstDate.hover();
  const highlight = await firstDate.evaluate(cell => getComputedStyle(cell).backgroundColor);
  expect(highlight).not.toBe(idle);
  await expect(firstRow.getByRole('rowheader')).toHaveCSS('background-color', highlight);

  const search = page.getByRole('searchbox', { name: 'Search Wiki' });
  await search.click();
  await expect(firstDate).toHaveCSS('background-color', idle);
  await page.keyboard.press('Tab');
  await expect(firstLink).toBeFocused();
  await expect(firstLink).toHaveCSS('outline-style', 'none');
  await expect(firstRow.getByRole('rowheader')).toHaveCSS('background-color', highlight);
  await expect(firstDate).toHaveCSS('background-color', highlight);

  await page.keyboard.press('Tab');
  await expect(secondLink).toBeFocused();
  await expect(firstDate).toHaveCSS('background-color', idle);
  await expect(secondRow.getByRole('rowheader')).toHaveCSS('background-color', highlight);
  await expect(secondRow.getByRole('cell')).toHaveCSS('background-color', highlight);

  await page.emulateMedia({ forcedColors: 'active' });
  await expect(secondLink).toHaveCSS('outline-style', 'solid');
  await page.emulateMedia({ forcedColors: 'none' });
  await page.keyboard.press('Enter');
  await expect(panel(page).getByRole('heading', { name: 'team/planning.md', exact: true })).toBeVisible();
});

const panel=(page:Page)=>page.locator('acorn-panel[label="Wiki page"]');
const creation=(page:Page)=>page.getByRole('main',{name:'New Wiki page',exact:true});
async function edit(page:Page){await page.getByRole('link',{name:'team/intro.md',exact:true}).click();await panel(page).getByRole('button',{name:'Edit page',exact:true}).click();await expect(panel(page).getByRole('textbox',{name:'Page content (required)',exact:true})).toBeVisible();}

test('Wiki creates and edits actual persisted pages using exact optimistic versions',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('button',{name:'New page',exact:true}).click();await creation(page).getByRole('textbox',{name:'Page path (required)',exact:true}).fill('projects/new.md');await creation(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# New project\n\nFictitious new notes.');await creation(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'New project',exact:true})).toBeVisible();const first=wire.pages.get('projects/new.md')!;
 await panel(page).getByRole('button',{name:'Edit page',exact:true}).click();await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Revised project');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Revised project',exact:true})).toBeVisible();const writes=wire.calls.filter(call=>call.method==='PUT');expect(writes).toHaveLength(2);expect(Object.hasOwn(writes[0]!.body!,'expected_updated_at')).toBe(false);expect(writes[1]!.body!.expected_updated_at).toBe(first.updated_at);expect(wire.pages.get(first.path)?.content).toBe('# Revised project');await page.screenshot({path:'/tmp/standalone-wiki-saved.png',fullPage:true});
 await panel(page).getByRole('button',{name:'Close Wiki page',exact:true}).click();await page.getByRole('link',{name:first.path,exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Revised project',exact:true})).toBeVisible();
});
test('Wiki saved-page deep links restore after a new authenticated page load',async({context,page})=>{
 await setup(context,page);await page.getByRole('link',{name:'team/intro.md',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Team intro',exact:true})).toBeVisible();await expect(page).toHaveURL(/wikiPage=team%2Fintro.md/);await page.reload();
 await expect(panel(page).getByRole('heading',{name:'Team intro',exact:true})).toBeVisible({timeout:15000});
});
test('Wiki section links and Back retain a dirty draft until explicit discard',async({context,page})=>{
 await page.setViewportSize({width:2000,height:900});
 const wire=await setup(context,page);await edit(page);
 const draft=panel(page).getByRole('textbox',{name:'Page content (required)',exact:true});
 await draft.fill('# Keep these changes');
 const dialog=page.getByRole('alertdialog',{name:'Unsaved Wiki changes',exact:true});
 const keepEditing=dialog.getByRole('button',{name:'Keep editing',exact:true});
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Files',exact:true}).click();
 await keepEditing.click();
 await expect(draft).toHaveValue('# Keep these changes');
 await page.goBack();
 await expect(dialog).toBeVisible();
 await expect(page).toHaveURL(/wikiPage=team%2Fintro.md/);
 await keepEditing.click();
 await expect(draft).toHaveValue('# Keep these changes');
 await page.goBack();
 await dialog.getByRole('button',{name:'Discard edits',exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 expect(wire.calls.every(call=>call.method==='GET')).toBe(true);
});
test('Wiki reload offers the native unsaved-work warning and cancellation retains the draft',async({context,page})=>{
 await setup(context,page);await edit(page);await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Keep on cancelled reload');const warning=page.waitForEvent('dialog').then(async dialog=>{expect(dialog.type()).toBe('beforeunload');await dialog.dismiss();});await Promise.all([warning,page.reload({timeout:2000}).then(()=>{throw Error('Cancelled reload unexpectedly navigated');}).catch(error=>expect(String(error)).toMatch(/ERR_ABORTED|TimeoutError: page.reload/))]);await expect(panel(page).getByRole('textbox',{name:'Page content (required)',exact:true})).toHaveValue('# Keep on cancelled reload');
});
test('Wiki creation conflicts reconcile explicitly with the existing version and leave creation mode',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('button',{name:'New page',exact:true}).click();await creation(page).getByRole('textbox',{name:'Page path (required)',exact:true}).fill('team/intro.md');await creation(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Explicitly reconciled page');await creation(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(creation(page).getByRole('heading',{name:'Team intro',exact:true})).toBeVisible();await expect(creation(page).getByRole('textbox',{name:'Page path (required)',exact:true})).toBeDisabled();await creation(page).getByRole('button',{name:'Use my edits',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Explicitly reconciled page',exact:true})).toBeVisible();await expect(page).toHaveURL(/wikiPage=team%2Fintro.md/);await expect(page).not.toHaveURL(/wikiNew=/);const writes=wire.calls.filter(call=>call.method==='PUT');expect(writes).toHaveLength(2);expect(writes[1]!.body!.expected_updated_at).toBe('2026-11-19T12:01:00.123456Z');
});
test('Wiki creation uses one guarded close action and returns focus to New page', async ({ context, page }) => {
 const wire = await setup(context, page);
 const launcher = page.getByRole('button', { name: 'New page', exact: true });
 await launcher.click();
 const draft = creation(page);
 await expect(draft.getByRole('button', { name: /^(Close Wiki page|Cancel)$/ })).toHaveCount(1);
 const close = draft.getByRole('button', { name: 'Close Wiki page', exact: true });
 const content = draft.getByRole('textbox', { name: 'Page content (required)', exact: true });
 await content.fill('# Keep these new notes');
 const decision = page.getByRole('alertdialog', { name: 'Unsaved Wiki changes', exact: true });
 await close.click();
 await decision.getByRole('button', { name: 'Keep editing', exact: true }).click();
 await expect(content).toHaveValue('# Keep these new notes');
 await expect(close).toBeFocused();
 await close.click();
 await decision.getByRole('button', { name: 'Discard edits', exact: true }).click();
 await expect(draft).toHaveCount(0);
 await expect(launcher).toBeFocused();
 expect(wire.calls.every(call => call.method === 'GET')).toBe(true);
});
test('Wiki creation reloads the saved page after a path conflict without rewriting it', async ({ context, page }) => {
 const wire = await setup(context, page);
 await page.getByRole('button', { name: 'New page', exact: true }).click();
 const draft = creation(page);
 await draft.getByRole('textbox', { name: 'Page path (required)', exact: true }).fill('team/intro.md');
 await draft.getByRole('textbox', { name: 'Page content (required)', exact: true }).fill('# New draft');
 await draft.getByRole('button', { name: 'Save page', exact: true }).click();
 await draft.getByRole('button', { name: 'Reload saved page', exact: true }).click();

 await expect(page).toHaveURL(/wikiPage=team%2Fintro.md/);
 await expect(page).not.toHaveURL(/wikiNew=/);
 await expect(panel(page).getByRole('heading', { name: 'Team intro', exact: true })).toBeVisible();
 await expect(panel(page).getByRole('button', { name: 'Edit page', exact: true })).toBeVisible();
 expect(wire.calls.filter(call => call.method === 'PUT')).toHaveLength(1);
});
test('Wiki lost save acknowledgement checks the known path and never replays the mutation',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);wire.loseSave=true;await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Accepted remotely');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await page.getByRole('link',{name:'AgentFlow agents',exact:true}).click();await expect(panel(page)).toBeVisible();expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);await page.screenshot({path:'/tmp/standalone-wiki-uncertain.png',fullPage:true});await panel(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Accepted remotely',exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});
test('Wiki conflict shows current saved content and retains edits for explicit reconciliation',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);const before=wire.pages.get('team/intro.md')!;wire.pages.set(before.path,{...before,content:'# Other saved page',updated_at:'2026-11-19T12:03:00.654321Z'});await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# My retained edit');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Other saved page',exact:true})).toBeVisible();await expect(panel(page).getByRole('textbox',{name:'Page content (required)',exact:true})).toHaveValue('# My retained edit');await page.screenshot({path:'/tmp/standalone-wiki-conflict.png',fullPage:true});await panel(page).getByRole('button',{name:'Use my edits',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'My retained edit',exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.method==='PUT')[1]!.body!.expected_updated_at).toBe('2026-11-19T12:03:00.654321Z');
});
test('Wiki rejected drafts support Keep editing and explicit discard',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);wire.writeStatus=400;await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Unsaved draft');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page)).toContainText('rejected');await panel(page).getByRole('button',{name:'Close Wiki page',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Unsaved Wiki changes',exact:true});await dialog.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(panel(page).getByRole('textbox',{name:'Page content (required)',exact:true})).toHaveValue('# Unsaved draft');await panel(page).getByRole('button',{name:'Close Wiki page',exact:true}).click();await dialog.getByRole('button',{name:'Discard edits',exact:true}).click();await expect(panel(page)).toHaveCount(0);expect(wire.pages.get('team/intro.md')?.content).toContain('Fictitious saved');
});
test('Wiki session rejection removes former private content instead of retaining a failed draft',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);wire.writeStatus=403;await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Private former-user draft');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page)).toContainText('session ended');await expect(panel(page).getByRole('textbox',{name:'Page content (required)',exact:true})).toHaveCount(0);await expect(page.getByRole('link',{name:'team/intro.md',exact:true})).toHaveCount(0);await expect(panel(page)).not.toContainText('Private former-user draft');
});
test('Wiki uses server search and opaque continuation metadata rather than fixed sample counts',async({context,page})=>{
 const wire=await setup(context,page,wire=>{const initial=wire.pages.get('team/intro.md')!;for(const path of ['team/second.md','team/third.md'])wire.pages.set(path,{...initial,path});});await expect(page.getByRole('link',{name:'team/third.md',exact:true})).toHaveCount(0);await page.getByRole('button',{name:'Load more pages',exact:true}).click();await expect(page.getByRole('link',{name:'team/third.md',exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.path.endsWith('/tree'))[1]!.query.get('cursor')).toBe('fixture-page-2');expect(wire.calls.filter(call=>call.path.endsWith('/tree'))[0]!.query.get('limit')).toBe('25');await page.getByRole('searchbox',{name:'Search Wiki',exact:true}).fill('No matching phrase');await expect(page.getByText('No matching Wiki pages.',{exact:true})).toBeVisible();expect(wire.calls.find(call=>call.path.endsWith('/search'))?.query.get('query')).toBe('No matching phrase');await page.getByRole('searchbox',{name:'Search Wiki',exact:true}).fill('');await expect(page.getByRole('link',{name:'team/intro.md',exact:true})).toBeVisible();
});
test('Wiki confirms deletion and removes the authoritative page from the catalog',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('link',{name:'team/intro.md',exact:true}).click();await chooseDrawerAction(panel(page), 'Delete page');const dialog=page.getByRole('alertdialog',{name:'Delete Wiki page',exact:true});await expect(dialog).toContainText('team/intro.md');await dialog.getByRole('button',{name:'Keep page',exact:true}).click();await expect(drawerActionTrigger(panel(page))).toBeFocused();expect(wire.calls.filter(call=>call.method==='DELETE')).toHaveLength(0);await chooseDrawerAction(panel(page), 'Delete page');await dialog.getByRole('button',{name:'Delete page',exact:true}).click();await expect(page.getByText('No Wiki pages yet.',{exact:true})).toBeVisible();expect(wire.pages.size).toBe(0);expect(wire.calls.filter(call=>call.method==='DELETE')).toHaveLength(1);expect(wire.calls.find(call=>call.method==='DELETE')!.query.get('expected_updated_at')).toBe('2026-11-19T12:01:00.123456Z');
});
test('Wiki drops a pending delete when browser history selects a different page', async ({ context, page }) => {
 const earlier = 'team/previous.md', target = 'team/intro.md';
 const wire = await setup(context, page, fixture => {
  fixture.pages.set(earlier, { ...fixture.pages.get(target)!, path: earlier, content: '# Earlier notes' });
 });
 await page.getByRole('link', { name: earlier, exact: true }).click();
 await panel(page).getByRole('button', { name: 'Close Wiki page', exact: true }).click();
 await page.getByRole('link', { name: target, exact: true }).click();
 await chooseDrawerAction(panel(page), 'Delete page');
 const dialog = page.getByRole('alertdialog', { name: 'Delete Wiki page', exact: true });
 await expect(dialog).toContainText(target);

 await page.goBack();
 await expect(dialog).toBeHidden();
 await page.goBack();
 await expect(panel(page).getByRole('heading', { name: earlier, exact: true })).toBeVisible();
 await expect(dialog).toBeHidden();
 expect(wire.calls.filter(call => call.method === 'DELETE')).toHaveLength(0);
 expect([...wire.pages.keys()]).toEqual([target, earlier]);
});
test('Wiki list and page read failures recover explicitly without substituting demo content',async({context,page})=>{
 const wire=await setup(context,page,wire=>wire.listStatus=503);await expect(page.getByRole('button',{name:'Retry loading pages',exact:true})).toBeVisible();wire.listStatus=200;await page.getByRole('button',{name:'Retry loading pages',exact:true}).click();await expect(page.getByRole('link',{name:'team/intro.md',exact:true})).toBeVisible();wire.readStatus=503;await page.getByRole('link',{name:'team/intro.md',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Retry loading page',exact:true})).toBeVisible();wire.readStatus=200;await panel(page).getByRole('button',{name:'Retry loading page',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Team intro',exact:true})).toBeVisible();expect(wire.calls.every(call=>call.method==='GET')).toBe(true);
});
test('Wiki unconfirmed writes permit deliberate synthetic Auth0 sign out without replay',async({context,page})=>{
 const wire=await setup(context,page);await context.route('https://login.example.invalid/v2/logout**',route=>route.fulfill({contentType:'text/html',body:'Signed out of the synthetic identity provider'}));await edit(page);wire.loseSave=true;await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# Unconfirmed before sign out');await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await page.getByRole('button',{name:'Expand navigation',exact:true}).click();await page.getByRole('button',{name:'Sign out',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Sign out',exact:true});await expect(dialog).toContainText('A change already sent may still finish');await dialog.getByRole('button',{name:'Sign out',exact:true}).click();await expect(page).toHaveURL(/login\.example\.invalid\/v2\/logout/);expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});
test('Wiki narrow RTL recovery retains native controls and offers deliberate sign out',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);await page.setViewportSize({width:390,height:760});await page.evaluate(()=>document.documentElement.dir='rtl');await page.emulateMedia({reducedMotion:'reduce'});wire.loseSave=true;await panel(page).getByRole('textbox',{name:'Page content (required)',exact:true}).fill('# فريق التصميم\n\n'+('ملاحظات محفوظة '.repeat(20)));await panel(page).getByRole('button',{name:'Save page',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);await page.screenshot({path:'/tmp/standalone-wiki-narrow-rtl.png',fullPage:true});await panel(page).getByRole('button',{name:'Open navigation',exact:true}).click();await page.getByRole('button',{name:'Sign out',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Sign out',exact:true});await expect(dialog).toContainText('A change already sent may still finish');await dialog.getByRole('button',{name:'Stay signed in',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await panel(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'فريق التصميم',exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});

test('Wiki explains Core selected-scope requirements while keeping private write controls disabled',async({context,page})=>{
 const wire=await setup(context,page,w=>{w.listStatus=403;w.listDetail='A verified selected scope is required for personal Wiki and Memory.';},'provider=standalone&scopeType=tenant');
 await expect(page.getByRole('alert')).toHaveText('Use Switch scope to select a scope for your personal Wiki.');await expect(page.getByRole('button',{name:'New page',exact:true})).toBeDisabled();await expect(page.getByRole('searchbox',{name:'Search Wiki',exact:true})).toBeDisabled();await expect(page.getByRole('link',{name:'team/intro.md',exact:true})).toHaveCount(0);await expect(page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true})).toBeEnabled();await expect(page.getByText('The original Wiki session ended. Reopen the workspace.',{exact:true})).toHaveCount(0);expect(wire.calls.every(call=>call.method==='GET')).toBe(true);await page.screenshot({path:'/tmp/standalone-wiki-scope-required.png',fullPage:true});
});

test('Wiki Clear restores the saved document and keeps the editor open',async({context,page})=>{
 const wire=await setup(context,page);await edit(page);
 const content=panel(page).getByRole('textbox',{name:'Page content (required)',exact:true});
 const save=panel(page).getByRole('button',{name:'Save page',exact:true});
 await expect(save).toHaveCount(0);
 await content.fill('# Discard this draft');
 await expect(save).toBeInViewport();
 await panel(page).getByRole('button',{name:'Clear',exact:true}).click();
 await expect(content).toHaveValue(wire.pages.get('team/intro.md')!.content);
 await expect(save).toHaveCount(0);
 expect(wire.calls.every(call=>call.method==='GET')).toBe(true);
});
