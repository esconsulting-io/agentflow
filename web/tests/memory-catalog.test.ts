import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { memoryPage } from './fixtures/core-pages.ts';
import {parseSavedMemory,parseMemoryPage,MemoryCatalogSessionError,MemoryDeleteError,type SavedMemory} from '../src/lib/memory-catalog.ts';
import {createSdkMemoryCatalogRepository,retireSdkMemoryCatalogSession} from '../src/lib/sdk-memory-catalog.ts';
import {sdkApiFixture,authorizedPath} from './fixtures/sdk-agents-api.ts';
const listed=(url:URL,rows:SavedMemory[])=>{const {json,status}=memoryPage(url,rows);return Response.json(json,{status});};
const signal=()=>new AbortController().signal;
const initial=():SavedMemory=>({id:'93000000-0000-4000-8000-000000000001',kind:'core',content:'Fictitious concise-answer preference',scope:'user',agent_id:null,source_conversation_id:null,valid_until:null,created_at:'2026-11-20T08:00:00Z',updated_at:'2026-11-20T08:01:00.123456Z'});
function deferred(){let release!:()=>void;const promise=new Promise<void>(r=>release=r);return{promise,release};}
function fixture(){
 const base=sdkApiFixture(),path=structuredClone(authorizedPath),state={memory:initial(),user:'user-a' as string|null,tenant:'tenant-a',status:200,code:undefined as string|undefined,memories:null as SavedMemory[]|null,detail:'',authHold:null as ReturnType<typeof deferred>|null,readHold:null as ReturnType<typeof deferred>|null,entered:deferred(),missing:false,deleteStatus:200,afterDeleteStatus:200,ack:'deleted',deleteRemoves:true,loseDelete:false,deleteHold:null as ReturnType<typeof deferred>|null};
 const calls:{url:URL;headers:Headers;method:string}[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(String(input));calls.push({url,headers:new Headers(init?.headers),method:init?.method??'GET'});if(url.pathname.endsWith('/settings'))return Response.json({settings:{},user_id:state.user,tenant_name:state.tenant});state.entered.release();if(init?.method==='DELETE'){if(state.deleteHold)await state.deleteHold.promise;if(state.deleteStatus!==200)return Response.json({detail:'Rejected'},{status:state.deleteStatus});if(state.deleteRemoves)state.missing=true;if(state.loseDelete)throw new TypeError('Fictitious lost acknowledgment');state.status=state.afterDeleteStatus;return new Response(null,{status:204});}if(state.missing&&!url.pathname.endsWith('/memories'))return Response.json({detail:'Memory not found'},{status:404});if(state.readHold)await state.readHold.promise;if(state.status!==200)return Response.json({code:state.code,detail:state.detail||'Fictitious failure'},{status:state.status});if(url.pathname.endsWith('/memories'))return listed(url,state.memories??[state.memory]);return Response.json(state.memory);};
 const client=fixtureSession({endpoint:'https://memory-catalog.invalid',extra_headers:{'x-agentflow-tenant':'tenant-a'},strategy:{headers:async()=>{if(state.authHold)await state.authHold.promise;return{authorization:'Bearer fictitious-memory-catalog'};},refresh:async()=>{throw Error('Unexpected refresh');}} });
 const repository=createSdkMemoryCatalogRepository({client,session:client,context:{provider:base.scopeProviders[0]!,path},fetch:fetcher});return{state,path,client,calls,repository};
}
test('saved memory preserves original microsecond and timezone strings without Date normalization or default metadata',()=>{
 for(const version of ['2026-11-20T08:01:00','2026-11-20T08:01:00.123456','2026-11-20T08:01:00.123456Z','2026-11-20T10:01:00.123456+02:00']){const value=parseSavedMemory({...initial(),updated_at:version});assert.equal(value.updated_at,version);assert.equal(typeof value.updated_at,'string');assert.equal(value.valid_until,null);}
 for(const patch of [{updated_at:null},{updated_at:'2026-02-31T08:00:00'},{updated_at:'2026-11-20T24:00:00'},{created_at:'not-a-time'},{scope:'agent',agent_id:null},{scope:'user',agent_id:'other-agent'},{source_conversation_id:undefined},{valid_until:'2026-11-20T08:00:00'}])assert.throws(()=>parseSavedMemory({...initial(),...patch}));
});

