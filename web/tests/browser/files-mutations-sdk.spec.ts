import { chooseDrawerAction, drawerActionTrigger, clickSettledClose } from './drawer-actions';
import {test,expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import {samplePdf} from '../fixtures/local-file-preview';
const initialId='11111111-1111-4111-8111-111111111111';
function gate(){let release!:()=>void;const promise=new Promise<void>(resolve=>release=resolve);return{promise,release};}
type StoredFile={file_id:string;original_name:string;file_type:string;file_size:number;estimated_tokens:number;summary:string;uploaded_at:string;processing_status:'ready'|'processing'|'unavailable';processing_error_code:null;processing_error:null;content_preview_truncated:boolean;content:string};
const errors=new WeakMap<Page,{page:string[];demo:string[]}>();test.use({viewport:{width:1440,height:1000}});
test.beforeEach(async({page})=>{const found={page:[] as string[],demo:[] as string[]};errors.set(page,found);page.on('pageerror',e=>found.page.push(e.message));page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))found.demo.push(r.url());});await page.addInitScript(()=>{window.__fileMutationErrors=[];window.addEventListener('error',e=>window.__fileMutationErrors!.push(e.message));});});
test.afterEach(async({page})=>{expect(errors.get(page)).toEqual({page:[],demo:[]});if(!page.isClosed())expect(await page.evaluate(()=>window.__fileMutationErrors)).toEqual([]);});
declare global{interface Window{__fileMutationErrors?:string[]}}
async function setup(context:BrowserContext,page:Page,maxBytes=10){
 await connect(context,page);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible({timeout:15000});let counter=2;
 const wire={owner:'sdk-user',postStatus:200,metadataStatus:200,deleteStatus:200,policyStatus:200,loseUpload:false,loseDelete:false,uploadGate:null as ReturnType<typeof gate>|null,rows:new Map<string,StoredFile>([[initialId,{file_id:initialId,original_name:'saved-notes.txt',file_type:'.txt',file_size:4,estimated_tokens:1,summary:'Fixture',uploaded_at:'2026-11-19T12:00:00Z',processing_status:'ready',processing_error_code:null,processing_error:null,content_preview_truncated:false,content:'test'}]]),calls:[] as {method:string;path:string;body:string|null}[]};
 await context.route('**/api/agentflow/api/v1/settings',r=>r.fulfill({json:{settings:{},user_id:wire.owner,tenant_name:'sdk-tenant'}}));
 await context.route('**/api/agentflow/api/v1/attachments**',async route=>{
  const request=route.request(),url=new URL(request.url()),method=request.method();wire.calls.push({method,path:url.pathname,body:method==='POST'?request.postData():null});const reply=(status:number,json:unknown)=>route.fulfill({status,json}).catch(()=>{}),publicRow=(file:StoredFile)=>{const{content:_,...rest}=file;return {can_delete:true,...rest};};
  if(url.pathname.endsWith('/policy')){await reply(wire.policyStatus,wire.policyStatus===200?{max_file_size_bytes:maxBytes,max_file_count:2,max_context_tokens_per_file:50000}:{detail:'Policy unavailable'});return;}
  if(method==='POST'){
   if(wire.postStatus!==200){await reply(wire.postStatus,{detail:'Fixture upload rejected'});return;}
   const data=request.postDataBuffer()!.toString('utf8').match(/name="file"; filename="([^"]*)"\r\nContent-Type: [^\r\n]+\r\n\r\n([\s\S]*?)\r\n--/);if(!data){await reply(422,{detail:'Missing multipart file'});return;}
   const id=`${String(counter++).padStart(8,'0')}-1111-4111-8111-111111111111`,file:StoredFile={file_id:id,original_name:data[1]!,file_type:'.'+data[1]!.split('.').at(-1),file_size:Buffer.byteLength(data[2]!),content:data[2]!,processing_status:'processing',estimated_tokens:1,summary:'Fixture upload',uploaded_at:'2026-11-19T12:01:00Z',processing_error_code:null,processing_error:null,content_preview_truncated:false};wire.rows.set(id,file);if(wire.uploadGate)await wire.uploadGate.promise;if(wire.loseUpload){wire.loseUpload=false;await route.abort('connectionreset');}else await reply(200,publicRow(file));return;
  }
  if(url.pathname.endsWith('/attachments')){const offset=Number(url.searchParams.get('offset')??0),limit=Number(url.searchParams.get('limit')??20),query=url.searchParams.get('query')??'',files=[...wire.rows.values()].filter(f=>f.original_name.includes(query));await reply(200,{attachments:files.slice(offset,offset+limit).map(publicRow),total_count:files.length,query_params:{agent_id:'universal',conversation_id:null,file_type:url.searchParams.get('file_type'),file_types:null,size_category:url.searchParams.get('size_category'),query:query||null,offset,limit}});return;}
  const id=url.pathname.split('/')[6]??'',file=wire.rows.get(id);
  if(method==='DELETE'){if(wire.deleteStatus!==200){await reply(wire.deleteStatus,{detail:'Fixture delete error'});return;}wire.rows.delete(id);if(wire.loseDelete){wire.loseDelete=false;await route.abort('connectionreset');}else await reply(200,{message:'Attachment deleted successfully'});return;}
  if(url.pathname.endsWith('/metadata')&&wire.metadataStatus!==200){await reply(wire.metadataStatus,{detail:'Fixture metadata error'});return;}
  if(!file){await reply(404,{detail:'Attachment not found'});return;}
  if(url.pathname.endsWith('/metadata')){await reply(200,{file_id:id,original_name:file.original_name,file_type:file.file_type,file_size:file.file_size,content_type:'text/plain'});return;}
  if(url.pathname.endsWith('/content')){await reply(200,{filename:file.original_name,file_path:`attachment/${id}`,content:file.content,size:file.file_size,last_modified:file.uploaded_at,file_type:'txt',encoding:'utf-8',processing_status:file.processing_status,content_preview_truncated:false});return;}
  await reply(200,{metadata:{...publicRow(file),conversation_id:null},content:{summary:file.summary,text_preview:file.content,structured:null,full_text_length:file.content.length}});
 });
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();await expect(page.getByRole('link',{name:'saved-notes.txt',exact:true})).toBeVisible();return wire;
}
const upload=(page:Page)=>page.getByRole('dialog',{name:'Upload files',exact:true}),preview=(page:Page)=>page.locator('acorn-drawer[open] [data-collection-detail="File preview"]');
async function choose(page:Page,files:{name:string;mimeType:string;buffer:Buffer}[]=[{name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('test')}]){await page.getByRole('button',{name:'Upload files',exact:true}).click();await expect(upload(page)).toContainText('Up to 2 files');await expect(page.locator('#workspace-upload-files')).toBeEnabled();await page.locator('#workspace-upload-files').setInputFiles(files);await expect(upload(page).getByRole('button',{name:'Upload selected files',exact:true})).toBeEnabled();}
test('Files closes the upload drawer after independently confirming a saved file',async({context,page})=>{
 const wire=await setup(context,page);
 const search=page.getByRole('searchbox',{name:'Search files',exact:true});
 await search.fill('notes');
 await expect(page).toHaveURL(/fileQuery=notes/);
 await choose(page);
 await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).press('Enter');
 await expect(upload(page)).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Upload files',exact:true})).toBeFocused();
 await expect(search).toHaveValue('notes');
 await expect(page.getByRole('row').filter({has:page.getByRole('link',{name:'notes.txt',exact:true})})).toContainText('Processing');
 expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
 expect(wire.calls.some(c=>c.path.endsWith('/metadata'))).toBe(true);
 expect(wire.calls.some(c=>c.path.endsWith('/content'))).toBe(false);
});
test('Files confirms duplicates hidden by the current search before uploading',async({context,page})=>{
 const wire=await setup(context,page);
 await page.getByRole('searchbox',{name:'Search files',exact:true}).fill('other-file');
 await expect(page.getByRole('heading',{name:'No matching files.',exact:true})).toBeVisible();
 await choose(page,[{name:'saved-notes.txt',mimeType:'text/plain',buffer:Buffer.from('copy')}]);
 await expect(upload(page)).toContainText('A file with this name and size is already listed.');
 await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();
 const confirmation=page.getByRole('alertdialog',{name:'Upload possible duplicates'});
 await expect(confirmation).toBeVisible();
 expect(wire.calls.filter(call=>call.method==='POST')).toHaveLength(0);
 await confirmation.getByRole('button',{name:'Review queue',exact:true}).click();
 await expect(confirmation).toBeHidden();
 expect(wire.calls.filter(call=>call.method==='POST')).toHaveLength(0);
});
test('Files browses and drops files into the same queue as confirmed uploads', async ({ context, page }) => {
 const wire = await setup(context, page);
 await page.getByRole('button', { name: 'Upload files', exact: true }).click();
 const panel = upload(page);
 const browse = panel.getByRole('button', { name: 'Choose files', exact: true });
 await expect(browse).toHaveAccessibleDescription('Drop files here. Up to 2 files per queue, 10 B each.');
 const chooser = page.waitForEvent('filechooser');
 await browse.press('Enter');
 await (await chooser).setFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('test') });
 const queue = panel.getByRole('list', { name: 'Selected files', exact: true });
 const stagedNote = queue.getByRole('listitem').filter({ hasText: 'notes.txt' });
 await expect(stagedNote.locator('[data-acorn-file-upload-meta]')).toHaveText('4 bytes');
 await panel.getByRole('button', { name: 'Upload selected files', exact: true }).click();
 await expect(panel).toHaveCount(0);
 await expect(page.getByRole('link', { name: 'notes.txt', exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Upload files', exact: true }).click();
 const files = await page.evaluateHandle(() => {
  const transfer = new DataTransfer();
  transfer.items.add(new File(['more'], 'appendix.txt', { type: 'text/plain' }));
  return transfer;
 });
 await browse.dispatchEvent('drop', { dataTransfer: files });
 await files.dispose();
 const staged = queue.getByRole('listitem').filter({ hasText: 'appendix.txt' });
 await expect(staged.locator('[data-acorn-file-upload-meta]')).toHaveText('4 bytes');
 await expect(stagedNote).toHaveCount(0);
 const remove = staged.getByRole('button', { name: 'Remove appendix.txt', exact: true });
 await expect(remove).toHaveText('');
 await expect(remove.locator('svg[data-acorn-icon="x"]')).toBeVisible();
 await remove.press('Enter');
 await expect(staged).toHaveCount(0);
 await expect(browse).toBeFocused();
 expect(wire.calls.filter(call => call.method === 'POST')).toHaveLength(1);

 await page.locator('#workspace-upload-files').setInputFiles([
  {name:'appendix.txt',mimeType:'text/plain',buffer:Buffer.from('more')},
  {name:'readme.txt',mimeType:'text/plain',buffer:Buffer.from('read')},
 ]);
 await expect(queue.getByRole('listitem')).toHaveCount(2);
 await panel.getByRole('button', { name: 'Upload selected files', exact: true }).click();
 await expect(panel).toHaveCount(0);
 await expect(page.getByRole('link', { name: 'appendix.txt', exact: true })).toBeVisible();
 await expect(page.getByRole('link', { name: 'readme.txt', exact: true })).toBeVisible();
 expect(wire.calls.filter(call => call.method === 'POST')).toHaveLength(3);
});
test('Files queue previews local PNG, PDF and text in 14px Acorn Items before upload',async({context,page},info)=>{
 const wire=await setup(context,page,1024*1024);
 const image={name:'release-banner.png',mimeType:'image/png',buffer:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAFAAAAAwCAIAAAAJh2qgAAABFElEQVR4nO2asU0EQRAEe0uXyTv4GBgEQArvIxEIYSCRAAY+AWBeCOSC+Y94JAQ9c8s3Ze05vVfasWZmXOyftQVPV/eb3IvCQGGgMFAYKAwUxtJ52fp4c/R1OL89XJ+V8PrB8wS7u9c282Vb1ZPmpdrLJKpt2sxm+7nOZxdeHbZ1zkxrW+TMzLYVzigMJn9e+yMzv63XGYWBwuBP1LOxqlEYKAwUBgoDhYHCQGHw+4jL2xe1YOmBoDBQGFhSGqra1dPDklLtbOxgojAwZhU9srdBjTGrwtnejscb53WuGD5gT3Q5F41aRukWz8+aIaXDtNGwtvR97YZx6ejc0/rKvHMgPv4X084cFAYKA4WBwmDrH+jmHfH7TvaDJqWhAAAAAElFTkSuQmCC','base64')};
 await choose(page,[image,{name:'release-brief.pdf',mimeType:'application/pdf',buffer:samplePdf()}]);
 const dialog=upload(page);
 const queue=dialog.getByRole('list',{name:'Selected files',exact:true});
 const row=(name:string)=>queue.getByRole('listitem').filter({has:page.getByText(name,{exact:true})});
 const imageRow=row(image.name);
 const thumbnail=imageRow.locator('acorn-item img[alt=""]');
 await expect(thumbnail).toBeVisible();
 await expect(thumbnail).toHaveCSS('border-top-width','1px');
 await expect(thumbnail).toHaveCSS('border-top-style','solid');
 await expect(imageRow.locator('[data-acorn-file-upload-meta]')).toHaveText('333 bytes');
 await expect(imageRow.getByText(image.name,{exact:true})).toHaveCSS('font-size','14px');
 await expect(row('release-brief.pdf').locator('acorn-item img[alt=""]')).toBeVisible();
 expect(await thumbnail.evaluate((element:HTMLImageElement)=>element.naturalWidth)).toBe(80);
 await page.screenshot({path:info.outputPath('upload-item-previews.png')});

 const source=(await thumbnail.getAttribute('src'))!;
 const remove=imageRow.getByRole('button',{name:'Remove release-banner.png',exact:true});
 await remove.focus();
 await remove.press('Enter');
 await expect(imageRow).toHaveCount(0);
 await expect.poll(()=>page.evaluate(async url=>{
  try{await fetch(url);return false;}catch{return true;}
 },source)).toBe(true);
 await expect(row('release-brief.pdf').getByRole('button',{name:'Remove release-brief.pdf',exact:true})).toBeFocused();

 await page.locator('#workspace-upload-files').setInputFiles({name:'release-notes.md',mimeType:'text/markdown',buffer:Buffer.from('# Release notes')});
 await expect(row('release-notes.md').locator('acorn-item img[alt=""]')).toBeVisible();
 await page.setViewportSize({width:390,height:844});
 await expect(queue.getByRole('listitem')).toHaveCount(2);
 await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
 await page.screenshot({path:info.outputPath('upload-item-previews-phone.png')});
 expect(wire.calls.some(call=>call.method==='POST'||call.path.endsWith('/download'))).toBe(false);
});
test('Files rejects oversized, unsupported, mismatched MIME and excessive file counts before any upload',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('button',{name:'Upload files',exact:true}).click();await expect(upload(page)).toContainText('Up to 2 files');const input=page.locator('#workspace-upload-files');await input.setInputFiles([{name:'bad.exe',mimeType:'application/octet-stream',buffer:Buffer.from('a')},{name:'bad.pdf',mimeType:'image/png',buffer:Buffer.from('a')}]);await expect(upload(page)).toContainText('extension is not supported');await expect(upload(page)).toContainText('does not match its extension');await expect(upload(page).getByRole('button',{name:'Upload selected files',exact:true})).toBeDisabled();await clickSettledClose(upload(page).getByRole('button',{name:'Close file upload',exact:true}));await page.getByRole('alertdialog',{name:'Leave Files',exact:true}).getByRole('button',{name:'Discard and leave',exact:true}).click();await page.getByRole('button',{name:'Upload files',exact:true}).click();await expect(input).toBeEnabled();await input.setInputFiles([{name:'big.txt',mimeType:'text/plain',buffer:Buffer.from('x'.repeat(11))}]);await expect(upload(page)).toContainText('exceeds the upload size limit');await input.setInputFiles([{name:'a.txt',mimeType:'text/plain',buffer:Buffer.from('a')},{name:'b.txt',mimeType:'text/plain',buffer:Buffer.from('b')}]);await expect(upload(page)).toContainText('at most 2 files');expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(0);
});
test('Files lost upload acknowledgment stays unconfirmed without inferring an ID or exposing automatic retry',async({context,page})=>{
 const wire=await setup(context,page);await choose(page);wire.loseUpload=true;await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page)).toContainText('no file ID was confirmed');await expect(upload(page).getByRole('button',{name:'Upload selected files',exact:true})).toBeDisabled();await expect(upload(page).getByRole('button',{name:/Retry/})).toHaveCount(0);await upload(page).getByRole('button',{name:'Refresh files',exact:true}).click();await expect(page.getByRole('link',{name:'notes.txt',exact:true,includeHidden:true})).toBeVisible();await expect(upload(page)).toContainText('no file ID was confirmed');expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);await page.screenshot({path:'/tmp/standalone-files-upload-uncertain.png',fullPage:true});
});
test('Files checks a known upload ID after failed metadata without replay',async({context,page})=>{
 const wire=await setup(context,page);await choose(page);wire.metadataStatus=503;await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page).getByRole('button',{name:'Check saved state for notes.txt',exact:true})).toBeVisible();wire.metadataStatus=200;await upload(page).getByRole('button',{name:'Check saved state for notes.txt',exact:true}).click();await expect(upload(page)).toHaveCount(0);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
});
test('Files deletion requires confirmation and confirms lost acknowledgment by saved absence without replay',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('link',{name:'saved-notes.txt',exact:true}).click();await chooseDrawerAction(preview(page), 'Delete file');const dialog=page.getByRole('alertdialog',{name:'Delete file',exact:true});await expect(dialog).toContainText('Delete saved-notes.txt? This removes the file from the workspace. You can’t recover it after deletion.');await dialog.getByRole('button',{name:'Keep file',exact:true}).click();await expect(drawerActionTrigger(preview(page))).toBeFocused();expect(wire.calls.filter(c=>c.method==='DELETE')).toHaveLength(0);wire.loseDelete=true;await chooseDrawerAction(preview(page), 'Delete file');await dialog.getByRole('button',{name:'Delete file',exact:true}).click();await expect(preview(page).getByRole('button',{name:'Check deletion state',exact:true})).toBeVisible();await page.screenshot({path:test.info().outputPath('files-delete-uncertain.png'),fullPage:true});await preview(page).getByRole('button',{name:'Check deletion state',exact:true}).click();await expect(page.getByRole('heading',{name:'No files yet.',exact:true})).toBeVisible();expect(wire.calls.filter(c=>c.method==='DELETE')).toHaveLength(1);
});
test('Files keeps queued uploads when declining header Close, Escape or Back',async({context,page})=>{
 await page.setViewportSize({width:2000,height:900});
 const wire=await setup(context,page);await choose(page);
 const dialog=page.getByRole('alertdialog',{name:'Leave Files',exact:true});
 const stay=dialog.getByRole('button',{name:'Stay in Files',exact:true});
 const drawer=upload(page);
 const close=drawer.locator('header').getByRole('button',{name:'Close file upload',exact:true});
 const footerButtons=drawer.locator('footer').getByRole('button');
 await expect(close).toBeVisible();
 await expect(footerButtons).toHaveCount(1);
 await expect(footerButtons.first()).toHaveAccessibleName('Upload selected files');
 await close.press('Enter');
 await stay.click();
 await expect(drawer).toContainText('notes.txt');
 await page.keyboard.press('Escape');
 await stay.click();
 await expect(upload(page)).toContainText('notes.txt');
 await page.goBack();
 await stay.click();
 await expect(upload(page)).toContainText('notes.txt');
 await page.goBack();
 await dialog.getByRole('button',{name:'Discard and leave',exact:true}).click();
 await expect(upload(page)).toHaveCount(0);
 expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(0);
});
test('Files unknown upload permits deliberate synthetic Auth0 sign out after truthful warning without replay',async({context,page})=>{
 const wire=await setup(context,page);await context.route('https://login.example.invalid/v2/logout**',r=>r.fulfill({contentType:'text/html',body:'Signed out of synthetic identity provider'}));await choose(page);wire.loseUpload=true;await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page)).toContainText('no file ID was confirmed');await upload(page).getByRole('button',{name:'Sign out',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Sign out',exact:true});await expect(dialog).toContainText('already sent may still finish');await dialog.getByRole('button',{name:'Stay signed in',exact:true}).click();await expect(upload(page)).toContainText('notes.txt');await upload(page).getByRole('button',{name:'Sign out',exact:true}).click();await dialog.getByRole('button',{name:'Sign out',exact:true}).click();await expect(page).toHaveURL(/login\.example\.invalid\/v2\/logout/);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
});
test('Files identifies an exact local duplicate and uploads its selected source only once',async({context,page})=>{
 const wire=await setup(context,page);await choose(page,[{name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('test')},{name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('test')}]);await expect(upload(page)).toContainText('exact file is already in the queue');await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page)).toContainText('Uploaded');expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
});
test('Files possible catalog duplicates require an affirmative choice without claiming content equality',async({context,page})=>{
 const wire=await setup(context,page);wire.rows.get(initialId)!.original_name='notes.txt';await page.getByRole('button',{name:'Refresh files',exact:true}).click();await expect(page.getByRole('link',{name:'notes.txt',exact:true})).toBeVisible();await choose(page);await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Upload possible duplicates',exact:true});await expect(dialog).toContainText('Their contents may differ');await dialog.getByRole('button',{name:'Review queue',exact:true}).click();expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(0);await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await dialog.getByRole('button',{name:'Upload another copy',exact:true}).click();await expect(upload(page)).toHaveCount(0);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
});
test('Files definite upload rejection keeps the local file for a single explicit retry',async({context,page})=>{
 const wire=await setup(context,page);await choose(page);wire.postStatus=400;await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page)).toContainText('upload was rejected');expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);wire.postStatus=200;await upload(page).getByRole('button',{name:'Retry notes.txt',exact:true}).click();await expect(upload(page)).toHaveCount(0);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(2);
});
test('Files upload owner retirement clears private local files without dispatch',async({context,page})=>{
 const wire=await setup(context,page);await choose(page);wire.owner='other-user';await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();await expect(upload(page)).toContainText('session ended');await expect(upload(page).getByText('notes.txt',{exact:true})).toHaveCount(0);await expect(page.getByRole('link',{name:'saved-notes.txt',exact:true})).toHaveCount(0);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(0);
});
test('Files upload policy failure recovers before accepting any file selection',async({context,page})=>{
 const wire=await setup(context,page);wire.policyStatus=503;await page.getByRole('button',{name:'Upload files',exact:true}).click();await expect(upload(page).getByRole('button',{name:'Retry loading upload limits',exact:true})).toBeVisible();await expect(page.locator('#workspace-upload-files')).toHaveCount(0);wire.policyStatus=200;await upload(page).getByRole('button',{name:'Retry loading upload limits',exact:true}).click();await expect(page.locator('#workspace-upload-files')).toBeEnabled();expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(0);
});
test('Files narrow RTL upload shows indeterminate progress and preserves pending work after declined sign out',async({context,page})=>{
 const wire=await setup(context,page),hold=gate();await choose(page);wire.uploadGate=hold;await page.setViewportSize({width:390,height:760});await page.evaluate(()=>document.documentElement.dir='rtl');await page.emulateMedia({reducedMotion:'reduce'});
 try{await upload(page).getByRole('button',{name:'Upload selected files',exact:true}).click();const progress=upload(page).getByRole('progressbar',{name:'Upload progress for notes.txt',exact:true});await expect(progress).toBeVisible();expect(await progress.getAttribute('value')).toBeNull();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);await page.screenshot({path:'/tmp/standalone-files-upload-narrow-rtl.png',fullPage:true});await upload(page).getByRole('button',{name:'Sign out',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Sign out',exact:true});await expect(dialog).toContainText('already sent may still finish');await dialog.getByRole('button',{name:'Stay signed in',exact:true}).click();await expect(progress).toBeVisible();}finally{hold.release();wire.uploadGate=null;}await expect(upload(page)).toHaveCount(0);expect(wire.calls.filter(c=>c.method==='POST')).toHaveLength(1);
});
test('Files queued uploads receive a native reload warning and remain selected after cancellation',async({context,page})=>{
 await setup(context,page);await choose(page);const warning=page.waitForEvent('dialog').then(async dialog=>{expect(dialog.type()).toBe('beforeunload');await dialog.dismiss();});await Promise.all([warning,page.reload({timeout:2000}).then(()=>{throw Error('Cancelled reload unexpectedly navigated');}).catch(error=>expect(String(error)).toMatch(/ERR_ABORTED|TimeoutError: page.reload/))]);await expect(upload(page)).toContainText('notes.txt');
});
