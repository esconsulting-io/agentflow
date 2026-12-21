import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {dismissNativeReload} from './native-reload';
import {connect} from './sdk-workspace-fixture';
import {productId} from '../fixtures/sdk-agents-api';
import {hierarchy} from '../fixtures/sdk-scope-directory';
import {kbIndexWire} from '../fixtures/kb-index-recovery';
import { clickSettledClose } from './drawer-actions';
const section=(page:Page)=>page.getByRole('region',{name:'Index recovery',exact:true});
const preview=(page:Page)=>page.locator('acorn-panel[label="Search preview"]');
const openPreview=(page:Page)=>page.getByRole('button',{name:'Preview',exact:true}).click();
function gate(){let release!:()=>void,enter!:()=>void;return{waiting:new Promise<void>(r=>release=r),entered:new Promise<void>(r=>enter=r),enter:()=>enter(),release:()=>release()};}
function fixture(){const core=kbIndexWire();core.before.owner_scope.scope_id=productId;core.current.owner_scope.scope_id=productId;core.before.created_by_user_id='sdk-user';core.batch.created_by_user_id='sdk-user';core.batch.metadata.tenant_id='sdk-tenant';return{core,row:structuredClone(core.before) as Record<string,unknown>&{id:string;owner_scope:{scope_id:string}},actor:'sdk-user',complete:false,submitted:false,lost:false,status:202,readbackFails:false,hold:null as ReturnType<typeof gate>|null,holdNextRead:null as ReturnType<typeof gate>|null,calls:[] as {path:string;method:string;headers:Headers;body:Record<string,unknown>}[]};}
const errors=new WeakMap<Page,string[]>();
test.beforeEach(({page})=>{const seen:string[]=[];errors.set(page,seen);page.on('pageerror',e=>seen.push(e.message));page.on('console',m=>{if(m.type()==='warning')seen.push(m.text());});page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))seen.push('Unexpected demonstration request');});});
test.afterEach(({page})=>expect(errors.get(page)).toEqual([]));
async function setup(context:BrowserContext,page:Page,prepare?:(wire:ReturnType<typeof fixture>)=>void){
 const wire=fixture();prepare?.(wire);await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>{hierarchy(api);api.knowledgeBases.push(wire.row);const fallback=api.fetcher;api.fetcher=async(input,init)=>{const path=new URL(String(input)).pathname,method=init?.method??'GET',headers=new Headers(init?.headers),body=init?.body?JSON.parse(String(init.body)):{};
  if(path.endsWith('/settings'))return Response.json({settings:{},user_id:wire.actor,tenant_name:'sdk-tenant'});if(path.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'sdk-tenant',role:'member'}]);const base='/api/v1/knowledge-bases/'+wire.row.id;if(!path.includes(base)&&!path.includes('/batches/'+wire.core.queued.job_id))return fallback(input,init);wire.calls.push({path,method,headers,body});
  if(wire.readbackFails&&wire.submitted&&method==='GET')return Response.json({detail:'Fictitious unavailable readback'},{status:503});
  if(path.endsWith(base)){if(wire.holdNextRead){const held=wire.holdNextRead;wire.holdNextRead=null;held.enter();await held.waiting;}const selected=headers.get('X-AgentFlow-Scope-Id');return Response.json({...wire.row,editable:wire.row.editable&&selected===wire.row.owner_scope.scope_id,...(wire.submitted?{processing_status:wire.complete?'completed':'queued',...(wire.complete?{requires_reindex:false,requires_refresh:false,updated_at:wire.core.current.updated_at,...(wire.row.source_type==='website'?{searchable_index_fingerprint:'b'.repeat(64),searchable_index_version:2}:{})}:{})}:{})});}
  if(path.endsWith('/sources'))return Response.json(!wire.submitted?wire.core.inventory:wire.complete?wire.core.published:{...wire.core.inventory,processing_count:1,sources:wire.core.inventory.sources.map(source=>({...source,state:'queued',generation:wire.core.published.sources[0]!.generation}))});
  if(path.endsWith('/reindex')||path.endsWith('/refresh')){if(wire.status!==202)return Response.json({detail:{code:'reindex_conflict',message:'Fictitious conflict'}},{status:wire.status});wire.submitted=true;if(wire.hold){wire.hold.enter();await wire.hold.waiting;}if(wire.lost)api.lostResponses.add('POST '+path.slice(path.indexOf('/api/v1/')));return Response.json(wire.core.queued,{status:202});}
  if(path.includes('/reindex/')||path.includes('/refresh/'))return Response.json(wire.complete?wire.core.completed:wire.core.queued);
  if(path.endsWith('/batches/'+wire.core.queued.job_id+'/output'))return Response.json({id:wire.core.queued.job_id,status:wire.complete?'completed':'queued',results:wire.complete?[{result:wire.core.completed.result}]:[],total:wire.complete?1:0,offset:0,limit:1,has_more:false,next_offset:null});
  if(path.endsWith('/batches/'+wire.core.queued.job_id))return Response.json({...wire.core.batch,status:wire.complete?'completed':'queued'});
  if(path.endsWith('/search'))api.knowledgeBaseSearchResults.set(wire.row.id,[{id:'refund-policy',title:'Refund policy',source_file:'Handbook.md',content:wire.submitted&&wire.complete?'Refunds within 60 days.':'Refunds within 30 days.',score:.8,score_kind:'cosine_similarity'}]);
  return fallback(input,init);
 };},'/context/knowledge-bases');await page.getByRole('button',{name:'Open Fictitious handbook',exact:true}).click();await expect(section(page).getByRole('button',{name:'Refresh index readiness',exact:true})).toBeEnabled();await expect(section(page)).toContainText('Last checked settings');return wire;
}
const writes=(wire:ReturnType<typeof fixture>)=>wire.calls.filter(call=>call.method==='POST'&&/\/(reindex|refresh)$/.test(call.path));
const searches=(wire:ReturnType<typeof fixture>)=>wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/search'));
async function start(page:Page,label='Rebuild file index'){await section(page).getByRole('button',{name:label,exact:true}).click();await page.getByRole('alertdialog',{name:label,exact:true}).getByRole('button',{name:label,exact:true}).click();}
test('KB index recovery cancels safely, separates queued publication and deliberately reruns one current query',async({context,page})=>{
 const wire=await setup(context,page);await openPreview(page);await preview(page).getByRole('button',{name:'View index readiness',exact:true}).click();await expect(section(page).getByRole('heading',{name:'Index readiness',exact:true})).toBeFocused();await openPreview(page);await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Fictitious source query');const startButton=section(page).getByRole('button',{name:'Rebuild file index',exact:true});await startButton.click();await expect(page.getByRole('button',{name:'Keep current index',exact:true})).toBeFocused();await page.getByRole('button',{name:'Keep current index',exact:true}).press('Escape');await expect(startButton).toBeFocused();expect(writes(wire)).toHaveLength(0);await start(page);await expect(section(page)).toContainText('Processing is still pending');await expect(section(page).getByRole('button',{name:'Run current query',exact:true})).toBeDisabled();expect(searches(wire)).toHaveLength(0);await page.getByRole('tab',{name:'Files',exact:true}).click();await expect(page.locator('[aria-label="Knowledge base activity"]')).toContainText('Index recovery activity');await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(preview(page).getByRole('textbox',{name:'Query',exact:true})).toHaveValue('Fictitious source query');wire.complete=true;await section(page).getByRole('button',{name:'Check index job',exact:true}).click();await expect(section(page)).toContainText('Current settings and index readiness are independently verified');await expect(section(page).getByRole('button',{name:'Run current query',exact:true})).toBeEnabled();expect(writes(wire)).toHaveLength(1);expect(searches(wire)).toHaveLength(0);await section(page).getByRole('button',{name:'Run current query',exact:true}).click();await expect(page.getByRole('region',{name:'Search results',exact:true})).toBeVisible();expect(searches(wire)).toHaveLength(1);expect(searches(wire)[0]!.body.query).toBe('Fictitious source query');expect(writes(wire)[0]!.headers.get('X-AgentFlow-Scope-Id')).toBe(productId);await page.screenshot({path:test.info().outputPath('confirmed.png'),fullPage:true});
});
test('KB index lost acknowledgment guards reload and reconciles current readiness without replay or automatic retrieval',async({context,page})=>{
 const wire=await setup(context,page,w=>{w.lost=true;w.complete=true;});await start(page);await expect(section(page)).toContainText('may have reached the service');await dismissNativeReload(page);await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('link',{name:'Wiki',exact:true}).press('Enter');await expect(page.getByRole('region',{name:'Knowledge base activity',exact:true})).toContainText('Fictitious handbook');await page.getByRole('link',{name:'Knowledge Bases',exact:true}).click();await page.getByRole('button',{name:'Open Fictitious handbook',exact:true}).click();await expect(section(page)).toContainText('does not establish how the previous request finished');await page.screenshot({path:test.info().outputPath('uncertain.png'),fullPage:true});await section(page).getByRole('button',{name:'Use current readiness',exact:true}).click();await expect(section(page)).toContainText('previous request was not repeated and no retrieval was run');expect(writes(wire)).toHaveLength(1);expect(searches(wire)).toHaveLength(0);
});
test('KB index settings conflicts stop before dispatch and preserve the visible query',async({context,page})=>{
 const wire=await setup(context,page);await openPreview(page);await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Fictitious retained query');wire.row.chunk_size=2000;await start(page);await expect(section(page)).toContainText('changed before submission');await expect(preview(page).getByRole('textbox',{name:'Query',exact:true})).toHaveValue('Fictitious retained query');expect(writes(wire)).toHaveLength(0);expect(searches(wire)).toHaveLength(0);
});
test('KB index accepted failed verification retains its job and later checks finish without another submission',async({context,page})=>{
 const wire=await setup(context,page,w=>w.readbackFails=true);await start(page);await expect(section(page)).toContainText('An index job was accepted');await expect(section(page)).toContainText('No submission was repeated');wire.readbackFails=false;wire.complete=true;await section(page).getByRole('button',{name:'Check index job',exact:true}).click();await expect(section(page)).toContainText('Index job completed');expect(writes(wire)).toHaveLength(1);expect(searches(wire)).toHaveLength(0);
});
test('KB index website recovery uses refresh and a fresh searchable version rather than file rebuild',async({context,page})=>{
 const wire=await setup(context,page,w=>{w.row.source_type='website';w.row.source_paths=['https://example.invalid/docs'];w.row.requires_refresh=true;w.row.searchable_index_version=1;w.row.searchable_index_fingerprint='a'.repeat(64);w.core.batch.metadata.operation='kb_refresh';w.complete=true;});await start(page,'Refresh website index');await expect(section(page)).toContainText('Current settings and index readiness are independently verified');expect(writes(wire)).toHaveLength(1);expect(writes(wire)[0]!.path).toMatch(/\/refresh$/);expect(searches(wire)).toHaveLength(0);
});
test('KB index a query changed during fresh readiness verification never runs an obsolete retrieval',async({context,page})=>{
 const held=gate(),wire=await setup(context,page,w=>w.row.requires_reindex=false);await openPreview(page);await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Fictitious first query');wire.holdNextRead=held;await section(page).getByRole('button',{name:'Run current query',exact:true}).click();await held.entered;try{await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Fictitious changed query');}finally{held.release();}await expect(section(page)).toContainText('changed. Review the current state');expect(searches(wire)).toHaveLength(0);expect(writes(wire)).toHaveLength(0);
});
test('KB Preview dismissal cancels an in-flight readiness rerun',async({context,page})=>{
 const held=gate(),wire=await setup(context,page,w=>w.row.requires_reindex=false);
 await openPreview(page);
 await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Refund policy');
 const rerun=section(page).getByRole('button',{name:'Run current query',exact:true});
 wire.holdNextRead=held;
 await rerun.click();
 await held.entered;
 try {
  await preview(page).getByRole('button',{name:'Close preview',exact:true}).click();
  await expect(preview(page)).toBeHidden();
 } finally {
  held.release();
 }
 await expect(rerun).toBeEnabled();
 await expect(preview(page)).toBeHidden();
 expect(searches(wire)).toHaveLength(0);
 await rerun.click();
 await expect(preview(page).getByRole('region',{name:'Search results',exact:true})).toContainText('Refunds within 30 days.');
 expect(searches(wire)).toHaveLength(1);
});
test('KB Preview labels retained results after a verified index rebuild',async({context,page})=>{
 const wire=await setup(context,page);
 await openPreview(page);
 await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Refund policy');
 const search=preview(page).getByRole('button',{name:'Search',exact:true});
 const results=preview(page).getByRole('region',{name:'Search results',exact:true});
 const staleNotice=results.getByText('These results came from an earlier index. Search again to check the current index.',{exact:true});
 await search.click();
 await expect(results).toContainText('Refunds within 30 days.');
 await expect(staleNotice).toBeHidden();
 await start(page);
 await expect(section(page)).toContainText('Processing is still pending');
 wire.complete=true;
 await section(page).getByRole('button',{name:'Check index job',exact:true}).click();
 await expect(section(page)).toContainText('Current settings and index readiness are independently verified');
 await expect(preview(page).getByText(/Search may use previously indexed content/)).toBeHidden();
 await expect(staleNotice).toBeVisible();
 await expect(results).toContainText('Refunds within 30 days.');
 expect(searches(wire)).toHaveLength(1);
 await page.screenshot({path:test.info().outputPath('stale-index-desktop.png'),fullPage:true});
 await search.click();
 await expect(results).toContainText('Refunds within 60 days.');
 await expect(staleNotice).toBeHidden();
 expect(searches(wire)).toHaveLength(2);
});
test('KB Preview phone Back returns focus to Run current query when it opened Preview',async({context,page})=>{
 const wire=await setup(context,page,w=>w.row.requires_reindex=false);
 await page.setViewportSize({width:390,height:844});
 await openPreview(page);
 await preview(page).getByRole('textbox',{name:'Query',exact:true}).fill('Refund policy');
 const back=preview(page).getByRole('button',{name:'Back to details',exact:true});
 await back.press('Enter');
 await expect(page.getByRole('button',{name:'Preview',exact:true})).toBeFocused();
 const rerun=section(page).getByRole('button',{name:'Run current query',exact:true});
 await rerun.press('Enter');
 await expect(preview(page).getByRole('region',{name:'Search results',exact:true})).toContainText('Refunds within 30 days.');
 await page.screenshot({path:test.info().outputPath('rerun-phone.png'),fullPage:true});
 await back.press('Enter');
 await expect(rerun).toBeFocused();
 expect(searches(wire)).toHaveLength(1);
});
test('KB index actor changes clear private index tracking and catalog without a submission',async({context,page})=>{
 const wire=await setup(context,page);wire.actor='replacement-user';await start(page);await expect(page.getByRole('alert').filter({hasText:'session ended'})).toBeVisible();await expect(page.getByRole('button',{name:'Open Fictitious handbook',exact:true})).toHaveCount(0);await expect(section(page)).toHaveCount(0);expect(writes(wire)).toHaveLength(0);
});
test('KB index a confirmed submission and its verification remain in the original scope after context change',async({context,page})=>{
 const held=gate(),wire=await setup(context,page,w=>w.hold=held);await start(page);await held.entered;try{await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true}).press('Enter');const picker=page.locator('[data-acorn-popover-content]:visible').filter({has:page.getByRole('heading',{name:'Switch scope',exact:true})});for(const[field,value]of [['Division','Support'],['Squad','Tier 1']]){await picker.getByRole('combobox',{name:field,exact:true}).click();await page.getByRole('option',{name:value,exact:true}).click();}await picker.getByRole('button',{name:'Apply context',exact:true}).click();await expect(page).toHaveURL(/scopeType=squad/);}finally{held.release();}await expect(page.getByRole('region',{name:'Knowledge base activity',exact:true})).toContainText('Processing is still pending');expect(writes(wire)).toHaveLength(1);expect(wire.calls.filter(call=>call.path.includes('/batches/')||call.path.endsWith('/reindex')).every(call=>call.headers.get('X-AgentFlow-Scope-Id')===productId)).toBe(true);expect(searches(wire)).toHaveLength(0);
});
test('KB index narrow RTL keeps the catalog mounted and restores native safe-cancellation focus',async({context,page})=>{
 const wire=await setup(context,page);await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await expect(page.getByRole('button',{name:'Create Knowledge Base',exact:true})).toBeHidden();await expect(page.getByRole('button',{name:'Create Knowledge Base',exact:true,includeHidden:true})).toHaveCount(1);const button=section(page).getByRole('button',{name:'Rebuild file index',exact:true});await button.focus();await button.press('Enter');await expect(page.getByRole('button',{name:'Keep current index',exact:true})).toBeFocused();await page.screenshot({path:test.info().outputPath('narrow-rtl.png'),fullPage:true});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.getByRole('button',{name:'Keep current index',exact:true}).press('Escape');await expect(button).toBeFocused();expect(writes(wire)).toHaveLength(0);expect(searches(wire)).toHaveLength(0);
});