test('Memory deletion confirms a 204 response only through an independent read and retains uncertainty on read failure',async()=>{
 const success=fixture();assert.deepEqual(await success.repository.remove!(initial(),signal()),{state:'absent'});assert.equal(success.calls.filter(c=>c.method==='DELETE').length,1);
 const f=fixture();f.state.afterDeleteStatus=400;f.state.deleteRemoves=false;await assert.rejects(f.repository.remove!(initial(),signal()),e=>e instanceof MemoryDeleteError&&e.kind==='uncertain');assert.equal(f.calls.filter(c=>c.method==='DELETE').length,1);
});
test('Memory failed preflight is not a rejected or unconfirmed DELETE and sends no mutation',async()=>{
 const f=fixture();f.state.status=503;await assert.rejects(f.repository.remove!(initial(),signal()),e=>e instanceof MemoryDeleteError&&e.kind==='not-started');assert.equal(f.calls.filter(c=>c.method==='DELETE').length,0);
});

test('Memory deletion checks current content, original authority and independent absence without sending an edit version',async()=>{
 const f=fixture();const result=await f.repository.remove!(initial(),signal());assert.deepEqual(result,{state:'absent'});const writes=f.calls.filter(c=>c.method==='DELETE');assert.equal(writes.length,1);assert(writes[0]!.url.pathname.endsWith(initial().id));assert.equal(writes[0]!.url.search,'');assert.equal(writes[0]!.headers.get('authorization'),'Bearer fictitious-memory-catalog');assert.equal(writes[0]!.headers.get('x-agentflow-tenant'),'tenant-a');assert.equal(writes[0]!.headers.get('x-agentflow-scope-id'),f.path.scope.scope_id);assert.equal(f.calls.filter(c=>c.url.pathname.endsWith(initial().id)&&c.method==='GET').length,2);
 const changed=fixture();changed.state.memory.content='Changed by another tab';assert.equal((await changed.repository.remove!(initial(),signal())).state,'changed');assert.equal(changed.calls.filter(c=>c.method==='DELETE').length,0);
 const absent=fixture();absent.state.missing=true;assert.deepEqual(await absent.repository.remove!(initial(),signal()),{state:'absent'});assert.equal(absent.calls.filter(c=>c.method==='DELETE').length,0);
});
test('Memory delete rejection differs from a lost response and current presence never becomes absence',async()=>{
 const rejected=fixture();rejected.state.deleteStatus=422;await assert.rejects(rejected.repository.remove!(initial(),signal()),e=>e instanceof MemoryDeleteError&&e.kind==='rejected');
 const lost=fixture();lost.state.loseDelete=true;await assert.rejects(lost.repository.remove!(initial(),signal()),e=>e instanceof MemoryDeleteError&&e.kind==='uncertain');assert.equal(await lost.repository.read(initial().id,signal()),null);assert.equal(lost.calls.filter(c=>c.method==='DELETE').length,1);
 const present=fixture();present.state.deleteRemoves=false;assert.equal((await present.repository.remove!(initial(),signal())).state,'present');
});
test('Memory changed ownership prevents deletion and retirement during a sent delete cannot publish a result',async()=>{
 const f=fixture();await f.repository.read(initial().id,signal());f.state.user='other-user';await assert.rejects(f.repository.remove!(initial(),signal()),MemoryCatalogSessionError);assert.equal(f.calls.filter(c=>c.method==='DELETE').length,0);
 const late=fixture();late.state.deleteHold=deferred();const pending=late.repository.remove!(initial(),signal());while(!late.calls.some(c=>c.method==='DELETE'))await new Promise(r=>setTimeout(r,0));late.repository.retire();late.state.deleteHold.release();await assert.rejects(pending,MemoryCatalogSessionError);assert.equal(late.calls.filter(c=>c.method==='DELETE').length,1);
});
test('Memory pages distinguish empty, complete tail and incomplete or mismatched inventories',()=>{
 const filter={scope:'user',kind:null}as const,page=(rows:SavedMemory[],total:number,next_cursor:unknown=null)=>({memories:rows,total,limit:1,offset:0,next_cursor}),second={...initial(),id:'93000000-0000-4000-8000-000000000002'};
 assert.equal(parseMemoryPage(page([],0),filter,null,1).nextCursor,null);assert.equal(parseMemoryPage(page([initial()],2,'more'),filter,null,1).nextCursor,'more');assert.equal(parseMemoryPage(page([second],2),filter,'more',1).nextCursor,null);
 for(const value of [page([initial()],2),page([initial(),initial()],2),page([],1,'more'),page([initial()],1,'more'),page([initial()],2,''),{...page([],0),limit:50},{memories:[],total:0,limit:1,offset:0}])assert.throws(()=>parseMemoryPage(value,filter,null,1));
 assert.throws(()=>parseMemoryPage(page([second],3,'more'),filter,'more',1));assert.throws(()=>parseMemoryPage(page([initial()],1),{scope:'user',kind:'archival'},null,1));
});
test('Memory SDK reads the second page with the cursor Core returned and never sends an offset',async()=>{
 const f=fixture();f.state.memories=Array.from({length:26},(_,n)=>({...initial(),id:`93000000-0000-4000-8000-${String(n+1).padStart(12,'0')}`}));
 const filter={scope:'user',kind:null}as const,first=await f.repository.list(filter,null,signal()),last=await f.repository.list(filter,first.nextCursor,signal());
 assert.deepEqual([...first.memories,...last.memories],f.state.memories);assert.equal(last.nextCursor,null);
 assert.deepEqual(f.calls.filter(c=>c.url.pathname.endsWith('/memories')).map(c=>Object.fromEntries(c.url.searchParams)),[{scope:'user',limit:'25'},{scope:'user',limit:'25',after:first.nextCursor}]);
});
test('Memory SDK uses original personal workspace partition and exact raw versions on list and independent detail',async()=>{
 const f=fixture(),expected=structuredClone(f.path),page=await f.repository.list({scope:'user',kind:'core'},null,signal());assert.equal(page.memories[0].updated_at,initial().updated_at);f.state.memory={...initial(),content:'Fresh independent detail'};f.path.scope.scope_id='later-mutated-context';const detail=await f.repository.read(initial().id,signal());assert.equal(detail?.content,'Fresh independent detail');assert(f.calls.every(c=>c.method==='GET'&&c.headers.get('authorization')==='Bearer fictitious-memory-catalog'&&c.headers.get('x-agentflow-tenant')==='tenant-a'&&c.headers.get('x-agentflow-scope-id')===expected.scope.scope_id));const list=f.calls.find(c=>c.url.pathname.endsWith('/memories'))!.url.searchParams;assert.deepEqual(Object.fromEntries(list),{scope:'user',kind:'core',limit:'25'});assert(f.calls.every(c=>!c.url.pathname.includes('recall')));
});
test('Memory ownership and tenant changes or shared settings cannot expose another personal catalog',async()=>{
 for(const kind of ['owner','tenant','shared']){const f=fixture();await f.repository.read(initial().id,signal());const count=f.calls.filter(c=>c.url.pathname.includes('/memories')).length;if(kind==='owner')f.state.user='other-user';else if(kind==='tenant')f.state.tenant='other-tenant';else f.state.user=null;await assert.rejects(f.repository.list({scope:'all',kind:null},null,signal()),MemoryCatalogSessionError);assert.equal(f.calls.filter(c=>c.url.pathname.includes('/memories')).length,count);}
});
test('Core scope-required rejection stays explicit after SDK wrapping and never becomes an empty list',async()=>{
 const f=fixture();f.state.status=403;f.state.detail='A verified selected scope is required for personal Wiki and Memory.';await assert.rejects(f.repository.list({scope:'user',kind:null},null,signal()),e=>e instanceof MemoryCatalogSessionError&&e.kind==='scope-required');
});
test('Memory distinguishes a personal scope requirement from unrelated permission errors',async()=>{
 for(const [status,code,kind] of [[403,'personal_scope_required','scope-required'],[403,'forbidden','session'],[401,'personal_scope_required','session']] as const){
  const f=fixture();f.state.status=status;f.state.code=code;
  await assert.rejects(f.repository.list({scope:'user',kind:null},null,signal()),e=>e instanceof MemoryCatalogSessionError&&e.kind===kind);
 }
});
test('missing detail differs from a changed response identity',async()=>{
 const f=fixture();f.state.status=404;assert.equal(await f.repository.read(initial().id,signal()),null);f.state.status=200;f.state.memory={...initial(),id:'93000000-0000-4000-8000-000000000002'};await assert.rejects(f.repository.read(initial().id,signal()),/identity changed/);
});
test('retired Memory authentication or late HTTP reads cannot publish personal content',async()=>{
 const a=fixture();a.state.authHold=deferred();const pending=a.repository.read(initial().id,signal());retireSdkMemoryCatalogSession(a.client);a.state.authHold.release();await assert.rejects(pending,MemoryCatalogSessionError);assert.equal(a.calls.length,0);
 const b=fixture();b.state.readHold=deferred();const reading=b.repository.read(initial().id,signal());await b.state.entered.promise;b.repository.retire();b.state.readHold.release();await assert.rejects(reading,MemoryCatalogSessionError);
});
