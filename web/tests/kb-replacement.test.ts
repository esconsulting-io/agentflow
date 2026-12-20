import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkKbReplacementRepository} from '../src/lib/sdk-kb-replacement.ts';
import {KbReplacementWriteError} from '../src/lib/kb-replacement.ts';
import {KbAvailabilitySessionError} from '../src/lib/kb-availability.ts';
import {kbReplacementWire} from './fixtures/kb-replacement.ts';
import {kbCatalogWire} from './fixtures/knowledge-base-catalog.ts';
import type {KnowledgeBaseSourceResponse} from '@es-agentflow/sdk';
const signal=()=>new AbortController().signal;
function gate(){let release!:()=>void,enter!:()=>void;return{waiting:new Promise<void>(r=>release=r),entered:new Promise<void>(r=>enter=r),enter:()=>enter(),release:()=>release()};}
function fixture(){
 const metadata=kbCatalogWire();(metadata as {vector_db_type:string|null}).vector_db_type='pgvector';metadata.file_count=1;metadata.document_count=1;metadata.chunk_count=2;const wire=kbReplacementWire(),scope={provider_id:'standalone',scope:{...metadata.owner_scope},path:[{...metadata.owner_scope}],resolved:true,segments:[]};
 const state={metadata,wire,actor:'fictitious-user',role:'member',postStatus:202,lost:false,complete:false,readbackFail:false,inventoryStatus:200,inventoryMode:'normal',posted:false,hold:null as ReturnType<typeof gate>|null,calls:[] as {path:string;method:string;headers:Headers;form:FormData|null}[]};
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(String(input)),path=url.pathname,method=init?.method??'GET',headers=new Headers(init?.headers),form=init?.body instanceof FormData?init.body:null;state.calls.push({path,method,headers,form});
  if(path.endsWith('/settings'))return Response.json({settings:{},user_id:state.actor,tenant_name:'fictitious-tenant'});
  if(path.endsWith('/api/v1/tenants'))return Response.json({detail:"Not Found"},{status:404});
  if(path.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'fictitious-tenant',role:state.role}]);
  if(path.endsWith('/knowledge-bases/'+metadata.id))return Response.json(state.metadata);
  if(path.endsWith('/sources')){if(state.inventoryStatus!==200)return Response.json({detail:{code:'source_inventory_untracked',message:'Fictitious untracked originals'}},{status:state.inventoryStatus});if(state.inventoryMode!=='normal'){const after=url.searchParams.has('after'),first=state.wire.inventory.sources[0]!,second={...first,document_id:'99999999-9999-4999-8999-999999999999',original_filename:'Other original.txt'};return Response.json({...state.wire.inventory,sources:[after&&state.inventoryMode!=='repeat'?second:first],total_count:after&&state.inventoryMode==='changed-total'?3:2,has_more:!after||state.inventoryMode==='repeat',next_cursor:!after||state.inventoryMode==='repeat'?first.document_id:null});}return Response.json(state.posted&&state.complete?state.wire.published:state.wire.inventory);}
  if(path.endsWith('/documents')){if(method!=='POST'||!form)throw Error('Expected supported multipart upload');if(state.postStatus!==202)return Response.json({detail:{code:'source_upload_conflict',message:'Fictitious changed generation'}},{status:state.postStatus});const files=form.getAll('files');assert.equal(files.length,1);const file=files[0];assert(file instanceof File);state.wire.published.sources[0]!.original_filename=file.name;state.wire.published.sources[0]!.size_bytes=file.size;state.posted=true;if(state.hold){state.hold.enter();await state.hold.waiting;}if(state.lost)throw Error('Fictitious lost replacement acknowledgment');return Response.json(state.wire.receipt,{status:202});}
  if(path.endsWith('/batches/'+wire.receipt.job_id)){if(state.readbackFail)return Response.json({detail:'Fictitious batch read unavailable'},{status:503});return Response.json({...state.wire.batch,status:state.complete?'completed':'queued'});}
  if(path.endsWith('/output'))return Response.json(state.wire.output);throw Error('Unexpected fictitious source endpoint '+path);
 };
 const client=fixtureSession({endpoint:'https://replacement.invalid',extra_headers:{'x-agentflow-tenant':'fictitious-tenant'},strategy:{headers:async()=>({Authorization:'Bearer fictitious-replacement'}),refresh:async()=>{throw Error('Unexpected auth refresh');}}});
 const repository=createSdkKbReplacementRepository({client,session:client,providerId:'standalone',scope,fetch:fetcher});const file=new File(['Fictitious replacement bytes'],'Fictitious replacement.txt',{type:'text/plain'});return{state,repository,file,writes:()=>state.calls.filter(call=>call.method==='POST')};
}
test('KB replacement uses Core edit authority for a member and sends one supported exact-generation multipart request',async()=>{
 const f=fixture(),before=await f.repository.read(f.state.metadata.id,signal());assert.equal(before.canReplace,true);assert.equal(before.detail.canChange,false);const result=await f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal());assert.equal(result.verification.phase,'pending');assert.equal(f.writes().length,1);const call=f.writes()[0]!;assert.deepEqual(JSON.parse(String(call.form!.get('replacement'))),f.state.wire.replacement);assert.equal(call.headers.get('x-agentflow-tenant'),'fictitious-tenant');assert.equal(call.headers.get('X-AgentFlow-Scope-Id'),f.state.metadata.owner_scope.scope_id);assert.equal(f.state.calls.some(call=>call.method==='DELETE'),false);f.repository.retire();
});

