import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import type {Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import type {sdkApiFixture} from '../fixtures/sdk-agents-api';
import {deferred} from '../fixtures/knowledge-bases-api';
import { clickSettledClose } from './drawer-actions';
const id='90000000-0000-4000-8000-000000000111',other='90000000-0000-4000-8000-000000000112',endpoint=`/api/v1/knowledge-bases/${id}/search`;
const docs=[{id:'result-a',title:'Alpha result',source_file:'Policies.md',content:'Alpha retrieved knowledge',score:.031,score_kind:'rrf'},{id:'result-b',title:'Beta result',source_file:'Guides.txt',content:'Beta retrieved knowledge',score:.02,score_kind:'rrf'},{id:'result-c',source_file:'Policies.md',content:'Third retrieved knowledge',score:null}];
type Api=ReturnType<typeof sdkApiFixture>;
const details=(p:Page)=>p.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
const panel=(p:Page)=>p.locator('acorn-panel[label="Search preview"]');
const launcher=(p:Page)=>details(p).getByRole('button',{name:'Preview',exact:true});
const locateClose=(p:Page)=>panel(p).getByRole('button',{name:/^(Close preview|Back to details)$/});
const form=(p:Page)=>panel(p).getByRole('form',{name:'Retrieval search',exact:true});
const query=(p:Page)=>form(p).getByRole('textbox',{name:'Query',exact:true});
const number=(p:Page,name:string)=>form(p).getByRole('spinbutton',{name,exact:true});
const toggle=(p:Page,name:string)=>form(p).getByRole('switch',{name,exact:true});
const disclosure=(p:Page)=>form(p).locator('acorn-disclosure[label="Advanced Search Options"]').locator('summary');
const results=(p:Page)=>panel(p).getByRole('region',{name:'Search results',exact:true});
const calls=(a:Api)=>a.calls.filter(c=>c.path===endpoint&&c.method==='POST');
const search=(p:Page)=>form(p).getByRole('button',{name:'Search',exact:true}).click();
async function mode(p:Page,value:string){await form(p).getByRole('combobox',{name:'Search type',exact:true}).click();await p.getByRole('option',{name:value,exact:true}).click();}
async function advanced(p:Page){await disclosure(p).click();await expect(number(p,'Alpha')).toBeVisible();}
async function open(context: Parameters<typeof connect>[0], page: Page, prepare?: (api: Api) => void) {
  const {api} = await connect(context, page, undefined, api => {
    api.knowledgeBases.push(
      {id, name: 'Search knowledge', file_count: 2, chunk_count: 20, processing_status: 'ready', requires_refresh: false},
      {id: other, name: 'Other knowledge', file_count: 0, chunk_count: 0, processing_status: 'ready', requires_refresh: false},
    );
    api.knowledgeBaseSearchResults.set(id, structuredClone(docs));
    prepare?.(api);
  });
  await expect(page.getByRole('link', {name: 'SDK Specialist', exact: true})).toBeVisible();
  await page.getByRole('navigation', {name: 'Product areas', exact: true}).getByRole('link', {name: 'Agent Context', exact: true}).click();
  await page.getByRole('navigation', {name: 'Area pages', exact: true}).getByRole('link', {name: 'Knowledge Bases', exact: true}).click();
  await page.getByRole('button', {name: 'Open Search knowledge', exact: true}).press('Enter');
  await expect(launcher(page)).toBeVisible();
  await launcher(page).press('Enter');
  await expect(query(page)).toBeVisible();
  return api;
}
async function run(p:Page,value='Find the policy'){await query(p).fill(value);await search(p);await expect(results(p)).toContainText('Alpha result');}

test('Escape closes the active search preview before closing the record drawer', async ({ context, page }) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  await open(context, page);
  await query(page).fill('Unsubmitted policy query');
  const overview = details(page).getByRole('tab', { name: 'Overview', exact: true });
  await overview.focus();
  await expect(overview).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(launcher(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(launcher(page)).toBeFocused();
  await launcher(page).press('Enter');
  await expect(query(page)).toHaveValue('Unsubmitted policy query');
  await clickSettledClose(details(page).getByRole('button', { name: 'Close knowledge base details', exact: true }));
  await expect(details(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Open Search knowledge', exact: true })).toBeFocused();
});

test('KB Preview same-record reselection resets the displayed and submitted search settings',async({context,page})=>{
 await page.setViewportSize({width:1600,height:1000});
 const api=await open(context,page);
 await number(page,'Max Results').fill('9');
 await advanced(page);
 await toggle(page,'Include surrounding chunks').check();
 await mode(page,'Semantic');
 await query(page).fill('Discarded query');
 await locateClose(page).press('Enter');
 await expect(launcher(page)).toBeFocused();
 await details(page).getByRole('button',{name:'Close knowledge base details',exact:true}).press('Enter');
 const row=page.getByRole('button',{name:'Open Search knowledge',exact:true});
 for(let tab=0;tab<80&&!(await row.evaluate(element=>element===document.activeElement));tab++)await page.keyboard.press('Shift+Tab');
 await expect(row).toBeFocused();
 await row.press('Enter');
 await launcher(page).click();
 await expect(query(page)).toHaveValue('');
 await expect(number(page,'Max Results')).toHaveValue('5');
 await expect(form(page).getByRole('combobox',{name:'Search type',exact:true})).toHaveText('Hybrid');
 await advanced(page);
 await expect(toggle(page,'Include surrounding chunks')).not.toBeChecked();
 await run(page);
 expect(calls(api)).toHaveLength(1);
 expect(calls(api)[0]!.body).toMatchObject({limit:5,search_type:'hybrid',enable_surrounding_chunks:false});
 await expect(results(page).getByText('Controls have changed since this retrieval.',{exact:true})).toBeHidden();
});

test('local/knowledge-base.search.open',async({context,page})=>{const api=await open(context,page);await expect(form(page).getByRole('combobox',{name:'Search type',exact:true})).toHaveText('Hybrid');await expect(number(page,'Max Results')).toHaveValue('5');await expect(number(page,'Similarity Threshold')).toHaveValue('0.1');await expect(number(page,'Alpha')).toHaveCount(0);await expect(results(page)).toHaveCount(0);await expect(panel(page).getByText('No results found.',{exact:true})).toHaveCount(0);await advanced(page);await expect(number(page,'Alpha')).toHaveValue('0.5');await expect(number(page,'RRF k')).toHaveValue('60');await toggle(page,'Include surrounding chunks').check();await expect(number(page,'Neighboring chunks to include')).toHaveValue('2');expect(calls(api)).toHaveLength(0);});
test('local/knowledge-base.search.query',async({context,page})=>{const api=await open(context,page);await run(page);await query(page).fill('Edited but not submitted');await expect(query(page)).toHaveValue('Edited but not submitted');await expect(results(page)).toContainText('Alpha result');expect(calls(api)).toHaveLength(1);});
test('local/knowledge-base.search.blank',async({context,page})=>{const api=await open(context,page);for(const value of['','   ','\t']){await query(page).fill(value);await expect(form(page).getByRole('button',{name:'Search',exact:true})).toBeDisabled();}expect(calls(api)).toHaveLength(0);});
test('local/knowledge-base.search.run',async({context,page})=>{const api=await open(context,page);await run(page);expect(calls(api)[0]!.body).toEqual({query:'Find the policy',search_type:'hybrid',limit:5,similarity_threshold:.1,alpha:.5,rrf_k:60,enable_surrounding_chunks:false,neighboring_chunks_count:2,rerank:false});expect(api.calls.filter(c=>c.path.startsWith('/api/v1/knowledge-bases')&&c.method!=='GET').map(c=>c.path)).toEqual([endpoint]);await expect(results(page)).toContainText('3 results');});
test('local/knowledge-base.search.loading',async({context,page})=>{const api=await open(context,page);await run(page);await advanced(page);const hold=deferred();api.setBeforeRequest(async c=>{if(c.path===endpoint)await hold.promise;});await search(page);await expect(panel(page).getByText(/^Searching for “/)).toBeVisible();for(const field of[query(page),form(page).getByRole('combobox',{name:'Search type',exact:true}),number(page,'Max Results'),number(page,'Similarity Threshold')])await expect(field).toBeDisabled();await expect(results(page)).toHaveCount(0);await expect(number(page,'Alpha')).toBeEnabled();await number(page,'Alpha').fill('0.7');hold.resolve();await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.alpha).toBe(.5);await expect(results(page)).toContainText('Controls have changed since this retrieval.');});
test('local/knowledge-base.search.error',async({context,page})=>{const api=await open(context,page);await query(page).fill('First rejected query');api.failures.set(`POST ${endpoint}`,403);await search(page);await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toContainText('Synthetic failure');await expect(query(page)).toHaveValue('First rejected query');await expect(form(page).getByRole('button',{name:'Search',exact:true})).toBeEnabled();await expect(panel(page).getByText('No results found.',{exact:true})).toHaveCount(0);api.failures.clear();await run(page);api.failures.set(`POST ${endpoint}`,503);await search(page);await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toContainText('Synthetic failure');await expect(results(page)).toContainText('Alpha result');});
test('local/knowledge-base.search.retry',async({context,page})=>{const api=await open(context,page);api.failures.set(`POST ${endpoint}`,503);await query(page).fill('Rejected');await search(page);await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toBeVisible();api.failures.clear();await query(page).fill('Current retry');await number(page,'Max Results').fill('7');await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body).toMatchObject({query:'Current retry',limit:7});});
test('local/knowledge-base.search.tab-return', async ({context,page}) => {
  const api = await open(context,page);
  await details(page).getByRole('tab',{name:'Files',exact:true}).click();
  await advanced(page);
  await number(page,'Alpha').fill('0.8');
  await run(page,'Retained parent query');
  await expect(details(page).getByRole('tab',{name:'Search Preview',exact:true})).toHaveCount(0);
  await locateClose(page).click();
  await expect(launcher(page)).toBeFocused();
  await expect(details(page).getByRole('tab',{name:'Files',selected:true})).toBeVisible();
  await launcher(page).press('Enter');
  await expect(panel(page).getByRole('heading',{name:'Search preview',exact:true})).toBeFocused();
  await expect(query(page)).toHaveValue('Retained parent query');
  await expect(number(page,'Alpha')).toHaveValue('0.8');
  await expect(results(page)).toContainText('Alpha 0.8');
  expect(calls(api)).toHaveLength(1);
});
test('local/knowledge-base.search.type',async({context,page})=>{const api=await open(context,page);await advanced(page);for(const[type,help,hybrid]of[['Keyword','Keyword search ignores the similarity threshold.',false],['Semantic','Semantic search applies a cosine similarity threshold.',false],['Hybrid','Hybrid search applies the threshold to its semantic branch.',true]]as const){await mode(page,type);await expect(form(page).getByText(help,{exact:true})).toBeVisible();await expect(number(page,'Alpha')).toHaveCount(hybrid?1:0);await expect(number(page,'RRF k')).toHaveCount(hybrid?1:0);}expect(calls(api)).toHaveLength(0);});
test('local/knowledge-base.search.max-results',async({context,page})=>{const api=await open(context,page);await query(page).fill('Limits');for(const value of['0','101','1.5']){await number(page,'Max Results').fill(value);await search(page);expect(calls(api)).toHaveLength(0);}for(const value of['1','100','']){await number(page,'Max Results').fill(value);await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.limit).toBe(value?Number(value):undefined);}});
test('local/knowledge-base.search.threshold',async({context,page})=>{const api=await open(context,page);await query(page).fill('Threshold');for(const value of['-0.1','1.1','0.15']){await number(page,'Similarity Threshold').fill(value);await search(page);expect(calls(api)).toHaveLength(0);}await mode(page,'Keyword');for(const value of['0','1','']){await number(page,'Similarity Threshold').fill(value);await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.similarity_threshold).toBe(value?Number(value):undefined);}});
test('local/knowledge-base.search.advanced.open',async({context,page})=>{const api=await open(context,page);await advanced(page);await number(page,'Alpha').fill('0.7');await disclosure(page).click();await expect(number(page,'Alpha')).toHaveCount(0);await disclosure(page).click();await expect(number(page,'Alpha')).toHaveValue('0.7');expect(calls(api)).toHaveLength(0);});
test('local/knowledge-base.search.alpha',async({context,page})=>{const api=await open(context,page);await advanced(page);await number(page,'Alpha').fill('0.7');await mode(page,'Semantic');await run(page);expect(calls(api).at(-1)!.body.alpha).toBe(.7);await mode(page,'Hybrid');await expect(number(page,'Alpha')).toHaveValue('0.7');});
test('local/knowledge-base.search.rrf-k',async({context,page})=>{const api=await open(context,page);await advanced(page);await number(page,'RRF k').fill('100000');await run(page);expect(calls(api).at(-1)!.body.rrf_k).toBe(100000);await number(page,'RRF k').fill('');await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body).not.toHaveProperty('rrf_k');});
test('local/knowledge-base.search.surrounding',async({context,page})=>{const api=await open(context,page);await advanced(page);await toggle(page,'Include surrounding chunks').check();await number(page,'Neighboring chunks to include').fill('4');await toggle(page,'Include surrounding chunks').uncheck();await expect(number(page,'Neighboring chunks to include')).toHaveCount(0);await run(page);expect(calls(api).at(-1)!.body).toMatchObject({enable_surrounding_chunks:false,neighboring_chunks_count:4});});
test('local/knowledge-base.search.neighbors',async({context,page})=>{const api=await open(context,page);await advanced(page);await toggle(page,'Include surrounding chunks').check();await query(page).fill('Neighbors');for(const value of['0','11']){await number(page,'Neighboring chunks to include').fill(value);await search(page);expect(calls(api)).toHaveLength(0);}for(const value of['1','10','']){await number(page,'Neighboring chunks to include').fill(value);await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.neighboring_chunks_count).toBe(value?Number(value):undefined);}});
test('local/knowledge-base.search.field-weighting',async({context,page})=>{const api=await open(context,page);await advanced(page);await toggle(page,'Enable field weighting').check();await expect(form(page).getByText('Custom',{exact:true})).toBeVisible();await toggle(page,'Enable field weighting').uncheck();await expect(form(page).getByText('Custom',{exact:true})).toHaveCount(0);expect(calls(api)).toHaveLength(0);});
test('local/knowledge-base.search.rerank',async({context,page})=>{const api=await open(context,page);await advanced(page);await toggle(page,'Enable reranking').check();await run(page);expect(calls(api).at(-1)!.body.rerank).toBe(true);await toggle(page,'Enable reranking').uncheck();await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.rerank).toBe(false);});
test('local/knowledge-base.search.option-inputs',async({context,page})=>{
 const api=await open(context,page);await advanced(page);await query(page).fill('Numeric option boundaries');
 for(const [label,key,invalid,valid,reset]of[
  ['Alpha','alpha',['-0.1','1.1','0.15'],['0','1',''],'0.5'],
  ['RRF k','rrf_k',['0','-1','1.5'],['1','100000',''],'60'],
 ]as const){
  for(const value of invalid){await number(page,label).fill(value);const before=calls(api).length;await search(page);expect(calls(api)).toHaveLength(before);expect(await number(page,label).evaluate((input:HTMLInputElement)=>input.validity.valid)).toBe(false);}
  for(const value of valid){await number(page,label).fill(value);await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body[key]).toBe(value?Number(value):undefined);}
  await number(page,label).fill(reset);
 }
 await toggle(page,'Include surrounding chunks').check();await number(page,'Neighboring chunks to include').fill('1.5');const before=calls(api).length;await search(page);expect(calls(api)).toHaveLength(before);await number(page,'Neighboring chunks to include').fill('2');
 for(const[label,initial,key]of[['Max Results','5','limit'],['Similarity Threshold','0.1','similarity_threshold'],['Alpha','0.5','alpha'],['RRF k','60','rrf_k'],['Neighboring chunks to include','2','neighboring_chunks_count']]as const){
  await number(page,label).fill(initial);await number(page,label).press('ControlOrMeta+A');await number(page,label).press('e');await expect(number(page,label)).toHaveValue(initial);await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body[key]).toBe(Number(initial));
 }
 await number(page,'Alpha').fill('0.7');await mode(page,'Keyword');await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body.alpha).toBe(.7);await mode(page,'Hybrid');await expect(number(page,'Alpha')).toHaveValue('0.7');await number(page,'Alpha').fill('');await search(page);await expect(results(page)).toContainText('Alpha result');expect(calls(api).at(-1)!.body).not.toHaveProperty('alpha');
});
test('local/knowledge-base.search.option-badge',async({context,page})=>{await open(context,page);await mode(page,'Keyword');await number(page,'Max Results').fill('8');await number(page,'Similarity Threshold').fill('0.2');await expect(form(page).getByText('Custom',{exact:true})).toHaveCount(0);await mode(page,'Hybrid');await advanced(page);for(const[label,value,initial]of[['Alpha','0.7','0.5'],['RRF k','61','60']]){await number(page,label).fill(value);await expect(form(page).getByText('Custom',{exact:true})).toBeVisible();await number(page,label).fill(initial);await expect(form(page).getByText('Custom',{exact:true})).toHaveCount(0);}await toggle(page,'Include surrounding chunks').check();await number(page,'Neighboring chunks to include').fill('3');await toggle(page,'Include surrounding chunks').uncheck();await expect(form(page).getByText('Custom',{exact:true})).toBeVisible();});
test('local/knowledge-base.search.field-weighting-contract',async({context,page})=>{const api=await open(context,page);await advanced(page);await toggle(page,'Enable field weighting').check();await expect(form(page).getByText('Field weighting is unavailable in this control and does not affect retrieval.',{exact:true})).toBeVisible();await run(page);for(const key of['field_alphas','fieldWeighting','enable_field_weighting'])expect(calls(api).at(-1)!.body).not.toHaveProperty(key);});
test('local/knowledge-base.search.no-results',async({context,page})=>{const api=await open(context,page,a=>a.knowledgeBaseSearchResults.set(id,[]));await expect(panel(page).getByText('No results found.',{exact:true})).toHaveCount(0);await query(page).fill('No matches');await search(page);await expect(results(page).getByText('No results found.',{exact:true})).toBeVisible();expect(calls(api)).toHaveLength(1);});
test('local/knowledge-base.search.result-content',async({context,page})=>{const long='Retrieved text '+ 'x'.repeat(300),api=await open(context,page,a=>a.knowledgeBaseSearchResults.get(id)![0]!.content=long);await run(page);await expect(results(page)).toContainText('Policies.md');const excerpt=results(page).getByText(long.slice(0,239)+'…',{exact:true});await expect(excerpt).toBeVisible();expect((await excerpt.innerText()).length).toBe(240);await expect(results(page).locator('textarea,input,[contenteditable="true"]')).toHaveCount(0);await expect(results(page).getByRole('button')).toHaveCount(0);await expect(results(page).getByRole('link')).toHaveCount(0);expect(calls(api)).toHaveLength(1);});
test('local/knowledge-base.search.result-score',async({context,page})=>{const api=await open(context,page);await run(page);await expect(results(page)).toContainText('RRF 0.031');await expect(results(page)).toContainText('n/a');api.knowledgeBaseSearchResults.get(id)![0]!.score_kind='cosine_similarity';api.knowledgeBaseSearchResults.get(id)![0]!.score=.875;await search(page);await expect(results(page)).toContainText('Cosine similarity 0.875');});
test('local/knowledge-base.search.result-grouping',async({context,page})=>{const api=await open(context,page);await run(page);await expect(results(page).getByRole('heading',{level:4})).toHaveText(['Policies.md','Guides.txt']);const group=results(page).getByRole('region',{name:'Policies.md',exact:true});await expect(group.getByRole('heading',{level:5})).toHaveText(['Alpha result','Result 3']);for(const row of api.knowledgeBaseSearchResults.get(id)!)row.source_file='One source';await search(page);await expect(results(page).getByRole('heading',{level:4})).toHaveText(['Results']);});
test('local/knowledge-base.search.result-truth',async({context,page})=>{const api=await open(context,page);await run(page,'Original question');await advanced(page);await number(page,'Alpha').fill('0.7');await query(page).fill('Current question');await expect(results(page)).toContainText('Results for “Original question”');await expect(results(page)).toContainText('Alpha 0.5');await expect(results(page)).toContainText('Controls have changed since this retrieval.');api.failures.set(`POST ${endpoint}`,503);await search(page);await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toContainText('Synthetic failure');await expect(results(page)).toContainText('Previous results');await expect(results(page)).toContainText('Original question');await expect(results(page).getByText('No results found.',{exact:true})).toHaveCount(0);});
test('local/knowledge-base.search.response-metadata',async({context,page})=>{const api=await open(context,page,a=>{a.knowledgeBaseSearchResults.set(id,[]);a.knowledgeBaseSearchMetadata.set(id,{errors:[{kb_id:id,kb_name:'Search knowledge',error:'index_processing',message:'Indexing is still in progress.'}]});});await query(page).fill('Structured response');await search(page);await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toContainText('Search for “Structured response” returned an incomplete response.');await expect(panel(page).getByRole('region',{name:'Retrieval preview',exact:true}).getByRole('alert')).toContainText('Indexing is still in progress.');await expect(panel(page).getByText('No results found.',{exact:true})).toHaveCount(0);api.knowledgeBaseSearchResults.set(id,[{...docs[0],score_kind:'bm25',score:7.25,bm25_score:7.25}]);await search(page);await expect(results(page)).toContainText('Partial results');await expect(results(page)).toContainText('BM25 7.25');await expect(results(page)).not.toContainText('725%');api.knowledgeBaseSearchMetadata.set(id,{errors:null,truncated:true,threshold_applied_to:'none'});await search(page);await expect(results(page)).toContainText('Results are truncated.');await expect(results(page)).toContainText('Threshold not applied.');});
test('qa/knowledge-base.search keyboard submission and narrow result layout remain usable',{ tag: '@viewport-matrix' }, async({context,page},testInfo)=>{
 const api=await open(context,page,a=>a.knowledgeBaseSearchResults.get(id)![0]!.content='Long retrieval '+ 'x'.repeat(400));await query(page).fill('Keyboard query');await query(page).press('Enter');await expect(results(page)).toContainText('Alpha result');expect(calls(api)).toHaveLength(1);
 for(const width of viewportWidths([1600,390,320])){await page.setViewportSize({width,height:900});await query(page).scrollIntoViewIfNeeded();await expect(query(page)).toBeInViewport();await expect(locateClose(page)).toBeInViewport();await results(page).scrollIntoViewIfNeeded();expect(await results(page).evaluate(node=>node.scrollWidth<=node.clientWidth)).toBe(true);expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:testInfo.outputPath(`search-${width}.png`)});}
});
test('qa/knowledge-base.search old responses cannot replace a closed, newer or switched-scope workspace',async({context,page})=>{
 const api=await open(context,page);let hold=deferred();api.setBeforeRequest(async c=>{if(c.path===endpoint)await hold.promise;});await query(page).fill('Old target');await search(page);await expect(panel(page).getByText(/^Searching for “/)).toBeVisible();await locateClose(page).click();hold.resolve();await launcher(page).click();await expect(query(page)).toHaveValue('Old target');await expect(results(page)).toHaveCount(0);await clickSettledClose(details(page).getByRole('button',{name:'Close knowledge base details',exact:true}));await expect(panel(page)).toHaveCount(0);await page.getByRole('button',{name:'Open Search knowledge',exact:true}).press('Enter');await launcher(page).click();await expect(query(page)).toHaveValue('');
 hold=deferred();await query(page).fill('Older selection');await search(page);await expect(panel(page).getByText(/^Searching for “/)).toBeVisible();await locateClose(page).click();await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:'Open Other knowledge',exact:true}).press('Enter');hold.resolve();await launcher(page).click();await expect(query(page)).toHaveValue('');await expect(results(page)).toHaveCount(0);
 await locateClose(page).click();await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:'Open Search knowledge',exact:true}).press('Enter');await launcher(page).click();hold=deferred();await query(page).fill('Original tenant');await search(page);await expect(panel(page).getByText(/^Searching for “/)).toBeVisible();await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true}).press('Enter');const picker=page.locator('[data-acorn-popover-content]:visible');await picker.getByRole('combobox',{name:'Product',exact:true}).click();await page.getByRole('option',{name:'Connected product',exact:true}).click();await picker.getByRole('button',{name:'Apply context',exact:true}).click();await expect(page).toHaveURL(/scopeType=product/);hold.resolve();await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'Open Search knowledge',exact:true})).toBeVisible();expect(calls(api).at(-1)!.headers.has('x-agentflow-scope-id')).toBe(false);
});
