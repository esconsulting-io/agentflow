import {test} from 'node:test';
import assert from 'node:assert/strict';
import {effectScope,shallowRef} from 'vue';
import {MentionDeleteRejected,parseMentionDetail,type MentionsHost,type MentionsRepository,type MentionTypeSummary} from '../src/lib/mentions-repository.ts';
import {useMentionDeletion,type MentionDeleteTarget,type MentionDeleteView} from '../src/lib/mentions-delete.ts';
import {createDemoMentionsRepository} from '../src/lib/demo-mentions-repository.ts';
const raw=(id='a')=>({id,key:id,label:'Saved '+id,description:'Saved definition',trigger:'@',provider_key:'static',is_enabled:true,locked:false,source_config:{options:[{id:'choice',name:'First'}]},display_config:{},drawer_config:{kind:'none'}});
const record=(id='a')=>parseMentionDetail(raw(id),id);
function deferred(){let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});return{promise,resolve};}
function setup(){
 const host=shallowRef<MentionsHost>({state:'ready',canManageTenant:true,canDelete:true}),target=shallowRef<MentionTypeSummary|null>(record());
 const store=new Map([['a',record()],['b',record('b')]]),writes:{id:string;key:string;operationId:string}[]=[],reads:{enabledOnly:false}[]=[],removed:{target:MentionDeleteTarget;rows:MentionTypeSummary[]}[]=[];
 const control={before:async()=>{},beforeRead:async()=>{},reject:false,lost:false,apply:true,readFail:false,wrongKey:false},foreign=shallowRef(false);
 const repository:MentionsRepository={mode:'preview',contextKey:'tenant-A',async host(){return host.value;},async providers(){return[];},async retrieve(id){return structuredClone(store.get(id)!);},
  async list(options){reads.push({...options});await control.beforeRead();if(control.readFail)throw new Error('Inventory denied');const rows=[...store.values()].map(r=>structuredClone(r));if(control.wrongKey&&rows[0])rows[0].key='other-key';return rows;},
  async delete(identity){writes.push({...identity});await control.before();if(control.reject)throw new MentionDeleteRejected('Rejected before acceptance');if(control.apply)store.delete(identity.id);if(control.lost)throw new Error('Lost reply');},};
 const owner=shallowRef(repository),scope=effectScope();const controller=scope.run(()=>useMentionDeletion(()=>owner.value,()=>host.value,()=>target.value,()=>foreign.value,(target,rows)=>removed.push({target,rows})))!;
 return{host,target,store,writes,reads,removed,control,foreign,repository,owner,scope,controller};
}
test('delete eligibility separates management, locked state, capability and overlapping intents from local draft validity',()=>{
 const s=setup();for(const role of [false,null]){s.host.value={...s.host.value,canManageTenant:role};assert.equal(s.controller.open(record(),true),false);}s.host.value={...s.host.value,canManageTenant:true,canDelete:false};assert.equal(s.controller.open(record(),true),false);s.host.value={...s.host.value,canDelete:true};assert.equal(s.controller.open({...record(),locked:true},true),false);s.foreign.value=true;assert.equal(s.controller.open(record(),true),false);s.foreign.value=false;assert.equal(s.controller.open(record(),true),true);assert.equal(s.controller.view?.target.discardsDraft,true);assert.equal(s.writes.length,0);s.scope.stop();
});
test('confirmation snapshots saved name and ID; cancellation clears target without writes or reads',()=>{
 const s=setup(),saved=record();s.controller.open(saved,true);saved.label='Changed object';assert.equal(s.controller.view?.target.label,'Saved a');assert.equal(s.controller.view?.target.id,'a');assert.equal(s.controller.locked,true);s.controller.cancel();assert.equal(s.controller.view,null);assert.equal(s.controller.locked,false);assert.equal(s.writes.length,0);assert.equal(s.reads.length,0);s.scope.stop();
});
test('one confirmed delete awaits independent complete inventory before notifying removal and returns independent rows',async()=>{
 const s=setup(),write=deferred(),read=deferred();s.control.before=()=>write.promise;s.control.beforeRead=()=>read.promise;s.controller.open(record(),false);const run=s.controller.confirm();await s.controller.confirm();assert.equal(s.writes.length,1);assert.equal(s.controller.view?.phase,'pending');assert.equal(s.removed.length,0);write.resolve();await Promise.resolve();await Promise.resolve();assert.equal(s.controller.view?.phase,'checking');assert.equal(s.controller.locked,true);assert.equal(s.removed.length,0);read.resolve();await run;assert.deepEqual(s.reads,[{enabledOnly:false}]);assert.equal(s.removed[0]!.target.id,'a');assert.deepEqual(s.removed[0]!.rows.map(r=>r.id),['b']);s.store.get('b')!.label='External change';assert.equal(s.removed[0]!.rows[0]!.label,'Saved b');assert.equal(s.controller.view,null);s.scope.stop();
});
test('explicit rejection retains a retryable outcome and requires a fresh named confirmation',async()=>{
 const s=setup();s.control.reject=true;s.controller.open(record(),true);await s.controller.confirm();assert.equal(s.controller.view?.phase,'error');assert.equal(s.controller.locked,false);assert.equal(s.store.has('a'),true);await s.controller.confirm();assert.equal(s.writes.length,1);s.control.reject=false;s.controller.open(record(),true);await s.controller.confirm();assert.equal(s.writes.length,2);assert.notEqual(s.writes[0]!.operationId,s.writes[1]!.operationId);assert.equal(s.removed.length,1);s.scope.stop();
});
test('lost applied deletion and failed authority reads preserve the original operation without replay',async()=>{
 const s=setup();s.control.lost=true;s.controller.open(record(),true);await s.controller.confirm();const operation=s.controller.view!.target.operationId;assert.equal(s.controller.view?.phase,'unconfirmed');assert.equal(s.removed.length,0);assert.equal(s.store.has('a'),false);s.control.readFail=true;await s.controller.check();assert.equal(s.controller.view?.target.operationId,operation);assert.equal(s.controller.locked,true);s.control.readFail=false;await s.controller.check();assert.equal(s.removed.length,1);assert.equal(s.writes.length,1);s.scope.stop();
});
test('a successful presence check unlocks a new explicit confirmation after an unapplied unknown deletion',async()=>{
 const s=setup();s.control.lost=true;s.control.apply=false;s.controller.open(record(),false);await s.controller.confirm();await s.controller.check();assert.equal(s.controller.view?.phase,'error');assert.equal(s.controller.locked,false);assert.equal(s.removed.length,0);assert.equal(s.writes.length,1);s.control.lost=false;s.control.apply=true;s.controller.open(record(),false);await s.controller.confirm();assert.equal(s.writes.length,2);assert.equal(s.removed.length,1);s.scope.stop();
});
test('same-ID wrong-key inventory never confirms absence or permits a blind deletion retry',async()=>{
 const s=setup();s.control.apply=false;s.control.wrongKey=true;s.controller.open(record(),false);await s.controller.confirm();assert.equal(s.controller.view?.phase,'unconfirmed');assert.equal(s.controller.locked,true);assert.equal(s.removed.length,0);assert.equal(s.controller.open(record(),false),false);assert.equal(s.writes.length,1);s.scope.stop();
});
test('replacement repository with identical context/ID cannot receive an origin completion; origin journal can reconcile later',async()=>{
 const s=setup(),held=deferred();s.control.before=()=>held.promise;s.controller.open(record(),false);const run=s.controller.confirm(),origin=s.owner.value;s.controller.retire();s.owner.value={...origin};assert.equal(s.controller.view,null);held.resolve();await run;assert.equal(s.reads.length,0);assert.equal(s.removed.length,0);s.owner.value=origin;s.controller.open(record(),false);assert.equal((s.controller.view as MentionDeleteView|null)?.phase,'unconfirmed');await s.controller.check();assert.equal(s.removed[0]!.target.owner,origin);assert.equal(s.writes.length,1);s.scope.stop();
});
test('changing selected identity or revoking permission/lock before confirmation cannot dispatch the captured action',async()=>{
 const s=setup();s.controller.open(record(),false);s.target.value=record('b');await s.controller.confirm();assert.equal(s.writes.length,0);s.controller.retire();s.target.value=record();s.controller.open(record(),false);s.host.value={...s.host.value,canManageTenant:false};await s.controller.confirm();assert.equal(s.controller.view?.phase,'error');assert.equal(s.writes.length,0);s.host.value={...s.host.value,canManageTenant:true};s.controller.open(record(),false);s.target.value={...record(),locked:true};await s.controller.confirm();assert.equal(s.writes.length,0);s.scope.stop();
});
test('disposal suppresses late delete completion and follow-up inventory reads',async()=>{
 const s=setup(),held=deferred();s.control.before=()=>held.promise;s.controller.open(record(),false);const run=s.controller.confirm();s.scope.stop();held.resolve();await run;assert.equal(s.reads.length,0);assert.equal(s.removed.length,0);assert.equal(s.controller.view,null);
});
test('manual deletion changes only its explicit preview context and cannot revive deleted details/search or delete locked records',async()=>{
 const a=raw(),b={...raw('b'),locked:true};const asset={host:{state:'ready',canManageTenant:true,canDelete:true,canSearch:true},mention_types:[a,b],details:{a,b},providers:[{key:'static',label:'Manual'}]};
 const fetcher=async()=>new Response(JSON.stringify(asset));const repo=createDemoMentionsRepository('manual-delete-A',fetcher),other=createDemoMentionsRepository('manual-delete-B',fetcher);const signal=new AbortController().signal;await repo.host(signal);await repo.delete!({id:'a',key:'a',operationId:'op'},signal);assert.deepEqual((await repo.list({enabledOnly:false},signal)).map(r=>r.id),['b']);await assert.rejects(repo.retrieve('a',{includeSourceConfig:true},signal));await assert.rejects(repo.search!('a','',{limit:5},signal));await assert.rejects(repo.delete!({id:'b',key:'b',operationId:'locked'},signal),MentionDeleteRejected);assert.equal((await other.list({enabledOnly:false},signal)).length,2);
});
test('preview delete transport carries only captured intent, never treats denied/malformed inventory as absence and distinguishes uncertainty',async()=>{
 const calls:{url:string;body:unknown}[]=[];let outcome='accepted',badRead=false;const signal=new AbortController().signal;
 const repo=createDemoMentionsRepository('transport-delete',async(url,init)=>{
  if(init?.method==='POST'){calls.push({url:String(url),body:JSON.parse(String(init.body))});if(outcome==='lost')throw new Error('Lost');return outcome==='accepted'?new Response(null,{status:204}):new Response(JSON.stringify({outcome:'rejected',message:'Denied'}),{status:403});}
  const view=new URL(String(url)).searchParams.get('view');return new Response(JSON.stringify(view==='host'?{host:{state:'ready',canManageTenant:true,canDelete:true,operationsUrl:'/demo/mentions-operations'}}:{mention_types:badRead?{}:[raw()]}));
 });await repo.host(signal);const identity={id:'a',key:'a',operationId:'delete-one'};await repo.delete!(identity,signal);assert.deepEqual(calls[0]!.body,{...identity,context:'transport-delete',kind:'delete'});outcome='rejected';await assert.rejects(repo.delete!(identity,signal),MentionDeleteRejected);outcome='lost';await assert.rejects(repo.delete!(identity,signal),e=>!(e instanceof MentionDeleteRejected));badRead=true;await assert.rejects(repo.list({enabledOnly:false},signal));assert.equal(calls.length,3);
});
