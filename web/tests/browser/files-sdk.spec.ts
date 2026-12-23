import { drawerActionTrigger, clickSettledClose } from './drawer-actions';
import {test,expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {zipSync, strToU8} from 'fflate';
import {connect} from './sdk-workspace-fixture';
const fileId='11111111-1111-4111-8111-111111111111';
const row={can_delete:true,file_id:fileId,original_name:'project-notes.md',file_type:'.md',file_size:21,estimated_tokens:5,summary:'Fictitious project notes',uploaded_at:'2026-11-19T12:00:00Z',processing_status:'ready',processing_error_code:null,processing_error:null,content_preview_truncated:false};
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9sAAAAASUVORK5CYII=', 'base64');
function samplePdf(){
 const drawing='0.15 0.36 0.73 rg\n20 80 160 40 re f\n';
 const objects=[
  '<< /Type /Catalog /Pages 2 0 R >>',
  '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
  '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 140] /Contents 4 0 R >>',
  `<< /Length ${drawing.length} >>\nstream\n${drawing}endstream`,
 ];
 let body='%PDF-1.4\n';
 const offsets=objects.map((object,index)=>{
  const offset=body.length;
  body+=`${index+1} 0 obj\n${object}\nendobj\n`;
  return `${String(offset).padStart(10,'0')} 00000 n \n`;
 });
 return Buffer.from(`${body}xref\n0 5\n0000000000 65535 f \n${offsets.join('')}trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n${body.length}\n%%EOF\n`);
}
const docx=Buffer.from(zipSync({
 '[Content_Types].xml':strToU8('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'),
 'word/document.xml':strToU8('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Weekly release checklist</w:t></w:r></w:p></w:body></w:document>'),
}));
const xlsx=Buffer.from(zipSync({
 '[Content_Types].xml':strToU8('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'),
 '_rels/.rels':strToU8('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'),
 'xl/workbook.xml':strToU8('<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Forecast" sheetId="1" r:id="rId1"/></sheets></workbook>'),
 'xl/_rels/workbook.xml.rels':strToU8('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'),
 'xl/worksheets/sheet1.xml':strToU8('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Weekly forecast</t></is></c><c r="B1"><v>42</v></c></row></sheetData></worksheet>'),
}));
const nativeFixtures=[
 {id:'22222222-2222-4222-8222-222222222222',name:'release-banner.PNG',type:'.png',bytes:png},
 {id:'33333333-3333-4333-8333-333333333333',name:'release-brief.pdf',type:'.pdf',bytes:samplePdf()},
 {id:'44444444-4444-4444-8444-444444444444',name:'release-checklist.docx',type:'.docx',bytes:docx},
 {id:'88888888-8888-4888-8888-888888888888',name:'forecast.xlsx',type:'.xlsx',bytes:xlsx},
];
const errors=new WeakMap<Page,{page:string[];demo:string[]}>();
test.use({acceptDownloads:true,viewport:{width:1440,height:1000}});
test.beforeEach(async({page})=>{const found={page:[] as string[],demo:[] as string[]};errors.set(page,found);page.on('pageerror',e=>found.page.push(e.message));page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))found.demo.push(r.url());});await page.addInitScript(()=>{window.__filesErrors=[];window.addEventListener('error',e=>window.__filesErrors!.push(e.message));});});
test.afterEach(async({page})=>{expect(errors.get(page)).toEqual({page:[],demo:[]});expect(await page.evaluate(()=>window.__filesErrors)).toEqual([]);});
declare global{interface Window{__filesErrors?:string[]}}
async function setup(context:BrowserContext,page:Page,prepare?:(wire:{status:number;owner:string;contentStatus:number;downloadStatus:number;rows:typeof row[]})=>void){
 await connect(context,page);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible({timeout:15000});
 const wire={status:200,owner:'sdk-user',contentStatus:200,downloadStatus:200,rows:[{...row}],calls:[] as {path:string;query:URLSearchParams}[]};prepare?.(wire);
 await context.route('**/api/agentflow/api/v1/settings',r=>r.fulfill({json:{settings:{},user_id:wire.owner,tenant_name:'sdk-tenant'}}));
 await context.route('**/api/agentflow/api/v1/attachments**',async route=>{const url=new URL(route.request().url());wire.calls.push({path:url.pathname,query:url.searchParams});if(wire.status!==200){await route.fulfill({status:wire.status,json:{detail:'Fixture read error'}});return;}
  if(url.pathname.endsWith('/attachments')){const query=url.searchParams.get('query')??'',type=url.searchParams.get('file_type'),size=url.searchParams.get('size_category'),offset=Number(url.searchParams.get('offset')??0),limit=Number(url.searchParams.get('limit')??20),matches=wire.rows.filter(r=>r.original_name.includes(query)&&(!type||r.file_type===type)&&(!size||size==='small'));await route.fulfill({json:{attachments:matches.slice(offset,offset+limit),total_count:matches.length,query_params:{agent_id:'universal',conversation_id:null,file_type:type,file_types:null,query:query||null,size_category:size,offset,limit}}});return;}
  const id=url.pathname.split('/')[6],record=wire.rows.find(r=>r.file_id===id);if(!record){await route.fulfill({status:404,json:{detail:'Attachment not found'}});return;}
  const native=nativeFixtures.find(fixture=>fixture.id===id);
  if(url.pathname.endsWith('/content')){const content=native?'Server-generated file description.':record.file_type==='.json'?'{"release":true}':record.file_type==='.pptx'?'December launch slides':'# Project notes\n\nFictitious saved file.';await route.fulfill({status:wire.contentStatus,json:wire.contentStatus===200?{filename:record.original_name,file_path:`attachment/${record.file_id}`,content,size:record.file_size,last_modified:record.uploaded_at,file_type:record.file_type.slice(1),encoding:'utf-8',processing_status:record.processing_status,content_preview_truncated:record.content_preview_truncated}:{detail:'Content read error'}});return;}
  if(url.pathname.endsWith('/download')){await route.fulfill({status:wire.downloadStatus,body:wire.downloadStatus===200?(native?.bytes??'Fictitious file bytes'):'Download unavailable',headers:{'Content-Type':native?'application/octet-stream':'text/markdown'}});return;}
  await route.fulfill({json:{metadata:{...record,conversation_id:null},content:{summary:record.summary,text_preview:'# Project notes',structured:null,full_text_length:38}}});
 });
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();return wire;
}
test('Files distinguishes formats while keeping the filename as the link name',async({context,page},testInfo)=>{
 const formats={png:'image',csv:'spreadsheet',pdf:'document',mp3:'audio',mp4:'video',pptx:'presentation',zip:'archive',json:'code',md:'text',woff:'font',xyz:'file'};
 await setup(context,page,w=>{
  w.rows=Object.keys(formats).map((ext,index)=>({...row,file_id:fileId.slice(0,-2)+String(index).padStart(2,'0'),original_name:'Example.'+ext,file_type:'.'+ext}));
 });
 for(const [ext,family] of Object.entries(formats)){
  const icon=page.getByRole('link',{name:'Example.'+ext,exact:true}).locator('acorn-file-type');
  await expect(icon).toBeVisible();
  await expect(icon.locator('svg')).toHaveAttribute('data-family',family);
 }
 await page.screenshot({path:testInfo.outputPath('file-icons.png')});
});
test('Files loads the actual authorized attachment catalog and opens the selected extracted Markdown',async({context,page},testInfo)=>{
 await setup(context,page);await page.getByRole('link',{name:'project-notes.md',exact:true}).click();const panel=page.locator('acorn-drawer[open] [data-collection-detail="File preview"]');await expect(panel.getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();await expect(panel.getByRole('heading',{name:'project-notes.md',exact:true})).toBeFocused();await expect(panel.getByRole('group',{name:'File content',exact:true})).toBeVisible();await expect(panel.getByRole('group',{name:'File information',exact:true})).toBeVisible();await expect(panel.getByRole('heading',{name:'Details',exact:true})).toBeVisible();await page.screenshot({path:testInfo.outputPath('files-preview.png'),fullPage:true});await clickSettledClose(panel.getByRole('button',{name:'Close file preview',exact:true}));await expect(page.getByRole('link',{name:'project-notes.md',exact:true})).toBeFocused();
});
const panel=(page:Page)=>page.locator('acorn-drawer[open] [data-collection-detail="File preview"]');
async function open(page:Page){await page.getByRole('link',{name:'project-notes.md',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();}
test('Files previews PNG, PDF, Word and Excel originals without waiting for extraction',async({context,page},testInfo)=>{
 const wire=await setup(context,page,w=>{
  for(const file of nativeFixtures)w.rows.push({
   ...row,file_id:file.id,original_name:file.name,file_type:file.type,file_size:file.bytes.length,
   processing_status:file.type==='.png'?'unavailable':file.type==='.pdf'?'processing':'ready',content_preview_truncated:true,
  });
  w.rows.find(file=>file.file_id===nativeFixtures[1]!.id)!.processing_status='processing';
 });
 for(const file of nativeFixtures){
  await page.getByRole('link',{name:file.name,exact:true}).click();
  const viewer=panel(page).locator('acorn-file-preview');
  if(file.type==='.png'){
   const image=viewer.getByRole('img',{name:file.name,exact:true});
   await expect(image).toBeVisible();
   expect(await image.evaluate((element:HTMLImageElement)=>element.naturalWidth)).toBeGreaterThan(0);
   await expect(viewer.getByRole('status')).toHaveCount(0);
   await expect(viewer).not.toContainText('Image preview ready.');
  }else if(file.type==='.pdf'){
   await expect(viewer.locator('canvas')).toBeVisible();
   await expect(viewer.getByText('Page 1 of 1',{exact:true})).toBeVisible();
   await expect(viewer).not.toContainText('Page 1 of 1 ready.');
  }else if(file.type==='.xlsx'){
   await expect(viewer.locator('acorn-workbook-reader').getByText('Weekly forecast',{exact:true}).filter({visible:true}).first()).toBeVisible();
  }else{
   await expect(viewer.locator('acorn-document-reader').getByText('Weekly release checklist',{exact:true})).toBeVisible();
  }
  await expect(panel(page)).not.toContainText('Server-generated file description.');
  await expect(panel(page)).not.toContainText('preview is truncated');
  await expect(panel(page).getByRole('heading',{name:'Details',exact:true})).toBeVisible();
  await page.screenshot({path:testInfo.outputPath(`files-preview-${file.type.slice(1)}.png`)});
  await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));
  expect(wire.calls.filter(call=>call.path.endsWith(`${file.id}/download`))).toHaveLength(1);
 }
 expect(wire.calls.some(call=>call.path.endsWith('/content'))).toBe(false);
});
test('Files retries a failed original preview without asking for extracted text',async({context,page})=>{
 const file=nativeFixtures[0]!;
 const wire=await setup(context,page,w=>{
  w.downloadStatus=503;
  w.rows.push({...row,file_id:file.id,original_name:file.name,file_type:file.type,file_size:file.bytes.length});
 });
 await page.getByRole('link',{name:file.name,exact:true}).click();
 const viewer=panel(page).locator('acorn-file-preview');
 await expect(viewer.getByRole('button',{name:'Try again',exact:true})).toBeVisible();
 wire.downloadStatus=200;
 await viewer.getByRole('button',{name:'Try again',exact:true}).click();
 await expect(viewer.getByRole('img',{name:file.name,exact:true})).toBeVisible();
 expect(wire.calls.some(call=>call.path.endsWith('/content'))).toBe(false);
});
test('Files keeps the content viewer for rendered Markdown and source code',async({context,page})=>{
 const codeName='release-config.json';
 const markdownWithoutExtension='release-notes';
 const unsupportedName='release-deck.pptx';
 const oversizeName='release-data.xlsx';
 const wire=await setup(context,page,w=>w.rows.push(
  {...row,file_id:'55555555-5555-4555-8555-555555555555',original_name:codeName,file_type:'.json'},
  {...row,file_id:'99999999-9999-4999-8999-999999999999',original_name:markdownWithoutExtension,file_type:'text/markdown; charset=utf-8'},
  {...row,file_id:'66666666-6666-4666-8666-666666666666',original_name:unsupportedName,file_type:'.pptx'},
  {...row,file_id:'77777777-7777-4777-8777-777777777777',original_name:oversizeName,file_type:'.xlsx',file_size:9*1024*1024},
 ));
 await open(page);
 let viewer=panel(page).locator('acorn-content-preview');
 await viewer.getByRole('radio',{name:'Source',exact:true}).focus();
 await page.keyboard.press('Space');
 await expect(viewer.locator('acorn-code-viewer')).toContainText('# Project notes');
 await expect(viewer.getByRole('heading',{name:'Project notes',exact:true})).toBeHidden();
 await page.keyboard.press('ArrowLeft');
 await expect(viewer.getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));
 await page.getByRole('link',{name:codeName,exact:true}).click();
 viewer=panel(page).locator('acorn-content-preview');
 await expect(viewer.locator('acorn-code-viewer')).toHaveAttribute('language','json');
 await expect(viewer.locator('acorn-code-viewer')).toContainText('{"release":true}');
 await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));
 await page.getByRole('link',{name:markdownWithoutExtension,exact:true}).click();
 await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));
 await page.getByRole('link',{name:unsupportedName,exact:true}).click();
 await expect(panel(page).locator('acorn-content-preview').getByText('Extracted content',{exact:true})).toBeVisible();
 await expect(panel(page).locator('acorn-code-viewer')).toContainText('December launch slides');
 await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));
 await page.getByRole('link',{name:oversizeName,exact:true}).click();
 await expect(panel(page).locator('acorn-file-preview')).toContainText('Export the original file to open it.');
 await expect(panel(page).getByRole('button',{name:'Export original file',exact:true})).toBeEnabled();
 expect(wire.calls.some(call=>call.path.endsWith('/download'))).toBe(false);
});
test('Files downloads the original bytes under the verified selected filename',async({context,page})=>{
 const wire=await setup(context,page);await open(page);const result=page.waitForEvent('download');await panel(page).getByRole('button',{name:'Export original file',exact:true}).click();const download=await result;expect(download.suggestedFilename()).toBe('project-notes.md');const stream=await download.createReadStream();const chunks:Buffer[]=[];for await(const chunk of stream!)chunks.push(chunk);expect(Buffer.concat(chunks).toString()).toBe('Fictitious file bytes');await expect(panel(page)).toContainText('Download started.');expect(wire.calls.filter(c=>c.path.endsWith('/download'))).toHaveLength(1);
});
test('Files download failures remain retryable reads without an empty browser download',async({context,page})=>{
 const wire=await setup(context,page);await open(page);wire.downloadStatus=503;const downloads:string[]=[];page.on('download',d=>downloads.push(d.suggestedFilename()));await panel(page).getByRole('button',{name:'Export original file',exact:true}).click();await expect(panel(page)).toContainText('Couldn’t download this file.');expect(downloads).toEqual([]);wire.downloadStatus=200;const next=page.waitForEvent('download');await panel(page).getByRole('button',{name:'Export original file',exact:true}).click();expect((await next).suggestedFilename()).toBe('project-notes.md');
});
test('Files uses native column filters and pages through the server results',async({context,page},testInfo)=>{
 const wire=await setup(context,page,w=>{for(let i=2;i<=26;i++)w.rows.push({...row,file_id:`${String(i).padStart(8,'0')}-1111-4111-8111-111111111111`,original_name:`notes-${i}.md`});});
 const pager=page.getByRole('navigation',{name:'Files pages',exact:true});
 const table=page.getByRole('table',{name:'Workspace files',exact:true});
 const collection=page.locator('acorn-collection').filter({has:table});
 const search=collection.getByRole('searchbox',{name:'Search files',exact:true});
 const filters=collection.getByRole('group',{name:'Filter files',exact:true});
 const links=table.getByRole('link');
 const pageButton=(number:number)=>pager.getByRole('button',{name:`Page ${number}`,exact:true});
 await expect(links).toHaveCount(25);
 const viewTitle=page.getByRole('heading',{name:'Files',level:2,exact:true});
 const catalogTitle=page.getByRole('heading',{name:'Files',level:1,exact:true});
 await expect(viewTitle).toBeVisible();
 await expect(pageButton(1)).toHaveAttribute('aria-current','page');
 await expect(page.getByText(/^\d+ of \d+ files$/)).toHaveCount(0);
 await page.evaluate(() => document.fonts.ready);
 const viewBox=(await page.locator('acorn-surface-header').filter({has:viewTitle}).boundingBox())!;
 expect(viewBox.y+viewBox.height).toBeLessThanOrEqual((await catalogTitle.boundingBox())!.y);
 const searchBox=(await search.boundingBox())!;
 const filterBox=(await filters.getByRole('button',{name:'Type',exact:true}).boundingBox())!;
 const tableBox=(await table.boundingBox())!;
 expect(filterBox.y).toBeGreaterThanOrEqual(searchBox.y+searchBox.height);
 expect(filterBox.y+filterBox.height).toBeLessThanOrEqual(tableBox.y);
 const columns=table.getByRole('columnheader');
 await expect(columns).toHaveText(['File','Type','Size']);
 const widths = () => columns.evaluateAll(headers => headers.map(header => Math.round(header.getBoundingClientRect().width)));
 const initialWidths = await widths();
 const lastFile=table.getByRole('link',{name:'notes-26.md',exact:true});
 await expect(lastFile).toHaveCount(0);
 await page.screenshot({path:testInfo.outputPath('multipage-files.png')});
 await pageButton(2).click();
 await expect(links).toHaveCount(1);
 await expect(lastFile).toBeVisible();
 await expect(pageButton(2)).toHaveAttribute('aria-current','page');
 expect(wire.calls.filter(c=>c.path.endsWith('/attachments'))[1]!.query.get('offset')).toBe('25');
 await lastFile.click();
 await expect(panel(page).getByRole('heading',{name:'notes-26.md',exact:true})).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(lastFile).toBeFocused();
 await expect(pageButton(2)).toHaveAttribute('aria-current','page');
 await pageButton(1).click();
 await expect(links).toHaveCount(25);
 await pageButton(2).click();
 await expect(lastFile).toBeVisible();
 await search.fill('project-notes');
 await expect(links).toHaveCount(1);
 await expect(links.first()).toHaveAccessibleName('project-notes.md');
 await expect(pager).toBeHidden();
 await expect(page.getByText(/^\d+ of \d+ files$/)).toHaveCount(0);
 expect(new URL(page.url()).searchParams.has('filePage')).toBe(false);
 expect(await widths()).toEqual(initialWidths);
 await filters.getByRole('button',{name:'Size',exact:true}).click();
 await page.getByRole('option',{name:'Small',exact:true}).click();
 await expect.poll(()=>wire.calls.filter(c=>c.path.endsWith('/attachments')).at(-1)?.query.get('size_category')).toBe('small');
 await filters.getByRole('button',{name:'Type',exact:true}).click();
 await page.getByRole('option',{name:'.pdf',exact:true}).click();
 await expect(page.getByRole('heading',{name:'No matching files.',exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Clear filters',exact:true}).click();
 await expect(search).toHaveValue('');
 await expect(search).toBeFocused();
 await expect(links).toHaveCount(25);
 await expect(pageButton(1)).toHaveAttribute('aria-current','page');
 const reset=wire.calls.filter(c=>c.path.endsWith('/attachments')).at(-1)?.query;
 expect(reset?.has('query')).toBe(false);
 expect(reset?.has('file_type')).toBe(false);
 expect(reset?.has('size_category')).toBe(false);

 await pageButton(2).click();
 await expect(lastFile).toBeVisible();
 const removed=wire.rows.pop()!;
 await page.reload();
 await expect(links).toHaveCount(25);
 await expect(pager).toBeHidden();
 expect(new URL(page.url()).searchParams.has('filePage')).toBe(false);

 wire.rows.push(removed);
 const searchLink=new URL(page.url());
 searchLink.searchParams.set('fileQuery',' notes ');
 await page.goto(searchLink.href);
 await expect(search).toHaveValue('notes');
 await pageButton(2).click();
 await expect(lastFile).toBeVisible();
});
test('Files list and content failures recover explicitly without demo fallback',async({context,page},testInfo)=>{
 const wire=await setup(context,page,w=>w.status=503);await expect(page.getByRole('button',{name:'Retry loading files',exact:true})).toBeVisible();wire.status=200;await page.getByRole('button',{name:'Retry loading files',exact:true}).click();await expect(page.getByRole('link',{name:'project-notes.md',exact:true})).toBeVisible();wire.contentStatus=503;await page.getByRole('link',{name:'project-notes.md',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Retry preview',exact:true})).toBeVisible();await page.screenshot({path:testInfo.outputPath('files-error.png'),fullPage:true});wire.contentStatus=200;await panel(page).getByRole('button',{name:'Retry preview',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();
});
test('Files distinguishes empty catalog, processing and truncated extracted content',async({context,page},testInfo)=>{
 const wire=await setup(context,page,w=>w.rows=[]);await expect(page.getByRole('heading',{name:'No files yet.',exact:true})).toBeVisible();wire.rows.push({...row,processing_status:'processing'});await page.reload();const files=page.getByRole('table',{name:'Workspace files',exact:true});await expect(files.getByRole('row').filter({has:page.getByRole('link',{name:'project-notes.md',exact:true})}).getByText('Processing',{exact:true})).toBeVisible();await page.getByRole('link',{name:'project-notes.md',exact:true}).click();await expect(panel(page)).toContainText('still processing');expect(wire.calls.some(c=>c.path.endsWith('/content'))).toBe(false);await expect(panel(page).getByRole('heading',{name:'Details',exact:true})).toBeVisible();await expect(panel(page).getByRole('button',{name:/refresh/i})).toHaveCount(0);wire.rows[0]!.processing_status='ready';wire.rows[0]!.content_preview_truncated=true;await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));await page.getByRole('link',{name:'project-notes.md',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toBeVisible();await expect(files.getByRole('row').filter({has:page.getByRole('link',{name:'project-notes.md',exact:true})}).getByText('Ready',{exact:true})).toHaveCount(0);await expect(panel(page)).toContainText('preview is truncated');await page.screenshot({path:testInfo.outputPath('files-truncated.png'),fullPage:true});
});
test('Files original owner changes clear the preview and catalog before any download',async({context,page})=>{
 const wire=await setup(context,page);await open(page);wire.owner='other-user';await panel(page).getByRole('button',{name:'Export original file',exact:true}).click();await expect(panel(page)).toContainText('session ended');await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toHaveCount(0);await expect(page.getByRole('link',{name:'project-notes.md',exact:true})).toHaveCount(0);expect(wire.calls.filter(c=>c.path.endsWith('/download'))).toHaveLength(0);
});
test('Files saved file-ID deep links restore after authenticated reload and Back closes the preview',async({context,page})=>{
 await setup(context,page);await open(page);await expect(page).toHaveURL(new RegExp(`fileId=${fileId}`));await page.reload();await expect(panel(page).getByRole('heading',{name:'Project notes',exact:true})).toBeVisible({timeout:15000});await clickSettledClose(panel(page).getByRole('button',{name:'Close file preview',exact:true}));await open(page);await page.goBack();await expect(panel(page)).toHaveCount(0);
});
test('Files narrow RTL preview keeps keyboard actions in the drawer and returns focus',async({context,page},testInfo)=>{
 await setup(context,page);
 await open(page);
 await page.setViewportSize({width:390,height:760});
 await page.evaluate(()=>document.documentElement.dir='rtl');
 await page.emulateMedia({reducedMotion:'reduce'});
 const drawer=panel(page),close=drawer.getByRole('button',{name:'Close file preview',exact:true});
 const menu=drawerActionTrigger(drawer);
 await menu.press('Enter');
 await expect(drawer.getByRole('menuitem',{name:'Delete file',exact:true})).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(menu).toBeFocused();
 await page.keyboard.press('Shift+Tab');
 await expect(drawer.getByRole('button',{name:'Export original file',exact:true})).toBeFocused();
 await page.screenshot({path:testInfo.outputPath('files-narrow-rtl.png'),fullPage:true});
 await expect(drawer.getByRole('button',{name:/refresh/i})).toHaveCount(0);
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
 await close.click();
 await expect(page.getByRole('link',{name:'project-notes.md',exact:true})).toBeFocused();
});
