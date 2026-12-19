import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {MemoryCatalogSessionError,type SavedMemory} from '../src/lib/memory-catalog.ts';
import {createMemoryCreation,MemoryCreationError,memoryCreationValidation} from '../src/lib/memory-creation.ts';
import {createSdkMemoryCatalogRepository,retireSdkMemoryCatalogSession} from '../src/lib/sdk-memory-catalog.ts';
import {sdkApiFixture,authorizedPath} from './fixtures/sdk-agents-api.ts';
const signal=()=>new AbortController().signal;
function deferred(){let release!:()=>void;const promise=new Promise<void>(resolve=>release=resolve);return{promise,release};}
const row=():SavedMemory=>({id:'93000000-0000-4000-8000-000000000002',kind:'core',content:'Fictitious manual memory',scope:'user',agent_id:null,source_conversation_id:null,valid_until:null,created_at:'2026-11-20T09:00:00.123456Z',updated_at:'2026-11-20T09:00:00.123456Z'});
function fixture(){
 const source=sdkApiFixture(),path=structuredClone(authorizedPath),state={user:'user-a' as string|null,tenant:'tenant-a',memory:row(),exists:false,postStatus:201,getStatus:200,listStatus:200,scopeRequired:false,lose:false,missingAfterPost:false,afterPostUser:null as string|null,ackPatch:{}as Partial<SavedMemory>,authHold:null as ReturnType<typeof deferred>|null,postHold:null as ReturnType<typeof deferred>|null,posted:deferred()};
 const calls:{url:URL;method:string;headers:Headers;body:unknown}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(String(input)),method=init?.method??'GET';calls.push({url,method,headers:new Headers(init?.headers),body:init?.body?JSON.parse(String(init.body)):null});
  if(url.pathname.endsWith('/settings'))return Response.json({settings:{capabilities:{memoryEnabled:true}},user_id:state.user,tenant_name:state.tenant});
  if(method==='POST'){state.posted.release();if(state.postHold)await state.postHold.promise;if(state.postStatus!==201)return Response.json({detail:'Fictitious rejection'},{status:state.postStatus});const body=JSON.parse(String(init?.body));state.memory={...row(),kind:body.kind,content:body.content,scope:'user'};state.exists=!state.missingAfterPost;const ack={...state.memory,...state.ackPatch};if(state.afterPostUser)state.user=state.afterPostUser;if(state.lose)throw new TypeError('Fictitious lost acknowledgment');return Response.json(ack,{status:201});}
  if(url.pathname.endsWith('/memories')){if(state.scopeRequired)return Response.json({detail:'A verified selected scope is required for personal Wiki and Memory.'},{status:403});if(state.listStatus!==200)return Response.json({detail:'Unavailable'},{status:state.listStatus});const limit=Number(url.searchParams.get('limit')),offset=Number(url.searchParams.get('offset'));return Response.json({memories:state.exists?[state.memory]:[],total:state.exists?1:0,limit,offset});}
  if(state.getStatus!==200)return Response.json({detail:'Unavailable'},{status:state.getStatus});return state.exists?Response.json(state.memory):Response.json({detail:'Memory not found'},{status:404});
 };
 const client=fixtureSession({endpoint:'https://memory-create.invalid',extra_headers:{'x-agentflow-tenant':'tenant-a'},strategy:{headers:async()=>{if(state.authHold)await state.authHold.promise;return{authorization:'Bearer fictitious-creation'};},refresh:async()=>{throw Error('Unexpected refresh');}} });
 const repository=createSdkMemoryCatalogRepository({client,session:client,context:{provider:source.scopeProviders[0]!,path},fetch:fetcher}),retirements:MemoryCatalogSessionError[]=[];
 const controller=createMemoryCreation(repository,()=>{},error=>retirements.push(error));return{state,path,client,repository,calls,controller,retirements};
}
test('Memory create freezes the chosen payload and original partition across pending authentication, then reads its exact returned ID',async()=>{
 const f=fixture(),original=structuredClone(f.path),draft={kind:'core' as const,content:'  Fictitious manual memory  '};f.state.authHold=deferred();const pending=f.repository.create!(draft,signal());draft.content='Mutated later';f.path.scope.scope_id='later-scope';f.state.authHold.release();const result=await pending;assert.equal(result.receipt.content,'  Fictitious manual memory  ');assert.equal(result.receipt.updated_at,'2026-11-20T09:00:00.123456Z');assert.equal(result.current?.id,result.receipt.id);const posts=f.calls.filter(c=>c.method==='POST');assert.equal(posts.length,1);assert.deepEqual(posts[0]!.body,{kind:'core',content:'  Fictitious manual memory  '});assert(f.calls.every(c=>c.headers.get('authorization')==='Bearer fictitious-creation'&&c.headers.get('x-agentflow-tenant')==='tenant-a'&&c.headers.get('x-agentflow-scope-id')===original.scope.scope_id));assert.equal(f.calls.filter(c=>c.url.pathname.endsWith('/'+result.receipt.id)).length,1);assert(f.calls.every(c=>!c.url.pathname.includes('/recall')));
});
test('Memory content uses the 4000 codepoint limit and rejects empty or longer drafts before any HTTP',async()=>{
 assert.equal(memoryCreationValidation({kind:'core',content:'😀'.repeat(4000)}),'');for(const content of [' \n\t','😀'.repeat(4001)]){const f=fixture();await assert.rejects(f.repository.create!({kind:'core',content},signal()),e=>e instanceof MemoryCreationError&&e.kind==='not-started');assert.equal(f.calls.length,0);}
 const f=fixture();await f.repository.create!({kind:'core',content:'😀'.repeat(4000)},signal());assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory creation distinguishes a failed preflight from an explicit POST rejection',async()=>{
 const before=fixture();before.state.listStatus=503;await assert.rejects(before.repository.create!({kind:'core',content:'Draft'},signal()),e=>e instanceof MemoryCreationError&&e.kind==='not-started');assert.equal(before.calls.filter(c=>c.method==='POST').length,0);
 const rejected=fixture();rejected.state.postStatus=422;await assert.rejects(rejected.repository.create!({kind:'core',content:'Draft'},signal()),e=>e instanceof MemoryCreationError&&e.kind==='rejected');assert.equal(rejected.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory creation cannot adopt malformed or mismatched acknowledgments as a created identity',async()=>{
 for(const ackPatch of [{updated_at:'2026-02-31T09:00:00'},{scope:'agent' as const,agent_id:'other-agent'},{content:'Different acknowledgment'}]){const f=fixture();f.state.ackPatch=ackPatch;await assert.rejects(f.repository.create!({kind:'core',content:'Draft'},signal()),e=>e instanceof MemoryCreationError&&e.kind==='uncertain'&&e.receipt===null);assert.equal(f.calls.filter(c=>c.url.pathname.endsWith('/'+row().id)).length,0);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);}
});
test('Memory lost creation has no guessed ID, no repeat POST and no ID check even when a matching entry exists',async()=>{
 const f=fixture();f.state.exists=true;f.state.memory={...row(),id:'93000000-0000-4000-8000-000000000001',content:'Draft'};f.state.lose=true;f.controller.edit('content','Draft');await f.controller.save();assert.equal(f.controller.state.phase,'uncertain');assert.equal(f.controller.state.receipt,null);const count=f.calls.length;await f.controller.save();await f.controller.check();assert.equal(f.calls.length,count);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory known acknowledgment recovers its exact ID using reads only and shows independently changed current content',async()=>{
 const f=fixture();f.state.getStatus=503;f.controller.edit('content','Draft');await f.controller.save();assert.equal(f.controller.state.phase,'uncertain');assert.equal(f.controller.state.receipt?.id,row().id);assert.equal(f.controller.state.receipt?.updated_at,row().updated_at);f.state.getStatus=200;f.state.memory.content='Current content changed elsewhere';await f.controller.check();assert.equal(f.controller.state.phase,'saved');assert.equal(f.controller.state.result?.current?.content,'Current content changed elsewhere');assert.match(f.controller.state.message,/current content has changed/);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory acknowledged creation followed by current absence stays unconfirmed without replay',async()=>{
 const f=fixture();f.state.missingAfterPost=true;f.controller.edit('content','Draft');await f.controller.save();assert.equal(f.controller.state.phase,'uncertain');assert.equal(f.controller.state.receipt?.id,row().id);await f.controller.check();await f.controller.save();assert.equal(f.controller.state.phase,'uncertain');assert.match(f.controller.state.message,/currently absent/);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory returned-ID recovery cannot adopt a changed immutable memory scope',async()=>{
 const f=fixture();f.state.getStatus=503;f.controller.edit('content','Draft');await f.controller.save();f.state.getStatus=200;f.state.memory={...f.state.memory,scope:'agent',agent_id:'fictitious-agent'};await f.controller.check();assert.equal(f.controller.state.phase,'uncertain');assert.equal(f.controller.state.result,null);assert.match(f.controller.state.message,/could not be verified/);assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
});
test('Memory archival creation requires confirmation and preserves the frozen draft across cancel and confirmation',async()=>{
 const f=fixture();f.controller.edit('kind','archival');f.controller.edit('content','Archive draft');await f.controller.save();assert.equal(f.controller.state.phase,'confirming');f.controller.edit('content','Changed while confirming');await f.controller.confirm(false);assert.equal(f.controller.state.draft.content,'Archive draft');assert.equal(f.calls.length,0);await f.controller.save();await f.controller.confirm(true);assert.equal(f.controller.state.phase,'saved');assert.deepEqual(f.calls.find(c=>c.method==='POST')?.body,{kind:'archival',content:'Archive draft'});
});
test('Memory shared or changed personal authority retires creation and clears private draft state',async()=>{
 for(const mode of ['shared','changed-after-post','scope-required']){const f=fixture();if(mode==='shared')f.state.user=null;else if(mode==='changed-after-post')f.state.afterPostUser='other-user';else f.state.scopeRequired=true;f.controller.edit('content','Private draft');await f.controller.save();assert.equal(f.controller.state.phase,'retired');assert.equal(f.controller.state.draft.content,'');assert.equal(f.controller.state.receipt,null);assert.equal(f.retirements.length,1);assert.equal(f.calls.filter(c=>c.method==='POST').length,mode==='changed-after-post'?1:0);assert.equal(f.calls.filter(c=>c.url.pathname.endsWith('/'+row().id)).length,0);}
});
test('Memory retirement before credentials prevents dispatch and retirement during an ignored sent request cannot publish content',async()=>{
 const before=fixture();before.state.authHold=deferred();const pending=before.repository.create!({kind:'core',content:'Draft'},signal());retireSdkMemoryCatalogSession(before.client);before.state.authHold.release();await assert.rejects(pending,MemoryCatalogSessionError);assert.equal(before.calls.length,0);
 const late=fixture();late.state.postHold=deferred();late.controller.edit('content','Private draft');const saving=late.controller.save();await late.state.posted.promise;late.controller.retire();late.state.postHold.release();await saving;assert.equal(late.controller.state.phase,'retired');assert.equal(late.controller.state.draft.content,'');assert.equal(late.controller.state.result,null);assert.equal(late.calls.filter(c=>c.method==='POST').length,1);
});
