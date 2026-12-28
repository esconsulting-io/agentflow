import { memoryPage } from '../fixtures/core-pages';
import {test,expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import type {SavedMemory} from '../../src/lib/memory-catalog';
const errors=new WeakMap<Page,string[]>();test.beforeEach(async({page})=>{const messages:string[]=[];errors.set(page,messages);page.on('pageerror',e=>messages.push(e.message));page.on('console',m=>{if(m.type()==='warning'&&m.text().startsWith('acorn-collection:'))messages.push(m.text());});});test.afterEach(async({page})=>{expect(errors.get(page)).toEqual([]);});
const record=(n:number,content=`Fictitious memory ${n}`):SavedMemory=>({id:`93000000-0000-4000-8000-${String(n).padStart(12,'0')}`,kind:'core',content,scope:'user',agent_id:null,source_conversation_id:null,valid_until:null,created_at:'2026-11-20T08:00:00.123456Z',updated_at:'2026-11-20T08:01:00.654321Z'});
const area=(p:Page,name:string)=>p.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name,exact:true});
const catalog=(p:Page)=>p.getByRole('region',{name:'Saved memories catalog',exact:true}),panel=(p:Page)=>p.locator('acorn-panel[label="Saved memory"]');
const memoryFilter=(page:Page,field:'Kind'|'Memory scope')=>catalog(page).getByRole('group',{name:'Filter memories',exact:true}).getByRole('button',{name:new RegExp('^'+field+'(?:: |$)')});
function deferred(){let release!:()=>void;const promise=new Promise<void>(r=>release=r);return{promise,release};}
type Wire={rows:SavedMemory[];calls:{path:string;query:string;headers:Record<string,string>}[];user:string|null;tenant:string;listStatus:number;detailStatus:number;scopeRequired:boolean;overlap:boolean;before:((url:URL)=>Promise<void>)|null};
async function setup(context:BrowserContext,page:Page,prepare?:(wire:Wire)=>void){
 await connect(context,page);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();
 const wire:Wire={rows:Array.from({length:26},(_,n)=>record(n+1)),calls:[],user:'sdk-user',tenant:'sdk-tenant',listStatus:200,detailStatus:200,scopeRequired:false,overlap:false,before:null};prepare?.(wire);
 await context.route('**/api/agentflow/api/v1/settings',r=>r.fulfill({json:{settings:{capabilities:{memoryEnabled:false}},user_id:wire.user,tenant_name:wire.tenant}}));
 await context.route('**/api/agentflow/api/v1/memories**',async r=>{const url=new URL(r.request().url()),id=url.pathname.split('/').at(-1);wire.calls.push({path:url.pathname,query:url.search,headers:r.request().headers()});if(wire.before)await wire.before(url);if(r.request().method()!=='GET'){await r.fulfill({status:405,json:{detail:'Read-only fixture'}});return;}if(wire.scopeRequired){await r.fulfill({status:403,json:{detail:'A verified selected scope is required for personal Wiki and Memory.'}}).catch(()=>{});return;}if(id!=='memories'){const row=wire.rows.find(x=>x.id===id),status=wire.detailStatus!==200?wire.detailStatus:row?200:404;await r.fulfill({status,json:status===200?row:{detail:'Memory unavailable'}}).catch(()=>{});return;}if(wire.listStatus!==200){await r.fulfill({status:wire.listStatus,json:{detail:'Unavailable'}}).catch(()=>{});return;}const filtered=wire.rows.filter(row=>(url.searchParams.get('scope')!=='user'||row.scope==='user')&&(!url.searchParams.get('kind')||row.kind===url.searchParams.get('kind'))),reply=memoryPage(url,filtered);if(wire.overlap&&url.searchParams.has('after')&&reply.status===200)reply.json.memories[0]=filtered[0]!;await r.fulfill(reply).catch(()=>{});});
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();await area(page,'Memory').click();await page.getByRole('button', { name: /^Show filters\b/ }).click();return wire;
}
test('Memory reads paged saved entries even when memory use is off and independently opens current detail',async({context,page})=>{
 const f=await setup(context,page),table=page.getByRole('table',{name:'Saved memories',exact:true});await expect(table).toContainText('Fictitious memory 1');await expect(memoryFilter(page,'Kind')).toHaveAccessibleName('Kind');await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/catalog.png'),fullPage:true});await expect(page.getByRole('switch',{name:'Use saved memory',exact:true})).not.toBeChecked();await page.getByRole('button',{name:'Load more memories',exact:true}).click();await expect(table).toContainText('Fictitious memory 26');f.rows[0]!.content='Independently updated first memory';await page.getByRole('button',{name:'Open memory: Fictitious memory 1',exact:true}).click();await expect(page.locator('acorn-panel[label="Saved memory"]')).toContainText('Independently updated first memory');await expect(table).toContainText('Fictitious memory 26');await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/detail.png'),fullPage:true});expect(f.calls.some(c=>c.path.endsWith('/'+f.rows[0]!.id))).toBe(true);
});
test('Memory filters read the supported kind and user/all scope, while search is limited to loaded entries',async({context,page})=>{
 const f=await setup(context,page,w=>{w.rows.push({...record(27,'Archival user note'),kind:'archival'},{...record(28,'Archival agent note'),kind:'archival',scope:'agent',agent_id:'fictitious-agent'});});await expect(catalog(page)).toContainText('Fictitious memory 1');await catalog(page).getByRole('searchbox',{name:'Search loaded memories',exact:true}).fill('memory 26');await expect(catalog(page)).toContainText('No matching loaded memories.');await catalog(page).getByRole('searchbox').fill('');await memoryFilter(page,'Kind').click();await page.getByRole('option',{name:'Archival',exact:true}).click();await page.keyboard.press('Escape');await expect(catalog(page)).toContainText('Archival user note');await expect(catalog(page)).not.toContainText('Archival agent note');await memoryFilter(page,'Memory scope').click();await page.getByRole('option',{name:'User and agent memories',exact:true}).click();await page.keyboard.press('Escape');await expect(catalog(page)).toContainText('Archival agent note');expect(f.calls.some(c=>new URLSearchParams(c.query).get('scope')==='all'&&new URLSearchParams(c.query).get('kind')==='archival')).toBe(true);
 await catalog(page).getByRole('button',{name:'Clear filters',exact:true}).click();
 await expect(catalog(page)).toContainText('Fictitious memory 1');
 await expect(catalog(page)).not.toContainText('Archival agent note');
 const latestList=new URLSearchParams(f.calls.filter(c=>c.path.endsWith('/memories')).at(-1)!.query);
 expect(latestList.get('scope')).toBe('user');
 expect(latestList.has('kind')).toBe(false);
 await page.setViewportSize({width:320,height:760});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
});
test('Memory failed reads are explicit and recover to an authoritative empty catalog',async({context,page})=>{
 const f=await setup(context,page,w=>w.listStatus=503);await expect(catalog(page).getByRole('alert')).toContainText('Couldn’t load saved memories');await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/unavailable.png'),fullPage:true});await expect(catalog(page).getByText('No saved memories.',{exact:true})).toHaveCount(0);f.listStatus=200;f.rows=[];await catalog(page).getByRole('button',{name:'Retry loading memories',exact:true}).click();await expect(catalog(page)).toContainText('No saved memories.');await expect(catalog(page).getByRole('alert')).toHaveCount(0);await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/empty.png'),fullPage:true});
});
test('Memory duplicate pagination preserves earlier rows and only a fresh list recovers',async({context,page})=>{
 const f=await setup(context,page);await expect(catalog(page)).toContainText('Fictitious memory 1');f.overlap=true;await page.getByRole('button',{name:'Load more memories',exact:true}).click();await expect(catalog(page).getByRole('alert')).toContainText('Earlier entries remain available');await expect(catalog(page)).toContainText('Fictitious memory 25');await expect(catalog(page)).not.toContainText('Fictitious memory 26');f.overlap=false;f.rows=[record(1,'Current fresh catalog')];await catalog(page).getByRole('button',{name:'Reload memory list',exact:true}).click();await expect(catalog(page)).toContainText('Current fresh catalog');await expect(catalog(page)).not.toContainText('Fictitious memory 25');
});
test('Memory late pages and detail reads cannot replace a newer filter or selection',async({context,page})=>{
 const f=await setup(context,page,w=>w.rows.push({...record(27,'Current archival note'),kind:'archival'}));await expect(catalog(page)).toContainText('Fictitious memory 1');const hold=deferred(),entered=deferred();f.before=async url=>{if(url.searchParams.has('after')){entered.release();await hold.promise;}};await page.getByRole('button',{name:'Load more memories',exact:true}).click();await entered.promise;await memoryFilter(page,'Kind').click();await page.getByRole('option',{name:'Archival',exact:true}).click();await page.keyboard.press('Escape');await expect(catalog(page)).toContainText('Current archival note');hold.release();await expect(catalog(page)).not.toContainText('Fictitious memory 26');f.before=null;await page.getByRole('button',{name:'Open memory: Current archival note',exact:true}).click();await expect(panel(page)).toContainText('Current archival note');await panel(page).getByRole('button',{name:'Close saved memory',exact:true}).click();await expect(page.getByRole('button',{name:'Open memory: Current archival note',exact:true})).toBeFocused();
});
test('Memory scope-required response clears its catalog without disabling the personal global capability',async({context,page})=>{
 await setup(context,page,w=>w.scopeRequired=true);await expect(catalog(page).getByRole('alert')).toContainText('Choose a verified scope');await expect(page.getByRole('switch',{name:'Use saved memory',exact:true})).toBeEnabled();await expect(catalog(page).getByText('No saved memories.',{exact:true})).toHaveCount(0);
});
test('Memory a late former selection cannot replace the currently opened record',async({context,page})=>{
 const f=await setup(context,page);await expect(catalog(page)).toContainText('Fictitious memory 1');const hold=deferred(),entered=deferred();f.before=async url=>{if(url.pathname.endsWith(f.rows[0]!.id)){entered.release();await hold.promise;}};await page.getByRole('button',{name:'Open memory: Fictitious memory 1',exact:true}).click();await entered.promise;await expect(panel(page)).toContainText('Loading saved memory');await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/loading.png'),fullPage:true});await page.getByRole('button',{name:'Open memory: Fictitious memory 2',exact:true}).click();await expect(panel(page)).toContainText('Fictitious memory 2');hold.release();await expect(panel(page)).not.toContainText('Fictitious memory 1');
});
test('Memory changed personal ownership clears rows and details and cannot dispatch another private read',async({context,page})=>{
 const f=await setup(context,page);await expect(catalog(page)).toContainText('Fictitious memory 1');await catalog(page).getByRole('searchbox',{name:'Search loaded memories',exact:true}).fill('memory 1');f.user='different-user';const before=f.calls.length;await page.getByRole('button',{name:'Open memory: Fictitious memory 1',exact:true}).click();await expect(catalog(page).getByRole('alert')).toContainText('session ended');await expect(catalog(page)).not.toContainText('Fictitious memory 1');await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('switch',{name:'Use saved memory',exact:true})).toHaveCount(0);expect(f.calls).toHaveLength(before);await expect(catalog(page).getByRole('searchbox',{name:'Search loaded memories',exact:true})).toHaveValue('');
});
test('Memory detail missing/error states retain no former content and retry independently',async({context,page})=>{
 const f=await setup(context,page);await expect(catalog(page)).toContainText('Fictitious memory 1');f.detailStatus=503;await page.getByRole('button',{name:'Open memory: Fictitious memory 1',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('Couldn’t load');f.detailStatus=404;await panel(page).getByRole('button',{name:'Retry loading memory',exact:true}).click();await expect(panel(page)).toContainText('This memory is no longer available.');await expect(panel(page).getByText('Content',{exact:true})).toHaveCount(0);
});
test('Memory details fill the companion pane on desktop and mobile', async ({ context, page }) => {
  await page.setViewportSize({ width: 1425, height: 778 });
  await setup(context, page);
  const openDetails = page.getByRole('button', { name: 'Open memory: Fictitious memory 1', exact: true });
  const companion = page.getByRole('group', { name: 'Saved memory', exact: true });

  for (const width of [1425, 390]) {
    await page.setViewportSize({ width, height: 778 });
    await openDetails.click();
    await expect(panel(page).getByText('Fictitious memory 1', { exact: true })).toBeVisible();
    await page.screenshot({ path: test.info().outputPath(`memory-details-${width}.png`), animations: 'disabled' });
    await expect.poll(async () => {
      const [pane, details] = await Promise.all([companion.boundingBox(), panel(page).boundingBox()]);
      return pane && details ? Math.abs(pane.width - details.width) : Number.POSITIVE_INFINITY;
    }).toBeLessThanOrEqual(2);
    await panel(page).getByRole('button', { name: 'Close saved memory', exact: true }).click();
    await expect(openDetails).toBeFocused();
  }
});
test('Memory detail preserves full content, raw microsecond metadata and narrow RTL keyboard return focus',async({context,page})=>{
 const content='فريق التصميم — Fictitious detail\n'+('LongUnbrokenMemory'.repeat(35)),f=await setup(context,page,w=>w.rows=[record(1,content)]);await expect(catalog(page)).toContainText('Fictitious detail');await page.evaluate(()=>document.documentElement.dir='rtl');for(const width of[390,320]){await page.setViewportSize({width,height:760});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);const button=page.getByRole('button',{name:`Open memory: ${content}`,exact:true});await button.focus();await page.keyboard.press('Enter');await expect(panel(page)).toContainText(content);expect(await panel(page).locator('time').evaluateAll(nodes=>nodes.map(n=>n.getAttribute('datetime')))).toContain(f.rows[0]!.updated_at);expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);if(width===320)await page.screenshot({path:test.info().outputPath('memory-catalog-2026-11-20/narrow-rtl.png'),fullPage:true});await panel(page).getByRole('button',{name:'Close saved memory',exact:true}).click();await expect(button).toBeFocused();}
});
