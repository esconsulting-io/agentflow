import {test} from 'node:test';
import assert from 'node:assert/strict';
import {effectScope,shallowRef} from 'vue';
import {MentionAvailabilityRejected,parseMentionDetail,type MentionsHost,type MentionsRepository,type MentionTypeDetail} from '../src/lib/mentions-repository.ts';
import {useMentionAvailability} from '../src/lib/mentions-availability.ts';
import {useMentionMutations} from '../src/lib/mentions-mutations.ts';
import {createDemoMentionsRepository} from '../src/lib/demo-mentions-repository.ts';
const raw=(id='a')=>({id,key:id,label:'Mention '+id,description:'Saved',trigger:'@',provider_key:'static',is_enabled:true,locked:false,source_config:{options:[{id:'option',name:'First'}]},display_config:{},drawer_config:{kind:'none'}});
const record=(id='a')=>parseMentionDetail(raw(id),id);
function deferred(){let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});return{promise,resolve};}
function setup(){
 const host=shallowRef<MentionsHost>({state:'ready',canManageTenant:true,canSetEnabled:true,canUpdate:true});
 const store=new Map([['a',record()],['b',record('b')]]),writes:{id:string;enabled:boolean;operationId:string}[]=[],reads:{id:string;includeSourceConfig:boolean}[]=[],accepted:{record:MentionTypeDetail;owner:MentionsRepository}[]=[];
 const control={before:async(_id:string)=>{},reject:false,lost:false,apply:true,readFailure:false,wrongIdentity:false};
 const repository:MentionsRepository={mode:'preview',contextKey:'tenant-A',async host(){return host.value;},async list(){return [...store.values()].map(r=>structuredClone(r));},async providers(){return[];},
  async retrieve(id,options){reads.push({id,...options});if(control.readFailure)throw new Error('Read unavailable');const saved=structuredClone(store.get(id)!);if(control.wrongIdentity)saved.key='another-key';return saved;},
  async setEnabled(identity,enabled){writes.push({...identity,enabled});await control.before(identity.id);if(control.reject)throw new MentionAvailabilityRejected('Rejected before acceptance');if(control.apply)store.get(identity.id)!.enabled=enabled;if(control.lost)throw new Error('Lost response');},};
 const owner=shallowRef(repository),scope=effectScope();const metadata=shallowRef<{id:string;locked:boolean}|null>(null);
 const controller=scope.run(()=>useMentionAvailability(()=>owner.value,()=>host.value,()=>metadata.value,(record,owner)=>accepted.push({record,owner})))!;
 return{host,store,writes,reads,accepted,control,repository,owner,scope,metadata,controller};
}
test('availability requires explicit capability and manager but permits locked definition availability',async()=>{
 const s=setup(),row={...record(),locked:true};for(const role of [false,null]){s.host.value={...s.host.value,canManageTenant:role};await s.controller.set(row,false);}s.host.value={...s.host.value,canManageTenant:true,canSetEnabled:false};await s.controller.set(row,false);assert.equal(s.writes.length,0);
 s.host.value={...s.host.value,canSetEnabled:true};s.metadata.value={id:'a',locked:true};await s.controller.set(row,false);assert.equal(s.writes.length,0);s.metadata.value=null;await s.controller.set(row,false);assert.equal(s.store.get('a')!.enabled,false);assert.equal(s.accepted.length,1);s.scope.stop();
});
test('independent row intents retain their own busy state, captured ID and cloned confirmation',async()=>{
 const s=setup(),a=deferred(),b=deferred();s.control.before=id=>id==='a'?a.promise:b.promise;const runA=s.controller.set(record(),false),runB=s.controller.set(record('b'),false);
 assert.equal(s.controller.displayed(record()),false);assert.equal(s.controller.lockedId('a'),true);assert.equal(s.controller.lockedId('b'),true);await s.controller.set(record(),false);assert.equal(s.writes.length,2);
 b.resolve();await runB;assert.equal(s.controller.lockedId('a'),true);assert.equal(s.controller.lockedId('b'),false);assert.equal(s.accepted[0]!.record.id,'b');a.resolve();await runA;assert.equal(s.controller.locked,false);s.store.get('a')!.label='Changed elsewhere';assert.notEqual(s.accepted[1]!.record.label,'Changed elsewhere');assert.deepEqual(s.reads,[{id:'b',includeSourceConfig:false},{id:'a',includeSourceConfig:false}]);s.scope.stop();
});
test('void acknowledgement waits for readback and adopts saved enabled even when it differs from intent',async()=>{
 const s=setup();s.control.apply=false;await s.controller.set(record(),false);assert.equal(s.accepted[0]!.record.enabled,true);assert.equal(s.controller.entry(record()),undefined);assert.equal(s.controller.locked,false);s.scope.stop();
});
test('definite rejection rolls display back; an explicit retry captures a fresh operation',async()=>{
 const s=setup();s.control.reject=true;await s.controller.set(record(),false);assert.equal(s.controller.displayed(record()),true);assert.equal(s.controller.entry(record())?.phase,'error');assert.equal(s.accepted.length,0);assert.equal(s.reads.length,0);s.control.reject=false;await s.controller.retry(record());assert.equal(s.writes.length,2);assert.notEqual(s.writes[0]!.operationId,s.writes[1]!.operationId);assert.equal(s.accepted[0]!.record.enabled,false);assert.equal(s.controller.entry(record()),undefined);s.scope.stop();
});
test('lost applied response and failed checks remain locked without replaying a write',async()=>{
 const s=setup();s.control.lost=true;await s.controller.set(record(),false);const operation=s.controller.entry(record())!.operationId;assert.equal(s.store.get('a')!.enabled,false);assert.equal(s.controller.entry(record())?.phase,'unconfirmed');s.control.readFailure=true;await s.controller.check(record());assert.equal(s.controller.entry(record())?.operationId,operation);assert.equal(s.controller.locked,true);s.control.readFailure=false;await s.controller.check(record());assert.equal(s.controller.locked,false);assert.equal(s.writes.length,1);assert.equal(s.accepted[0]!.record.enabled,false);s.scope.stop();
});
test('unapplied unknown and wrong-identity checks never fabricate confirmation or replay',async()=>{
 const s=setup();s.control.lost=true;s.control.apply=false;await s.controller.set(record(),false);s.control.wrongIdentity=true;await s.controller.check(record());assert.equal(s.accepted.length,0);assert.equal(s.controller.locked,true);s.control.wrongIdentity=false;await s.controller.check(record());assert.equal(s.accepted[0]!.record.enabled,true);assert.equal(s.controller.locked,false);assert.equal(s.writes.length,1);s.scope.stop();
});
test('same-ID replacement repository cannot receive retired completion, while origin journal can reconcile',async()=>{
 const s=setup(),held=deferred();s.control.before=()=>held.promise;const run=s.controller.set(record(),false);const origin=s.owner.value;
 s.owner.value={...origin,contextKey:'tenant-B'};assert.equal(s.controller.entry(record()),undefined);held.resolve();await run;assert.equal(s.accepted.length,0);assert.equal(s.reads.length,0);assert.equal(s.controller.locked,false);
 s.owner.value=origin;assert.equal(s.controller.entry(record())?.phase,'unconfirmed');await s.controller.check(record());assert.equal(s.accepted[0]!.owner,origin);assert.equal(s.accepted[0]!.record.enabled,false);assert.equal(s.writes.length,1);s.scope.stop();
});
test('scope disposal prevents a late write from publishing or starting follow-up reads',async()=>{
 const s=setup(),held=deferred();s.control.before=()=>held.promise;const run=s.controller.set(record(),false);s.scope.stop();held.resolve();await run;assert.equal(s.accepted.length,0);assert.equal(s.reads.length,0);
});
test('metadata and availability share a same-record conflict gate while metadata payload preserves confirmed availability',async()=>{
 const s=setup(),held=deferred(),scope=effectScope();let metadataWrites=0;
 s.repository.update=async(identity,input)=>{metadataWrites++;const saved=s.store.get(identity.id)!;Object.assign(saved,{description:input.description});return{outcome:'accepted',record:structuredClone(saved)};};
 let availability!:ReturnType<typeof useMentionAvailability>;
 const mutations=scope.run(()=>useMentionMutations(()=>s.repository,()=>s.host.value,()=>{},id=>availability.lockedId(id)))!;
 availability=scope.run(()=>useMentionAvailability(()=>s.repository,()=>s.host.value,()=>mutations.view?{id:mutations.view.baseline.id,locked:mutations.locked}:null,()=>{}))!;
 mutations.open(record());mutations.change({...mutations.view!.draft,description:'Metadata only'});s.control.before=()=>held.promise;
 const run=availability.set(record(),false);assert.equal(mutations.locked,true);mutations.clear();await mutations.save();assert.equal(mutations.view!.draft.description,'Metadata only');assert.equal(metadataWrites,0);held.resolve();await run;assert.equal(mutations.locked,false);await mutations.save();assert.equal(metadataWrites,1);assert.equal(s.store.get('a')!.enabled,false);assert.equal(mutations.view,null);scope.stop();s.scope.stop();
});
test('manual preview availability persists locked saved state independently and preserves its configuration',async()=>{
 const saved={...raw(),locked:true};const asset={host:{state:'ready',canManageTenant:true,canSetEnabled:true},mention_types:[saved],providers:[],details:{a:saved}};
 const repo=createDemoMentionsRepository('manual-availability-unit',async()=>new Response(JSON.stringify(asset),{status:200}));await repo.host(new AbortController().signal);await repo.setEnabled!({id:'a',key:'a',operationId:'one'},false,new AbortController().signal);const confirmed=await repo.retrieve('a',{includeSourceConfig:true},new AbortController().signal);assert.equal(confirmed.enabled,false);assert.deepEqual(confirmed.sourceConfig,saved.source_config);assert.equal((await repo.list({enabledOnly:false},new AbortController().signal))[0]!.enabled,false);
});
test('preview transport carries availability intent only and distinguishes explicit rejection from uncertainty',async()=>{
 const calls:{body:any;url:string}[]=[];let outcome='accepted';const repo=createDemoMentionsRepository('transport-A',async(url,init)=>{
  if(init?.method!=='POST')return new Response(JSON.stringify({host:{state:'ready',canManageTenant:true,canSetEnabled:true,operationsUrl:'/demo/mentions-operations'}}));
  calls.push({body:JSON.parse(String(init.body)),url:String(url)});if(outcome==='lost')throw new Error('Lost');return outcome==='accepted'?new Response(null,{status:204}):new Response(JSON.stringify({outcome:'rejected',message:'Denied'}),{status:403});
 });await repo.host(new AbortController().signal);const identity={id:'a',key:'a',operationId:'op-one'};await repo.setEnabled!(identity,false,new AbortController().signal);assert.deepEqual(calls[0]!.body,{...identity,context:'transport-A',kind:'availability',enabled:false});outcome='rejected';await assert.rejects(repo.setEnabled!(identity,false,new AbortController().signal),MentionAvailabilityRejected);outcome='lost';await assert.rejects(repo.setEnabled!(identity,false,new AbortController().signal),error=>!(error instanceof MentionAvailabilityRejected));assert.equal(calls.length,3);
});
