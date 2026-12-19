import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createMemoryCapability,MemoryCapabilitySessionError,MemoryCapabilityWriteError,type MemoryCapabilityRepository} from '../src/lib/memory-capability.ts';
import {createSdkMemoryCapabilityRepository,retireSdkMemoryCapabilitySession} from '../src/lib/sdk-memory-capability.ts';
const signal=()=>new AbortController().signal;
function deferred(){let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return{promise,resolve};}
function wire(){
 const state={enabled:true,user:'user-a' as string|null,tenant:'tenant-a',status:200,lose:false,readAfter:0,ackWrong:false,invalid:false,hold:null as ReturnType<typeof deferred>|null,entered:deferred()};
 const writes:unknown[]=[],reads:boolean[]=[],headers:Headers[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const request=new Request(input,init);headers.push(request.headers);if(request.method==='PATCH'){writes.push(await request.clone().json());if(state.status!==200)return Response.json({detail:'Rejected'},{status:state.status});state.enabled=(await request.clone().json()).settings.capabilities.memoryEnabled;if(state.lose)throw Error('Lost acknowledgment');}
  else{reads.push(state.enabled);if(state.hold){state.entered.resolve();await state.hold.promise;}if(writes.length&&state.readAfter)return Response.json({detail:'Unavailable'},{status:state.readAfter});}
  return Response.json({user_id:state.user,tenant_name:state.tenant,settings:{capabilities:state.invalid?{}:{memoryEnabled:state.ackWrong&&request.method==='PATCH'?!state.enabled:state.enabled},personalization:{nickname:'Preserved'}}});
 };
 const client=fixtureSession({endpoint:'https://memory-capability.test',strategy:{headers:async()=>({authorization:'Bearer fictitious-memory-owner'}),refresh:async()=>{throw Error('Unexpected refresh');}},extra_headers:{'x-agentflow-tenant':'tenant-a','X-AgentFlow-Scope-Id':'scoped','X-AgentFlow-Scope-Provider':'standalone'} });
 const repository=createSdkMemoryCapabilityRepository({client,session:client,fetch:fetcher});return{state,client,repository,writes,reads,headers};
}
test('memory capability uses actual SDK one-field PATCH, freezes personal ownership, and independently reads authoritative state',async()=>{
 const f=wire(),before=await f.repository.read(signal());assert.equal(await f.repository.write(before,false,signal()),false);assert.deepEqual(f.writes,[{settings:{capabilities:{memoryEnabled:false}}}]);assert.deepEqual(f.reads,[true,true,false]);assert(f.headers.every(h=>h.get('authorization')==='Bearer fictitious-memory-owner'&&h.get('x-agentflow-tenant')==='tenant-a'&&![...h.keys()].some(k=>k.startsWith('x-agentflow-scope-'))));
});
test('changed memory setting is observed before dispatch without pretending the preflight is CAS',async()=>{
 const f=wire(),before=await f.repository.read(signal());f.state.enabled=false;await assert.rejects(f.repository.write(before,false,signal()),e=>e instanceof MemoryCapabilityWriteError&&e.kind==='conflict');assert.equal(f.writes.length,0);
});
test('different personal owner or tenant, and shared tenant settings cannot dispatch a memory preference write',async()=>{
 for(const change of ['owner','tenant','shared']as const){const f=wire(),before=await f.repository.read(signal());if(change==='owner')f.state.user='other-user';else if(change==='tenant')f.state.tenant='other-tenant';else f.state.user=null;await assert.rejects(f.repository.write(before,false,signal()),MemoryCapabilitySessionError);assert.equal(f.writes.length,0);}
});
test('missing capability never becomes an editable default',async()=>{
 const f=wire();f.state.invalid=true;await assert.rejects(f.repository.read(signal()));assert.equal(f.writes.length,0);
});
test('retirement while authority is loading fences the mutation',async()=>{
 const f=wire(),before=await f.repository.read(signal());f.state.hold=deferred();const saving=f.repository.write(before,false,signal());await f.state.entered.promise;retireSdkMemoryCapabilitySession(f.client);f.state.hold.resolve();await assert.rejects(saving);assert.equal(f.writes.length,0);
});
test('lost acknowledgment, malformed acknowledgment and failed independent readback are unconfirmed, without transport retry',async()=>{
 for(const failure of ['lost','ack','readback']as const){const f=wire(),before=await f.repository.read(signal());if(failure==='lost')f.state.lose=true;else if(failure==='ack')f.state.ackWrong=true;else f.state.readAfter=503;await assert.rejects(f.repository.write(before,false,signal()),e=>e instanceof MemoryCapabilityWriteError&&e.kind==='uncertain');assert.equal(f.writes.length,1);}
});
test('definite write rejection and expired session remain distinct',async()=>{
 for(const status of [400,401]){const f=wire(),controller=createMemoryCapability(f.repository,()=>{});await controller.read();f.state.status=status;await controller.change(false);assert.equal(controller.state.phase,status===401?'retired':'error');assert.equal(controller.state.enabled,status===401?null:true);assert.equal(f.writes.length,1);controller.retire();}
});
test('unconfirmed recovery can only read the current setting and cannot replay the old intent',async()=>{
 const f=wire(),controller=createMemoryCapability(f.repository,()=>{});await controller.read();f.state.lose=true;await controller.change(false);assert.equal(controller.state.phase,'uncertain');await controller.change(false);assert.equal(f.writes.length,1);f.state.enabled=true;await controller.read();assert.equal(controller.state.phase,'ready');assert.equal(controller.state.enabled,true);assert.equal(f.writes.length,1);controller.retire();
});
test('failed verification stays unconfirmed; session retirement ignores late values',async()=>{
 const gate=deferred();let fail=false,late=false,changes=0;
 const repository:MemoryCapabilityRepository={key:'late',retire(){},async read(){if(late)await gate.promise;if(fail)throw Error('Offline');return true;},async write(){throw new MemoryCapabilityWriteError('uncertain');}};
 const controller=createMemoryCapability(repository,()=>changes++);await controller.read();await controller.change(false);fail=true;await controller.read();assert.equal(controller.state.phase,'uncertain');assert.equal(controller.blocked,true);fail=false;late=true;const reading=controller.read();controller.retire();const count=changes;gate.resolve();await reading;assert.equal(controller.state.enabled,null);assert.equal(controller.state.phase,'retired');assert.equal(changes,count);
});
