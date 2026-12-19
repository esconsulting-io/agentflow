import { test } from 'node:test';
import assert from 'node:assert/strict';
import { effectScope } from 'vue';
import { useMentionMutations, mentionMetadata } from '../src/lib/mentions-mutations.ts';
import { MentionSaveRejected, parseMentionDetail, type MentionsRepository, type MentionTypeDetail, type MentionUpdateInput } from '../src/lib/mentions-repository.ts';
const raw=(description='Original')=>({id:'A',key:'priority',label:'Priority',description,trigger:'@',provider_key:'static',is_enabled:true,source_config:{options:[{id:'one',name:'One'}]},display_config:{},hover_config:{},enrichment_config:{},drawer_config:{kind:'none'}});
const record=(description='Original')=>parseMentionDetail(raw(description),'A');
function deferred<T>(){let resolve!:(value:T)=>void;let reject!:(reason:Error)=>void;const promise=new Promise<T>((done,fail)=>{resolve=done;reject=fail;});return{promise,resolve,reject};}
function setup(){
 let stored=record();const writes:{id:string;key:string;operationId:string;input:MentionUpdateInput}[]=[],accepted:MentionTypeDetail[]=[];
 const repo:MentionsRepository={mode:'preview',contextKey:'tenant-A/product-P/scope-S',async host(){return{state:'ready',canManageTenant:true,canUpdate:true};},async list(){return[];},async providers(){return[];},async retrieve(){return structuredClone(stored);},async update(identity,input){writes.push({...identity,input:structuredClone(input)});stored=parseMentionDetail({...raw(),is_enabled:stored.enabled,...structuredClone(input)},identity.id);return{outcome:'accepted',record:structuredClone(stored)};}};
 let owner=repo;const scope=effectScope(),controller=scope.run(()=>useMentionMutations(()=>owner,()=>({state:'ready',canManageTenant:true,canUpdate:true}),value=>accepted.push(value)))!;
 controller.open(stored);controller.change({...controller.view!.draft,description:'Changed'});
 return{repo,controller,writes,accepted,scope,get stored(){return structuredClone(stored);},set stored(value:MentionTypeDetail){stored=structuredClone(value);},owner(value:MentionsRepository){owner=value;}};
}
test('save captures immutable identity and only accepts independently retrieved state, preserving current enabled',async()=>{
 const s=setup(),read=deferred<MentionTypeDetail>();s.stored={...s.stored,enabled:false};s.repo.retrieve=()=>read.promise;
 const save=s.controller.save();await Promise.resolve();assert.equal(s.controller.view?.phase,'checking');assert.equal(s.accepted.length,0);assert.equal(s.controller.locked,true);assert.equal(s.controller.cancel(),false);
 assert.equal(s.writes[0]?.id,'A');assert.equal(s.writes[0]?.key,'priority');assert.ok(s.writes[0]?.operationId);assert.equal('is_enabled'in s.writes[0]!.input,false);assert.equal('key'in s.writes[0]!.input,false);
 const independent={...record('Changed'),enabled:false};read.resolve(independent);await save;independent.description='Outside mutation';assert.equal(s.controller.view,null);assert.equal(s.accepted[0]?.description,'Changed');assert.equal(s.accepted[0]?.enabled,false);assert.equal(s.stored.enabled,false);s.scope.stop();
});
test('confirmed rejection retains draft and permits one new explicit retry; unknown errors require a check',async()=>{
 const s=setup();s.repo.update=async()=>{throw new MentionSaveRejected('Rejected before acceptance');};await s.controller.save();assert.equal(s.controller.view?.phase,'error');assert.equal(s.controller.view?.draft.description,'Changed');assert.equal(s.controller.canSave,true);
 s.repo.update=async()=>{throw new Error('Lost response');};await s.controller.save();const operation=s.controller.view?.operation;assert.equal(s.controller.view?.phase,'unconfirmed');assert.ok(operation?.operationId);assert.equal(s.controller.canSave,false);s.controller.clear();assert.equal(s.controller.view?.operation,operation);assert.equal(s.controller.view?.draft.description,'Changed');
 s.repo.retrieve=async()=>{throw new Error('Read denied');};await s.controller.check();assert.equal(s.controller.view?.phase,'unconfirmed');assert.match(s.controller.view!.message,/Couldn’t check/);assert.equal(s.controller.view?.operation,operation);s.scope.stop();
});
test('partial accepted metadata is retained and reconciled without another write',async()=>{
 const s=setup();let count=0;s.repo.update=async()=>{count++;s.stored=record('Changed');return{outcome:'partial',record:s.stored,availability:'unconfirmed',message:'Secondary failure'};};await s.controller.save();assert.equal(s.controller.view?.phase,'partial');assert.equal(s.controller.view?.accepted?.description,'Changed');assert.equal(s.controller.locked,true);await s.controller.save();assert.equal(count,1);await s.controller.check();assert.equal(s.controller.view,null);assert.equal(s.accepted[0]?.description,'Changed');assert.equal(count,1);s.scope.stop();
});
test('unknown unapplied check restores a safe retry without replaying metadata or enabled',async()=>{
 const s=setup();s.repo.update=async()=>{throw new Error('Unknown');};await s.controller.save();s.stored={...record(),enabled:false};await s.controller.check();assert.equal(s.controller.view?.phase,'error');assert.equal(s.controller.view?.operation,null);assert.equal(s.controller.view?.baseline.enabled,false);assert.equal(s.controller.view?.draft.description,'Changed');assert.equal(s.controller.canSave,true);assert.equal(s.writes.length,0);s.scope.stop();
});
test('readback difference needs explicit review and preserves a complete saved object',async()=>{
 const s=setup();s.repo.update=async()=>({outcome:'accepted',record:record('Response hint')});s.repo.retrieve=async()=>record('Authoritative normalized');await s.controller.save();assert.equal(s.controller.view?.phase,'different');assert.equal(s.controller.view?.draft.description,'Changed');assert.equal(s.accepted.length,0);assert.equal(s.controller.view?.saved?.description,'Authoritative normalized');s.controller.useSaved();assert.equal(s.accepted[0]?.description,'Authoritative normalized');assert.equal(s.controller.view,null);s.scope.stop();
});
test('wrong ID, wrong immutable key, or missing source readback stays unconfirmed',async()=>{
 for(const patch of [{id:'B'},{key:'other'},{sourceConfigAvailable:false}]){const s=setup();s.repo.retrieve=async()=>({...record('Changed'),...patch});await s.controller.save();assert.equal(s.controller.view?.phase,'unconfirmed');assert.equal(s.accepted.length,0);assert.equal(s.controller.view?.draft.description,'Changed');s.scope.stop();}
});
test('late operation completion cannot publish into a new repository context or selection',async()=>{
 const s=setup(),held=deferred<{outcome:'accepted';record:MentionTypeDetail}>();s.repo.update=()=>held.promise;const saving=s.controller.save();const oldOperation=s.controller.view!.operation;
 s.controller.reset();s.owner({...s.repo,contextKey:'tenant-B'});s.controller.open({...record(),label:'B record'});held.resolve({outcome:'accepted',record:record('Old A completed')});await saving;assert.equal(s.accepted.length,0);assert.equal(s.controller.view?.baseline.label,'B record');assert.equal(s.controller.view?.operation,null);assert.equal(oldOperation?.contextKey,'tenant-A/product-P/scope-S');assert.deepEqual(mentionMetadata(record()).description,'Original');s.controller.cancel();s.owner(s.repo);s.controller.open(record());assert.equal(s.controller.view?.phase,'unconfirmed');assert.equal(s.controller.view?.accepted?.description,'Old A completed');s.repo.retrieve=async()=>record('Old A completed');await s.controller.check();assert.equal(s.accepted[0]?.description,'Old A completed');s.scope.stop();
});
test('checked baseline refreshes independent availability and untouched opaque config while keeping actual edits',async()=>{
 const s=setup();s.repo.update=async()=>({outcome:'accepted',record:record('Response hint')});s.repo.retrieve=async()=>({...record('Normalized'),enabled:false,displayConfig:{newDisplay:true},sourceConfig:{options:[{id:'one',name:'One'}],opaque:'new'}});
 await s.controller.save();s.controller.continueEditing();assert.equal(s.controller.view?.draft.description,'Changed');assert.equal(s.controller.view?.draft.enabled,false);assert.deepEqual(s.controller.view?.draft.displayConfig,{newDisplay:true});assert.equal(s.controller.view?.draft.sourceConfig.opaque,'new');assert.equal(s.controller.canSave,true);s.scope.stop();
});
