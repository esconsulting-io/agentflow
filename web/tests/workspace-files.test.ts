import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkFilesRepository,retireSdkFilesSession} from '../src/lib/sdk-workspace-files.ts';
import {FilesSessionChangedError} from '../src/lib/workspace-files.ts';
import {sdkApiFixture,authorizedPath} from './fixtures/sdk-agents-api.ts';
const id='11111111-1111-4111-8111-111111111111',other='22222222-2222-4222-8222-222222222222';
const query={query:'notes',type:'.md',size:'small' as const,offset:0};
function gate(){let release!:()=>void;const promise=new Promise<void>(r=>release=r);return{promise,release};}
function fixture(){
 const row:Record<string,unknown>={can_delete:true,file_id:id,original_name:'notes.md',file_type:'.md',file_size:4,estimated_tokens:1,summary:'Fixture',uploaded_at:'2026-11-19T12:00:00',processing_status:'ready',processing_error_code:null,processing_error:null,content_preview_truncated:false};
 const state={owner:'user-a',status:200,path:`attachment/${id}`,bytes:'test',total:1,detailId:id,authGate:null as ReturnType<typeof gate>|null,readGate:null as ReturnType<typeof gate>|null};
 const calls:{url:URL;headers:Headers;method:string}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(String(input));calls.push({url,headers:new Headers(init?.headers),method:init?.method??'GET'});
  if(url.pathname.endsWith('/settings'))return Response.json({settings:{},user_id:state.owner,tenant_name:'tenant-a'});
  if(state.status!==200)return Response.json({detail:'Fixture error'},{status:state.status});
  if(url.pathname.endsWith('/attachments'))return Response.json({attachments:[row],total_count:state.total,query_params:{agent_id:'universal',query:url.searchParams.get('query'),file_type:url.searchParams.get('file_type'),file_types:null,size_category:url.searchParams.get('size_category'),limit:25,offset:0,conversation_id:null}});
  if(url.pathname.endsWith('/content')){if(state.readGate)await state.readGate.promise;return Response.json({filename:row.original_name,file_path:state.path,content:'test',size:row.file_size,last_modified:row.uploaded_at,file_type:'md',encoding:'utf-8',processing_status:row.processing_status,content_preview_truncated:row.content_preview_truncated});}
  if(url.pathname.endsWith('/download'))return new Response(state.bytes);
  return Response.json({metadata:{...row,file_id:state.detailId,conversation_id:null},content:{summary:'Fixture',text_preview:'test',structured:null,full_text_length:4}});
 };
 const client=fixtureSession({endpoint:'https://files.test',strategy:{headers:async()=>{if(state.authGate)await state.authGate.promise;return{Authorization:'Bearer fictitious-files-owner'};},refresh:async()=>{throw Error('Unexpected auth refresh');}},extra_headers:{'x-agentflow-tenant':'tenant-a','X-AgentFlow-Scope-Id':'ambient-wrong-scope'} });
 const repository=createSdkFilesRepository({client,session:client,context:{provider:sdkApiFixture().scopeProviders[0]!,path:structuredClone(authorizedPath)},fetch:fetcher});return{row,state,calls,client,repository};
}
const signal=()=>new AbortController().signal;
test('Files omits cleared optional filters from the Core SDK request',async()=>{
 const f=fixture();await f.repository.list({...query,query:'',type:'',size:''},signal());
 const request=f.calls.find(call=>call.url.pathname.endsWith('/attachments'))!;
 for(const name of ['query','file_type','size_category'])assert.equal(request.url.searchParams.has(name),false,name);
 assert.equal(request.url.searchParams.get('offset'),'0');assert.equal(request.url.searchParams.get('limit'),'25');
 f.repository.retire();
});
test('Files uses real SDK filters, selected partition and verified identity for extracted content and original bytes',async()=>{
 const f=fixture(),page=await f.repository.list(query,signal());assert.equal(page.total,1);assert.equal(page.files[0]?.name,'notes.md');const request=f.calls.find(c=>c.url.pathname.endsWith('/attachments'))!;assert.equal(request.url.searchParams.get('query'),'notes');assert.equal(request.url.searchParams.get('file_type'),'.md');assert.equal(request.url.searchParams.get('size_category'),'small');assert.equal(request.url.searchParams.get('limit'),'25');assert(f.calls.every(c=>c.headers.get('x-agentflow-scope-id')===authorizedPath.scope.scope_id&&c.headers.get('x-agentflow-tenant')==='tenant-a'));
 const detail=await f.repository.read(id,signal());assert.equal(detail?.text,'test');assert.equal(new TextDecoder().decode(await f.repository.download(detail!.file,signal())),'test');assert(f.calls.every(c=>c.method==='GET'));f.repository.retire();
});
test('Files rejects conflicting legacy identity aliases instead of displaying a different SDK-selected file ID',async()=>{const f=fixture();f.row.id=other;await assert.rejects(f.repository.list(query,signal()));f.repository.retire();});
test('Files cannot manufacture Ready from a missing processing state or a false total',async()=>{const f=fixture();delete f.row.processing_status;await assert.rejects(f.repository.list(query,signal()));f.row.processing_status='ready';f.state.total=0;await assert.rejects(f.repository.list(query,signal()));f.repository.retire();});
test('Files preserves processing and truncation facts and does not fetch extracted content while processing',async()=>{const f=fixture();f.row.processing_status='processing';f.row.content_preview_truncated=true;const detail=await f.repository.read(id,signal());assert.equal(detail?.file.processing,'processing');assert.equal(detail?.file.truncated,true);assert.equal(detail?.text,null);assert(!f.calls.some(c=>c.url.pathname.endsWith('/content')));f.repository.retire();});
test('Files skips generated descriptions for original previews and export-only files',async()=>{
 for(const [name,type] of [['release-banner.PNG','.png'],['brief.pdf','.pdf'],['checklist.docx','.docx'],['forecast.xlsx','.xlsx']]){
  const f=fixture();f.row.original_name=name;f.row.file_type=type;
  const detail=await f.repository.read(id,signal());
  assert.equal(detail?.text,null,`${name} should not use extracted text`);
  assert(!f.calls.some(c=>c.url.pathname.endsWith('/content')));
  assert.equal(new TextDecoder().decode(await f.repository.download(detail!.file,signal())),'test');
  f.repository.retire();
 }
});
test('Files keeps extracted text for older CSV metadata and formats without a native renderer',async()=>{
 for(const [name,type] of [['forecast.csv','application/vnd.ms-excel'],['release.mp4','.mp4'],['deck.pptx','.pptx']]){
  const f=fixture();f.row.original_name=name;f.row.file_type=type;
  assert.equal((await f.repository.read(id,signal()))?.text,'test',name);
  assert(f.calls.some(c=>c.url.pathname.endsWith('/content')));
  f.repository.retire();
 }
});
test('Files checks that the saved file type still matches before retrieving original bytes',async()=>{
 const f=fixture();f.row.original_name='release-banner.png';f.row.file_type='.png';
 const detail=await f.repository.read(id,signal());
 f.row.file_type='.pdf';
 await assert.rejects(f.repository.download(detail!.file,signal()),/selected file changed/);
 assert(!f.calls.some(c=>c.url.pathname.endsWith('/download')));
 f.repository.retire();
});
test('changed Files ownership retires the private repository before any original-byte request',async()=>{const f=fixture();const detail=await f.repository.read(id,signal());f.state.owner='other-user';await assert.rejects(f.repository.download(detail!.file,signal()),FilesSessionChangedError);assert(!f.calls.some(c=>c.url.pathname.endsWith('/download')));await assert.rejects(f.repository.list(query,signal()),FilesSessionChangedError);});
test('Files authentication failures remain session retirement after the SDK wraps the fetch error',async()=>{const f=fixture();f.state.status=401;await assert.rejects(f.repository.list(query,signal()),FilesSessionChangedError);});
test('retiring the original Files session while credentials are pending prevents every later request',async()=>{const f=fixture();await f.repository.list(query,signal());const hold=gate();f.state.authGate=hold;const count=f.calls.length,pending=f.repository.read(id,signal());retireSdkFilesSession(f.client);hold.release();await assert.rejects(pending,FilesSessionChangedError);assert.equal(f.calls.length,count);});
test('Files rejects a different preview identity and does not download mismatched metadata',async()=>{const f=fixture();f.state.path=`attachment/${other}`;await assert.rejects(f.repository.read(id,signal()));f.state.path=`attachment/${id}`;const detail=await f.repository.read(id,signal());f.state.detailId=other;await assert.rejects(f.repository.download(detail!.file,signal()));assert(!f.calls.some(c=>c.url.pathname.endsWith('/download')));f.repository.retire();});
test('a retired Files repository cannot publish content returned by a fetch that ignores cancellation',async()=>{const f=fixture(),hold=gate();f.state.readGate=hold;const pending=f.repository.read(id,signal());while(!f.calls.some(c=>c.url.pathname.endsWith('/content')))await new Promise<void>(resolve=>setImmediate(resolve));f.repository.retire();hold.release();await assert.rejects(pending,FilesSessionChangedError);});
test('Files rejects downloaded bytes whose size does not match the verified selected record',async()=>{const f=fixture(),detail=await f.repository.read(id,signal());f.state.bytes='different original';await assert.rejects(f.repository.download(detail!.file,signal()),/size did not match/);f.repository.retire();});
