import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { type ScopePath } from "../src/lib/responses/resources/admin_scopes.ts";
import {createSdkKbAvailabilityRepository} from '../src/lib/sdk-kb-availability.ts';
import {KbAvailabilitySessionError,KbAvailabilityWriteError} from '../src/lib/kb-availability.ts';
import {kbCatalogWire} from './fixtures/knowledge-base-catalog.ts';
const signal=()=>new AbortController().signal;
function gate(){let release!:()=>void,enter!:()=>void;return{waiting:new Promise<void>(resolve=>release=resolve),entered:new Promise<void>(resolve=>enter=resolve),enter:()=>enter(),release:()=>release()};}
function fixture(tenantHeader='x-agentflow-tenant',tenantLevel=false){
 const wire=kbCatalogWire(),scope:ScopePath={provider_id:'standalone',scope:{...wire.owner_scope},path:[{...wire.owner_scope}],resolved:true,segments:[]};
 const state={wire:structuredClone(wire) as Record<string,unknown>,role:'admin',owner:'fictitious-user',bearer:'Bearer fictitious-availability',lost:false,readbackFails:false,patchStatus:200,hold:null as ReturnType<typeof gate>|null,version:123456,calls:[] as {path:string;method:string;body:unknown;headers:Headers}[]};
 const patches=()=>state.calls.filter(call=>call.method==='PATCH');
 const fetcher:typeof fetch=async(input,init)=>{
  const path=new URL(String(input)).pathname,method=init?.method??'GET',body=init?.body?JSON.parse(String(init.body)):null,headers=new Headers(init?.headers);state.calls.push({path,method,body,headers});
  if(path.endsWith('/settings'))return Response.json({settings:{},user_id:state.owner,tenant_name:'fictitious-tenant'});
  if(path.endsWith('/api/v1/tenants'))return Response.json({detail:"Not Found"},{status:404});
  if(path.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'fictitious-tenant',role:state.role}]);
  assert(path.endsWith('/knowledge-bases/'+wire.id));
  if(method==='PATCH'){
   if(state.patchStatus!==200)return Response.json({detail:'Fictitious permission or validation rejection'},{status:state.patchStatus});assert.deepEqual(Object.keys(body),['available']);assert.equal(typeof body.available,'boolean');assert.equal(headers.has('Idempotency-Key'),false);
   if(state.hold){state.hold.enter();await state.hold.waiting;}
   state.wire={...state.wire,available:body.available,updated_at:`2026-11-19T15:01:00.${++state.version}Z`};if(state.lost){state.lost=false;throw Error('Fictitious lost acknowledgment');}return Response.json(state.wire);
  }
  if(state.readbackFails&&patches().length)return Response.json({detail:'Fictitious read failure'},{status:503});return Response.json(state.wire);
 };
 const client=fixtureSession({endpoint:'https://availability.invalid/api/agentflow',extra_headers:{[tenantHeader]:'fictitious-tenant'},strategy:{headers:async()=>({Authorization:state.bearer}),refresh:async()=>{throw Error('Unexpected auth refresh');}}});
 const repository=createSdkKbAvailabilityRepository({client,session:client,providerId:'standalone',scope:tenantLevel?null:scope,fetch:fetcher});return{state,repository,patches,scope};
}
test('KB availability reads actual Core catalog metadata and current admin membership without losing AgentRefs',async()=>{
 const f=fixture(),value=await f.repository.read(String(f.state.wire.id),signal());assert.equal(value.available,true);assert.equal(value.canChange,true);assert.equal(value.updatedAt,'2026-11-19T15:00:01.123456Z');assert.deepEqual(value.agents,[{id:'33333333-3333-4333-8333-333333333333',name:'Fictitious assistant'}]);const membership=f.state.calls.find(call=>call.path.endsWith('/standalone/access/tenants'))!;assert.equal(membership.headers.has('x-agentflow-tenant'),false);assert.equal(membership.headers.has('X-AgentFlow-Scope-Id'),false);assert(f.state.calls.filter(call=>call.path.includes('/knowledge-bases/')).every(call=>call.headers.get('X-AgentFlow-Scope-Id')===f.scope.scope.scope_id));f.repository.retire();
});
test('KB availability requires both current tenant-admin membership and Core editable authority',async()=>{
 for(const kind of ['member','not-editable']){const f=fixture();if(kind==='member')f.state.role='member';else f.state.wire.editable=false;const value=await f.repository.read(String(f.state.wire.id),signal());assert.equal(value.canChange,false);await assert.rejects(f.repository.change(value,false,signal()),KbAvailabilityWriteError);assert.equal(f.patches().length,0);f.repository.retire();}
});
test('KB availability sends only the supported boolean PATCH and independently confirms its saved value',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal()),result=await f.repository.change(before,false,signal());assert.equal(result.ack.available,false);assert.equal(result.current?.available,false);assert.equal(result.readbackError,null);assert.deepEqual(f.patches().map(call=>call.body),[{available:false}]);assert(f.state.calls.at(-1)?.method==='GET'&&f.state.calls.at(-1)?.path.endsWith('/knowledge-bases/'+before.id));assert(f.state.calls.every(call=>call.headers.get('Authorization')==='Bearer fictitious-availability'));f.repository.retire();
});
test('KB availability pins one tenant header across case variants',async()=>{
 const f=fixture('x-agentflow-tenant'),before=await f.repository.read(String(f.state.wire.id),signal());await f.repository.change(before,false,signal());assert.equal(f.patches()[0]!.headers.get('x-agentflow-tenant'),'fictitious-tenant');f.repository.retire();
});
test('KB availability refuses a changed preflight revision before dispatching a PATCH',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());f.state.wire.updated_at='2026-11-19T15:00:01.123457Z';await assert.rejects(f.repository.change(before,false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='conflict'&&error.current?.updatedAt===f.state.wire.updated_at);assert.equal(f.patches().length,0);f.repository.retire();
});
test('KB availability rechecks admin authority and owner identity before a write',async()=>{
 for(const kind of ['membership','actor']){const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());if(kind==='membership')f.state.role='member';else f.state.owner='replacement-user';await assert.rejects(f.repository.change(before,false,signal()),error=>kind==='actor'?error instanceof KbAvailabilitySessionError:error instanceof KbAvailabilityWriteError&&error.kind==='forbidden');assert.equal(f.patches().length,0);f.repository.retire();}
});
test('KB availability shared catalog sessions retire a snapshot from another owner before dispatch',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());before.owner='["fictitious-tenant","another-user"]';await assert.rejects(f.repository.change(before,false,signal()),KbAvailabilitySessionError);assert.equal(f.patches().length,0);await assert.rejects(f.repository.read(before.id,signal()),KbAvailabilitySessionError);
});
test('KB availability definite permission denial remains distinct from an uncertain dispatched outcome',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());f.state.patchStatus=403;await assert.rejects(f.repository.change(before,false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='forbidden');assert.equal(f.patches().length,1);assert.equal(f.state.wire.available,true);f.repository.retire();
});
test('KB availability a lost acknowledgment can be inspected without replaying the PATCH',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());f.state.lost=true;await assert.rejects(f.repository.change(before,false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='uncertain');assert.equal((await f.repository.read(before.id,signal())).available,false);assert.equal(f.patches().length,1);f.repository.retire();
});
test('KB availability keeps an acknowledgment distinct from unavailable independent readback',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal());f.state.readbackFails=true;const result=await f.repository.change(before,false,signal());assert.equal(result.ack.available,false);assert.equal(result.current,null);assert(result.readbackError);assert.equal(f.patches().length,1);f.repository.retire();
});
test('KB availability detached contexts finish an already confirmed original-scope action and fence new calls',async()=>{
 const f=fixture(),before=await f.repository.read(String(f.state.wire.id),signal()),held=gate();f.state.hold=held;const changing=f.repository.change(before,false,signal());await held.entered;
 try{f.repository.detach();await assert.rejects(f.repository.read(before.id,signal()),KbAvailabilitySessionError);}finally{held.release();}
 const result=await changing;assert.equal(result.current?.available,false);assert.equal(f.patches().length,1);assert(f.state.calls.filter(call=>call.path.includes('/knowledge-bases/')).every(call=>call.headers.get('X-AgentFlow-Scope-Id')===before.ownerScope?.scope_id));
});
function tenantOwned(tenantLevel:boolean){const f=fixture('x-agentflow-tenant',tenantLevel);f.state.wire.owner_scope=null;f.state.wire.scope_relation='tenant';return f;}
test('KB availability lets a tenant admin with no scope selected change a tenant-owned knowledge base',async()=>{
 const f=tenantOwned(true),before=await f.repository.read(String(f.state.wire.id),signal());assert.equal(before.canChange,true);
 const result=await f.repository.change(before,false,signal());assert.equal(result.current?.available,false);assert.deepEqual(f.patches().map(call=>call.body),[{available:false}]);assert.equal(f.patches()[0]!.headers.has('X-AgentFlow-Scope-Id'),false);f.repository.retire();
});
test('KB availability does not let a tenant member change a tenant-owned knowledge base that Core marks editable',async()=>{
 const f=tenantOwned(true);f.state.role='member';const value=await f.repository.read(String(f.state.wire.id),signal());assert.equal(value.canChange,false);
 await assert.rejects(f.repository.change({...value,canChange:true},false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='forbidden');assert.equal(f.patches().length,0);f.repository.retire();
});
test('KB availability shows a tenant-owned knowledge base read-only to an admin with a scope selected and keeps the session open',async()=>{
 const f=tenantOwned(false),value=await f.repository.read(String(f.state.wire.id),signal());assert.equal(value.canChange,false);assert.equal(value.ownerScope,null);
 await assert.rejects(f.repository.change({...value,canChange:true},false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='forbidden');assert.equal(f.patches().length,0);
 assert.equal((await f.repository.read(value.id,signal())).available,true);f.repository.retire();
});
test('KB availability reports a Core refusal to change a tenant-owned knowledge base as forbidden',async()=>{
 const f=tenantOwned(true),before=await f.repository.read(String(f.state.wire.id),signal());f.state.patchStatus=403;
 await assert.rejects(f.repository.change(before,false,signal()),error=>error instanceof KbAvailabilityWriteError&&error.kind==='forbidden');assert.equal(f.patches().length,1);assert.equal(f.state.wire.available,true);f.repository.retire();
});
test('KB availability rejects a scope relation outside the Core contract',async()=>{
 for(const relation of ['unknown','TENANT','',null,undefined]){const f=tenantOwned(true);f.state.wire.scope_relation=relation;await assert.rejects(f.repository.read(String(f.state.wire.id),signal()),/Unverified catalog scope/);f.repository.retire();}
 const f=tenantOwned(false);f.state.wire.scope_relation='local';await assert.rejects(f.repository.read(String(f.state.wire.id),signal()),KbAvailabilitySessionError);
});
