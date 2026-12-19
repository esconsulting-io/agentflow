import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkFilesRepository,retireSdkFilesSession} from '../src/lib/sdk-workspace-files.ts';
import {sdkApiFixture,authorizedPath} from './fixtures/sdk-agents-api.ts';
import {createWorkspaceFileMutations} from '../src/lib/workspace-file-mutations.ts';
const id='33333333-3333-4333-8333-333333333333';
function fixture(){
 const row={can_delete:true,file_id:id,original_name:'notes.txt',file_type:'.txt',file_size:4,estimated_tokens:1,summary:'Fixture',uploaded_at:'2026-11-19T12:00:00',processing_status:'processing',processing_error_code:null,processing_error:null,content_preview_truncated:false};
 const state={exists:false,similarFiles:0,loseUpload:false,loseDelete:false,owner:'user-a',preflight:200,writeStatus:200,readStatus:200,authHold:null as Promise<void>|null},calls:{url:URL;method:string;body:BodyInit|null|undefined}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(String(input)),method=init?.method??'GET';calls.push({url,method,body:init?.body});
  if(url.pathname.endsWith('/settings'))return Response.json(state.preflight===200?{settings:{},user_id:state.owner,tenant_name:'tenant-a'}:{detail:'Preflight unavailable'},{status:state.preflight});
  if(url.pathname.endsWith('/policy'))return Response.json({max_file_size_bytes:100,max_file_count:2,max_context_tokens_per_file:50000});
  if(method==='POST'){if(state.writeStatus!==200)return Response.json({detail:'Rejected'},{status:state.writeStatus});state.exists=true;if(state.loseUpload)throw Error('Lost upload acknowledgment');return Response.json(row);}
  if(method==='DELETE'){if(state.writeStatus!==200)return Response.json({detail:'Rejected'},{status:state.writeStatus});state.exists=false;if(state.loseDelete)throw Error('Lost delete acknowledgment');return Response.json({message:'Attachment deleted successfully'});}
  if(state.readStatus!==200)return Response.json({detail:'Read unavailable'},{status:state.readStatus});
  if(url.pathname.endsWith('/attachments')){
   const query=url.searchParams.get('query')??'',offset=Number(url.searchParams.get('offset')),limit=Number(url.searchParams.get('limit'));
   const similar=Array.from({length:state.similarFiles},(_,index)=>({...row,file_id:`55555555-5555-4555-8555-${String(index).padStart(12,'0')}`,original_name:`other-${index}-notes.txt`}));
   const attachments=[...similar,...(state.exists?[row]:[])].filter(file=>file.original_name.includes(query));
   return Response.json({attachments:attachments.slice(offset,offset+limit),total_count:attachments.length,
    query_params:{agent_id:'universal',query,file_type:null,file_types:null,size_category:null,limit,offset,conversation_id:null}});
  }
  return state.exists?Response.json({file_id:id,original_name:row.original_name,file_type:row.file_type,file_size:row.file_size,content_type:'text/plain'}):Response.json({detail:'Attachment not found'},{status:404});
 };
 const client=fixtureSession({endpoint:'https://files-mutations.test',strategy:{headers:async()=>{if(state.authHold)await state.authHold;return{Authorization:'Bearer fictitious-upload-owner'};},refresh:async()=>{throw Error('Unexpected refresh');}},extra_headers:{'x-agentflow-tenant':'tenant-a'} });
 const repository=createSdkFilesRepository({client,session:client,context:{provider:sdkApiFixture().scopeProviders[0]!,path:structuredClone(authorizedPath)},fetch:fetcher});return{repository,client,row,state,calls};
}
const signal=()=>new AbortController().signal;
test('Files upload uses canonical policy and multipart SDK upload, then confirms persistence without requiring extracted content',async()=>{
 const f=fixture(),policy=await f.repository.policy(signal());assert.equal(policy.maxFiles,2);assert.equal(policy.maxBytes,100);const file=new File(['test'],'notes.txt',{type:'text/plain'}),saved=await f.repository.upload(file,signal());assert.equal(saved.processing,'processing');assert.equal(saved.id,id);const body=f.calls.find(c=>c.method==='POST')!.body as FormData;assert.equal(body.get('conversation_id'),null);assert.equal((body.get('file') as File).name,'notes.txt');assert.equal(await(body.get('file') as File).text(),'test');assert.equal((await f.repository.inspect(id,signal()))?.id,id);assert(!f.calls.some(c=>c.url.pathname.endsWith('/content')));f.repository.retire();
});
test('Files deletion checks the canonical identity and exposes confirmed absence through metadata reads',async()=>{
 const f=fixture();f.state.exists=true;const before=await f.repository.inspect(id,signal());assert(before);await f.repository.remove(before,signal());assert.equal(await f.repository.inspect(id,signal()),null);assert.equal(f.calls.filter(c=>c.method==='DELETE').length,1);f.repository.retire();
});
test('upload queues enforce policy count, size, extension, MIME and exact local duplicates before dispatch',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['a'],'a.txt'),new File(['b'],'b.txt'),new File(['c'],'c.txt')]);assert.equal(queue.state.items.length,0);assert.match(queue.state.message,/at most 2/);await queue.select([new File(['test'],'a.exe'),new File(['test'],'a.pdf',{type:'image/png'})]);assert(queue.state.items.every(item=>item.phase==='invalid'));assert(!f.calls.some(c=>c.method==='POST'));queue.clear();await queue.select([new File(['x'.repeat(101)],'big.txt')]);assert.equal(queue.state.items[0]?.phase,'invalid');queue.clear();await queue.select([new File(['test'],'notes.txt'),new File(['test'],'notes.txt')]);assert.deepEqual(queue.state.items.map(item=>item.phase),['selected','invalid']);assert.match(queue.state.items[1]!.message,/exact file/);queue.retire();f.repository.retire();
});
test('a queued upload becomes saved only after canonical metadata confirms its returned ID while processing remains distinct',async()=>{
 const f=fixture();let confirmed=0;const queue=createWorkspaceFileMutations(f.repository,()=>{},{saved:()=>confirmed++});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt',{type:'text/plain'})]);await queue.start();assert.equal(queue.state.items[0]?.phase,'saved');assert.equal(queue.state.items[0]?.saved?.processing,'processing');assert.match(queue.state.items[0]!.message,/may still be in progress/);assert.equal(confirmed,1);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);assert(!f.calls.some(c=>c.url.pathname.endsWith('/content')));queue.retire();f.repository.retire();
});
test('an upload without an acknowledged ID stays unconfirmed and cannot start, retry or infer success from another matching file',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt'),new File(['next'],'next.txt')]);f.state.loseUpload=true;await queue.start();assert.deepEqual(queue.state.items.map(item=>item.phase),['uncertain','selected']);assert.equal(queue.state.items[0]?.saved,null);await queue.start();await queue.retry(queue.state.items[0]!.id);await queue.checkUpload(queue.state.items[0]!.id);queue.removeLocal(queue.state.items[0]!.id);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);assert.equal(queue.state.items.length,2);assert.equal(queue.requiresLeaveGuard,true);queue.retire();f.repository.retire();
});
test('a known upload ID can be checked after a failed metadata acknowledgment without replaying the multipart write',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt')]);f.state.readStatus=503;await queue.start();const item=queue.state.items[0]!;assert.equal(item.phase,'uncertain');assert.equal(item.saved?.id,id);f.state.readStatus=200;await queue.checkUpload(item.id);assert.equal(item.phase,'saved');assert.equal(f.calls.filter(c=>c.method==='POST').length,1);queue.retire();f.repository.retire();
});
test('a failed upload preflight is a retained definite rejection and only an explicit retry dispatches it',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt')]);f.state.preflight=503;await queue.start();assert.equal(queue.state.items[0]?.phase,'rejected');assert.equal(f.calls.filter(c=>c.method==='POST').length,0);f.state.preflight=200;await queue.retry(queue.state.items[0]!.id);assert.equal(queue.state.items[0]?.phase,'saved');assert.equal(f.calls.filter(c=>c.method==='POST').length,1);queue.retire();f.repository.retire();
});
test('possible catalog collisions require affirmative upload while differing file contents are not falsely declared identical',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});f.state.exists=true;f.state.similarFiles=25;await queue.loadPolicy();await queue.select([new File(['copy'],'notes.txt')]);assert(f.calls.some(call=>call.url.searchParams.get('offset')==='25'));await queue.start();assert.equal(f.calls.filter(c=>c.method==='POST').length,0);assert.match(queue.state.items[0]!.message,/contents may differ/);await queue.start(true);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);queue.retire();f.repository.retire();
});
test('unknown deletion checks its known ID and cannot repeat merely because the saved file still exists',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});f.state.exists=true;const file=await f.repository.inspect(id,signal());f.state.writeStatus=500;await queue.remove(file!);assert.equal(queue.state.deletion.phase,'uncertain');f.state.writeStatus=200;await queue.checkDeletion();await queue.remove(file!);assert.equal(queue.state.deletion.phase,'uncertain');assert.equal(f.calls.filter(c=>c.method==='DELETE').length,1);queue.retire();f.repository.retire();
});
test('applied deletion with a lost acknowledgment confirms absence without issuing another delete',async()=>{
 const f=fixture();f.state.exists=true;let removed='';const queue=createWorkspaceFileMutations(f.repository,()=>{},{removed:value=>removed=value});const file=await f.repository.inspect(id,signal());f.state.loseDelete=true;await queue.remove(file!);assert.equal(queue.state.deletion.phase,'uncertain');await queue.checkDeletion();assert.equal(queue.state.deletion.phase,'idle');assert.equal(removed,id);assert.equal(f.calls.filter(c=>c.method==='DELETE').length,1);queue.retire();f.repository.retire();
});
test('changed upload ownership clears local private files and cannot dispatch a queued write',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt')]);f.state.owner='other-user';await queue.start();assert.equal(queue.state.retired,true);assert.equal(queue.state.items.length,0);assert.equal(f.calls.filter(c=>c.method==='POST').length,0);f.repository.retire();
});
test('original Files session retirement while upload credentials are pending prevents every later request and clears the queue',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();await queue.select([new File(['test'],'notes.txt')]);let release!:()=>void;f.state.authHold=new Promise<void>(resolve=>release=resolve);const count=f.calls.length,pending=queue.start();retireSdkFilesSession(f.client);release();await pending;assert.equal(queue.state.retired,true);assert.equal(queue.state.items.length,0);assert.equal(f.calls.length,count);f.repository.retire();
});
test('a local file hash finishing after retirement cannot restore private selections',async()=>{
 const f=fixture(),queue=createWorkspaceFileMutations(f.repository,()=>{});await queue.loadPolicy();let release!:()=>void,started!:()=>void;const hold=new Promise<void>(resolve=>release=resolve),reading=new Promise<void>(resolve=>started=resolve),file=new File(['test'],'private-notes.txt');file.arrayBuffer=async()=>{started();await hold;return new TextEncoder().encode('test').buffer;};const pending=queue.select([file]);await reading;queue.retire();release();await pending;assert.equal(queue.state.retired,true);assert.equal(queue.state.items.length,0);f.repository.retire();
});
