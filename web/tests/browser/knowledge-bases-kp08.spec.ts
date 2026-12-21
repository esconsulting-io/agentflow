import { knowledgeBaseFileUploadDialog, openKnowledgeBaseFileUpload } from './upload-dialogs';
import { viewportWidths } from './viewport-lanes';
import {tableAction,tableActionMenuButton,deleteKnowledgeBaseFile} from './table-actions';
import {expect,test} from '@playwright/test';
import type {Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import type {sdkApiFixture} from '../fixtures/sdk-agents-api';
import {deferred} from '../fixtures/knowledge-bases-api';
import { clickSettledClose } from './drawer-actions';
const id='90000000-0000-4000-8000-000000000081',endpoint=`/api/v1/knowledge-bases/${id}`;
const files=[{filename:'Alpha guide.txt',display_name:null,filepath:'docs/alpha.txt',document_id:'document-alpha',chunk_count:2,size_bytes:12,file_type:'.txt',media_type:'text/plain',last_modified:'2026-01-02T12:00:00Z',processing_status:'completed'},
 {filename:'Beta guide.pdf',display_name:null,filepath:'docs/beta.pdf',document_id:'document-beta',chunk_count:3,size_bytes:200,file_type:'PDF',media_type:'application/pdf',last_modified:'2025-12-31T12:00:00Z',processing_status:'processing'},
 {filename:'Path only.md',display_name:null,filepath:'docs/path.md',document_id:null,chunk_count:0,size_bytes:0,file_type:null,media_type:'text/markdown',last_modified:null,processing_status:null}];
type Api=ReturnType<typeof sdkApiFixture>;
const panel=(p:Page)=>p.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
const table=(p:Page)=>panel(p).getByRole('table',{name:'Knowledge base files',exact:true});
const query=(p:Page)=>panel(p).getByRole('searchbox',{name:'Search files',exact:true});
const activity=(p:Page)=>p.getByRole('region',{name:'Knowledge base file operations',exact:true});
const upload=(p:Page)=>panel(p).getByRole('button',{name:'Upload',exact:true});
async function chooseFiles(page:Page,files:ReturnType<typeof file>|ReturnType<typeof file>[]){
 const dialog=await openKnowledgeBaseFileUpload(page);
 await dialog.locator('input[type="file"]').setInputFiles(files);
 await expect(dialog).toBeHidden();
}
const remove=(p:Page,name='Alpha guide.txt')=>tableAction(p,`Delete ${name}`);
const mutations=(a:Api)=>a.calls.filter(c=>c.path.startsWith(endpoint)&&c.method!=='GET');
const file=(name='Added guide.txt')=>({name,mimeType:'text/plain',buffer:Buffer.from('New source bytes')});
async function open(context:Parameters<typeof connect>[0],page:Page,prepare?:(api:Api)=>void){const {api}=await connect(context,page,undefined,a=>{a.knowledgeBases.push({id,name:'Files knowledge',description:'Saved source knowledge',file_count:3,chunk_count:5,processing_status:'ready',requires_refresh:false});a.knowledgeBaseFiles.set(id,structuredClone(files));prepare?.(a);});await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Knowledge Bases',exact:true}).click();await page.getByRole('button',{name:'Open Files knowledge',exact:true}).click();return api;}
async function tab(p:Page){await expect(panel(p).getByRole('tab',{name:'Files',exact:true})).toBeVisible({timeout:1200});await panel(p).getByRole('tab',{name:'Files',exact:true}).click();}
async function ready(context:Parameters<typeof connect>[0],p:Page,prepare?:(api:Api)=>void){
 const api=await open(context,p,prepare);
 await tab(p);
 await expect(query(p)).toBeEnabled();
 const replacement=panel(p).getByRole('region',{name:'Replace an original file',exact:true});
 await expect(replacement.getByRole('button',{name:'Refresh sources',exact:true})).toBeEnabled();
 return api;
}

test('local/knowledge-base.files.open',async({context,page})=>{const api=await ready(context,page);await expect(table(page).getByRole('columnheader')).toHaveText(['Name','Knowledge Base','Type','Updated','Actions']);await expect(table(page).getByRole('rowheader')).toHaveCount(3);await expect(upload(page)).toBeEnabled();const count=api.calls.filter(c=>c.path===endpoint+'/files').length;await panel(page).getByRole('tab',{name:'Overview',exact:true}).click();await tab(page);expect(api.calls.filter(c=>c.path===endpoint+'/files')).toHaveLength(count);});
test('local/knowledge-base.files.loading',async({context,page})=>{const hold=deferred();await open(context,page,a=>a.setBeforeRequest(async c=>{if(c.path===endpoint+'/files')await hold.promise;}));await tab(page);await expect(panel(page).getByText('Loading files…',{exact:true})).toBeVisible();await expect(query(page)).toBeDisabled();await expect(panel(page).getByText('No files found.',{exact:true})).toHaveCount(0);hold.resolve();await expect(table(page).getByRole('rowheader')).toHaveCount(3);});
test('local/knowledge-base.files.empty',async({context,page})=>{await ready(context,page,a=>a.knowledgeBaseFiles.set(id,[]));await expect(panel(page).getByText('No files found.',{exact:true})).toBeVisible();await expect(panel(page).locator('acorn-collection').getByRole('alert')).toHaveCount(0);await expect(panel(page).getByRole('region',{name:'Replace an original file',exact:true})).toContainText('Couldn’t verify current sources and authority.');});
test('local/knowledge-base.files.search.match',async({context,page})=>{const api=await ready(context,page);const before=api.calls.length;for(const[value,names]of [['ALPHA',['Alpha guide.txt']],['Files knowledge',['Alpha guide.txt','Beta guide.pdf','Path only.md']],['application/pdf',['Beta guide.pdf']],['docs/alpha.txt',[]],['processing',[]]]as const){await query(page).fill(value);await expect(table(page).getByRole('rowheader')).toHaveCount(names.length);for(const name of names)await expect(table(page).getByRole('rowheader',{name,exact:true})).toBeVisible();}expect(api.calls).toHaveLength(before);});
test('local/knowledge-base.files.search.no-match',async({context,page})=>{const api=await ready(context,page);await query(page).fill('Missing source');await expect(panel(page).getByText('No files match your search.',{exact:true})).toBeVisible();await expect(query(page)).toHaveValue('Missing source');expect(api.knowledgeBaseFiles.get(id)).toHaveLength(3);});
test('local/knowledge-base.files.search.clear',async({context,page})=>{const api=await ready(context,page),before=api.calls.length;await query(page).fill('Beta');await expect(table(page).getByRole('rowheader')).toHaveCount(1);await panel(page).getByRole('button',{name:'Clear search',exact:true}).click();await expect(query(page)).toHaveValue('');await expect(table(page).getByRole('rowheader')).toHaveCount(3);expect(api.calls).toHaveLength(before);});
test('local/knowledge-base.files.sort',async({context,page})=>{await ready(context,page);for(const field of ['Name','Knowledge Base','Type','Updated']){const header=table(page).getByRole('columnheader',{name:field,exact:true});await header.getByRole('button').click();await expect(header).toHaveAttribute('aria-sort','ascending');if(field==='Name')await expect(table(page).getByRole('rowheader').first()).toHaveAccessibleName('Alpha guide.txt');if(field==='Updated')await expect(table(page).getByRole('rowheader').first()).toHaveAccessibleName('Path only.md');await header.getByRole('button').click();await expect(header).toHaveAttribute('aria-sort','descending');await header.getByRole('button').click();await expect(header).toHaveAttribute('aria-sort','none');}});
test('local/knowledge-base.files.tab-return',async({context,page})=>{const api=await ready(context,page);await query(page).fill('Beta');await table(page).getByRole('columnheader',{name:'Name',exact:true}).getByRole('button').click();const before=api.calls.length;await panel(page).getByRole('tab',{name:'Overview',exact:true}).click();await tab(page);await expect(query(page)).toHaveValue('');await expect(table(page).getByRole('rowheader')).toHaveCount(3);await expect(table(page).getByRole('columnheader',{name:'Name',exact:true})).toHaveAttribute('aria-sort','none');await expect(panel(page).getByText('Loading current sources and authority…',{exact:true})).toBeHidden();expect(api.calls.slice(before).every(call=>call.method==='GET'&&[endpoint,'/api/v1/settings','/api/v1/standalone/access/tenants'].includes(call.path))).toBe(true);expect(mutations(api)).toHaveLength(0);});
test('local/knowledge-base.files.add',async({context,page})=>{const api=await ready(context,page);await chooseFiles(page,[file(),file('Second guide.txt')]);await expect(activity(page)).toContainText('Upload accepted');await expect(table(page).getByRole('rowheader',{name:'Added guide.txt',exact:true})).toBeVisible();const call=mutations(api)[0]!;expect(call.path).toBe(endpoint+'/documents');const sent=call.body.files as File[];expect(sent.map(f=>f.name)).toEqual(['Added guide.txt','Second guide.txt']);expect(await sent[0]!.text()).toBe('New source bytes');expect(api.knowledgeBaseFiles.get(id)).toHaveLength(5);for(const path of [endpoint,endpoint+'/files',endpoint+'/content'])expect(api.calls.filter(c=>c.path===path&&c.method==='GET').length).toBeGreaterThan(1);});
test('local/knowledge-base.files.upload.picker-cancel',async({context,page})=>{
 const api=await ready(context,page);
 const dialog=await openKnowledgeBaseFileUpload(page);
 const [chooser]=await Promise.all([page.waitForEvent('filechooser'),dialog.getByRole('button',{name:'Choose files',exact:true}).click()]);
 await chooser.setFiles([]);
 await expect(dialog).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(dialog).toBeHidden();
 await expect(upload(page)).toBeFocused();
 await expect(table(page).getByRole('rowheader')).toHaveCount(3);
 expect(mutations(api)).toHaveLength(0);
});
test('local/knowledge-base.files.upload.pending',async({context,page})=>{const api=await ready(context,page),hold=deferred();api.setBeforeRequest(async c=>{if(c.method==='POST'&&c.path===endpoint+'/documents')await hold.promise;});await chooseFiles(page,file());await expect(upload(page)).toBeDisabled();await expect(activity(page)).toContainText('Uploading');await upload(page).evaluate(button=>(button as HTMLButtonElement).click());await expect(knowledgeBaseFileUploadDialog(page)).toBeHidden();expect(mutations(api)).toHaveLength(1);hold.resolve();await expect(activity(page)).toContainText('Upload accepted');await expect(activity(page)).toContainText('queued');await expect(upload(page)).toBeDisabled();await activity(page).getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');expect(mutations(api)).toHaveLength(1);});
test('local/knowledge-base.files.upload.error',async({context,page})=>{const api=await ready(context,page);api.failures.set(`POST ${endpoint}/documents`,422);await chooseFiles(page,file());await expect(activity(page)).toContainText('Synthetic failure');await expect(activity(page)).toContainText('Files knowledge');await expect(table(page).getByRole('rowheader')).toHaveCount(3);await expect(upload(page)).toBeEnabled();api.failures.clear();await chooseFiles(page,file());await expect(activity(page)).toContainText('Upload accepted');expect(mutations(api)).toHaveLength(2);});
test('local/knowledge-base.files.upload.confirmation-error',async({context,page})=>{const api=await ready(context,page);api.failures.set(`GET ${endpoint}`,503);await chooseFiles(page,file());await expect(activity(page)).toContainText('Upload accepted');await expect(activity(page)).toContainText('Detail confirmation failed');expect(api.knowledgeBaseFiles.get(id)).toHaveLength(4);api.failures.clear();for(const row of api.knowledgeBaseFiles.get(id)!)row.processing_status='completed';await activity(page).getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');await expect(table(page).getByRole('rowheader',{name:'Added guide.txt',exact:true})).toBeVisible();await expect(upload(page)).toBeEnabled();expect(mutations(api)).toHaveLength(1);});
test('local/knowledge-base.file.delete',async({context,page})=>{const api=await ready(context,page);await deleteKnowledgeBaseFile(page,'Alpha guide.txt');await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);expect(mutations(api)[0]!.path).toBe(endpoint+'/sources/document-alpha');expect(api.knowledgeBaseFiles.get(id)?.map(f=>f.document_id)).toEqual(['document-beta',null]);await expect(page.getByRole('alertdialog',{name:'Delete file?',exact:true})).toHaveCount(0);await expect(panel(page)).toBeVisible();});
test('local/knowledge-base.file.delete.no-id',async({context,page})=>{const api=await ready(context,page),before=api.calls.length;await tableActionMenuButton(page,'Delete Path only.md').click();await expect(remove(page,'Path only.md')).toBeDisabled();await expect(remove(page,'Path only.md')).toHaveAccessibleDescription('Source generation is unavailable. Reload the details before deleting.');await remove(page,'Path only.md').evaluate((item:HTMLElement)=>item.click());await expect(page.getByRole('alertdialog')).toHaveCount(0);await expect(table(page).getByRole('rowheader',{name:'Path only.md',exact:true})).toBeVisible();expect(api.calls).toHaveLength(before);});
test('local/knowledge-base.file.delete.error',async({context,page})=>{const api=await ready(context,page);api.failures.set(`DELETE ${endpoint}/sources/document-alpha`,403);await deleteKnowledgeBaseFile(page,'Alpha guide.txt');await expect(activity(page)).toContainText('Alpha guide.txt');await expect(activity(page)).toContainText('Synthetic failure');await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toBeVisible();await expect(remove(page)).toBeEnabled();api.failures.clear();await deleteKnowledgeBaseFile(page,'Alpha guide.txt');await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);});
test('local/knowledge-base.file.delete.busy',async({context,page})=>{const api=await ready(context,page),hold=deferred();api.setBeforeRequest(async c=>{if(c.method==='DELETE')await hold.promise;});await deleteKnowledgeBaseFile(page,'Alpha guide.txt');await expect(remove(page)).toBeDisabled();await remove(page).evaluate((b:HTMLButtonElement)=>b.click());expect(mutations(api)).toHaveLength(1);await expect(activity(page)).toContainText('Removing');hold.resolve();await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);});
test('local/knowledge-base.file.delete.confirmation-error',async({context,page})=>{const api=await ready(context,page);api.failures.set(`GET ${endpoint}/files`,503);await deleteKnowledgeBaseFile(page,'Alpha guide.txt');await expect(activity(page)).toContainText('Document deletion accepted');await expect(activity(page)).toContainText('Detail confirmation failed');api.failures.clear();await activity(page).getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);expect(mutations(api)).toHaveLength(1);});
test('qa/knowledge-base.files preserves the original mutation while newer detail and Files layout change',{ tag: '@viewport-matrix' }, async({context,page})=>{
 const other='90000000-0000-4000-8000-000000000082',api=await ready(context,page,a=>a.knowledgeBases.push({id:other,name:'Other files knowledge',file_count:0,chunk_count:0,processing_status:'ready',requires_refresh:false})),hold=deferred();api.setBeforeRequest(async c=>{if(c.path===endpoint+'/documents'&&c.method==='POST')await hold.promise;});await chooseFiles(page,file());await expect(upload(page)).toBeDisabled();await clickSettledClose(panel(page).getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:'Open Other files knowledge',exact:true}).press('Enter');await expect(panel(page).getByRole('heading',{name:'Other files knowledge',exact:true})).toBeVisible();hold.resolve();await expect(page.getByRole('region',{name:'Knowledge base file operations',exact:true,includeHidden:true})).toContainText('Upload accepted');await expect(panel(page).getByRole('heading',{name:'Other files knowledge',exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close knowledge base details',exact:true}));await page.getByRole('button',{name:'Open Files knowledge',exact:true}).click();await tab(page);await expect(table(page).getByRole('rowheader',{name:'Added guide.txt',exact:true})).toBeVisible();await expect(upload(page)).toBeDisabled();api.knowledgeBaseFiles.get(id)!.at(-1)!.processing_status='completed';await activity(page).getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');await expect(upload(page)).toBeEnabled();expect(mutations(api)).toHaveLength(1);
 for(const width of viewportWidths([1600,390,320])){
  await page.setViewportSize({width,height:900});
  await expect(query(page)).toBeVisible();
  await expect(panel(page).getByRole('button',{name:'Close knowledge base details',exact:true})).toBeInViewport();
  const files=table(page);
  await expect(files.getByRole('columnheader',{name:'Name',exact:true})).toBeInViewport();
  await expect(files.getByRole('button',{name:'Actions for Alpha guide.txt',exact:true})).toBeInViewport();
  const updated=files.getByRole('columnheader',{name:'Updated',exact:true});
  if(width===320) await expect(updated).toHaveCount(0);
  else { await updated.scrollIntoViewIfNeeded(); await expect(updated).toBeInViewport(); }
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:`${process.env.KB_SCREENSHOT_DIR}/files-${width}.png`});
 }
});
test('qa/knowledge-base.files lost upload and removal responses reconcile without repeating writes',async({context,page})=>{
 const api=await ready(context,page);api.lostResponses.add(`POST ${endpoint}/documents`);await chooseFiles(page,file());const uploadCard=activity(page).getByRole('article').filter({hasText:'Added guide.txt'});await expect(uploadCard).toContainText('Outcome unknown');await expect(upload(page)).toBeDisabled();api.knowledgeBaseFiles.get(id)!.at(-1)!.processing_status='completed';await uploadCard.getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');await expect(uploadCard).toContainText('cannot safely identify');await expect(upload(page)).toBeDisabled();expect(mutations(api)).toHaveLength(1);
 api.lostResponses.add(`DELETE ${endpoint}/sources/document-alpha`);await deleteKnowledgeBaseFile(page,'Alpha guide.txt');const deletion=activity(page).getByRole('article').filter({hasText:'Alpha guide.txt'});await expect(deletion).toContainText('Outcome unknown');await expect(remove(page)).toBeDisabled();await deletion.getByRole('button',{name:'Reconcile files',exact:true}).press('Enter');await expect(deletion).toContainText('Document absence confirmed');await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);expect(mutations(api)).toHaveLength(2);
});
test('file deletion confirms, cancels without a write and restores focus',async({context,page})=>{
 const api=await ready(context,page),source=tableActionMenuButton(page,'Delete Alpha guide.txt');
 await source.focus();await source.press('Enter');
 const menu=page.getByRole('menu',{name:'Actions for Alpha guide.txt',exact:true});
 await expect(menu).toBeFocused();await menu.press('Home');await menu.press('Enter');
 const dialog=page.getByRole('alertdialog',{name:'Delete file?',exact:true});
 await expect(dialog.getByRole('button',{name:'Cancel',exact:true})).toBeFocused();
 expect(mutations(api)).toHaveLength(0);await page.keyboard.press('Escape');
 await expect(dialog).toHaveCount(0);await expect(source).toBeFocused();
 await expect(page.getByRole('region',{name:'Document preview',exact:true})).toHaveCount(0);
 expect(mutations(api)).toHaveLength(0);
 await deleteKnowledgeBaseFile(page,'Alpha guide.txt');
 await expect(table(page).getByRole('rowheader',{name:'Alpha guide.txt',exact:true})).toHaveCount(0);
 await expect(table(page)).toBeFocused();expect(mutations(api)).toHaveLength(1);
});