test('KB replacement reads every exact source page before allowing replacement',async()=>{
 const f=fixture();f.state.inventoryMode='two-page';f.state.metadata.file_count=2;f.state.metadata.document_count=2;f.state.metadata.chunk_count=4;const before=await f.repository.read(f.state.metadata.id,signal());assert.equal(before.canReplace,true);assert.equal(before.inventory?.sources.length,2);assert.equal(f.state.calls.filter(call=>call.path.endsWith('/sources')).length,2);assert.equal(f.writes().length,0);f.repository.retire();
});
test('KB replacement repeated or changing source pages never become a complete editable inventory',async()=>{
 for(const mode of ['repeat','changed-total']){const f=fixture();f.state.inventoryMode=mode;await assert.rejects(f.repository.read(f.state.metadata.id,signal()));assert.equal(f.state.calls.filter(call=>call.path.endsWith('/sources')).length,2);assert.equal(f.writes().length,0);f.repository.retire();}
});
test('KB replacement independently verifies the owned batch checkpoint and published replacement source',async()=>{
 const f=fixture();f.state.complete=true;const before=await f.repository.read(f.state.metadata.id,signal()),result=await f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal());assert.equal(result.verification.phase,'completed');assert.equal(result.readbackError,null);assert.equal(f.writes().length,1);f.repository.retire();
});
test('KB replacement refuses a new original generation before upload and preserves definite server conflict',async()=>{
 for(const kind of ['preflight','server']){const f=fixture(),before=await f.repository.read(f.state.metadata.id,signal());if(kind==='preflight')f.state.wire.inventory.sources[0]!.generation='88888888-8888-4888-8888-888888888888';else f.state.postStatus=409;await assert.rejects(f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal()),error=>error instanceof KbReplacementWriteError&&error.kind==='conflict');assert.equal(f.writes().length,kind==='preflight'?0:1);assert.equal(f.state.calls.some(call=>call.method==='DELETE'),false);f.repository.retire();}
});
test('KB replacement keeps lost acknowledgment distinct from accepted failed readback and never repeats bytes',async()=>{
 for(const kind of ['lost','readback']){const f=fixture(),before=await f.repository.read(f.state.metadata.id,signal());if(kind==='lost'){f.state.lost=true;await assert.rejects(f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal()),error=>error instanceof KbReplacementWriteError&&error.kind==='uncertain');}else{f.state.readbackFail=true;const result=await f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal());assert.equal(result.verification.phase,'unverified');assert(result.readbackError);f.state.readbackFail=false;assert.equal((await f.repository.check(result.receipt,signal())).phase,'pending');}assert.equal(f.writes().length,1);f.repository.retire();}
});
test('KB replacement untracked originals and lost edit authority do not manufacture an empty editable inventory',async()=>{
 for(const kind of ['untracked','read-only']){const f=fixture();if(kind==='untracked')f.state.inventoryStatus=409;else f.state.metadata.editable=false;const before=await f.repository.read(f.state.metadata.id,signal());assert.equal(before.canReplace,false);assert(before.reason);if(kind==='untracked')assert.equal(before.inventory,null);await assert.rejects(f.repository.replace(before,f.state.wire.inventory.sources[0]! as KnowledgeBaseSourceResponse,f.file,signal()),KbReplacementWriteError);assert.equal(f.writes().length,0);f.repository.retire();}
});
test('KB replacement actor changes retire private operations before upload',async()=>{
 const f=fixture(),before=await f.repository.read(f.state.metadata.id,signal());f.state.actor='replacement-user';await assert.rejects(f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal()),KbAvailabilitySessionError);assert.equal(f.writes().length,0);f.repository.retire();
});
test('KB replacement a detached context finishes its already confirmed original-scope request and fences new calls',async()=>{
 const f=fixture(),before=await f.repository.read(f.state.metadata.id,signal()),held=gate();f.state.hold=held;const replacing=f.repository.replace(before,before.inventory!.sources[0]!,f.file,signal());await held.entered;try{f.repository.detach();await assert.rejects(f.repository.read(before.detail.id,signal()),KbAvailabilitySessionError);}finally{held.release();}const result=await replacing;assert.equal(result.verification.phase,'pending');assert.equal(f.writes().length,1);await assert.rejects(f.repository.check(result.receipt,signal()),KbAvailabilitySessionError);
});
