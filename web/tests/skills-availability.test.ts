import{test}from'node:test';
import assert from'node:assert/strict';
import{defaultDemoContext}from'../src/lib/demo-scope-directory.ts';
import{skillsAvailabilityTarget,skillsAvailabilityBinding,skillsAvailabilityPolicy,applySkillsAvailability,SkillsAvailabilityError}from'../src/lib/skills-availability.ts';
import{createDemoSkillsRepository}from'../src/lib/demo-skills-repository.ts';
const target=skillsAvailabilityTarget(defaultDemoContext);
const policy=(bindings:unknown[])=>({provider_id:target.provider_id,path:target.path,config:{},sources:[],tool_decisions:[],resource_bindings:bindings,resource_decisions:[]});
const binding=(id:string,enabled:boolean,level=0)=>({id:null,...target.path[level]!,resource_type:'skill',resource_id:id,binding_action:'remove',binding_document:{enabled},inheritance_policy:'inherit',included_external_scope_ids:[],excluded_external_scope_ids:[],created_at:null,updated_at:null});

test('Skills availability keeps exact trusted provider/path and original stable identity in a scoped binding',()=>{
 const command=skillsAvailabilityBinding(target,'A',false);target.path[0]!.scope_id='changed-later';assert.equal(command.path[0]!.scope_id,'atlas');target.path[0]!.scope_id='atlas';assert.equal(command.resource_id,'A');assert.equal(command.binding_action,'remove');assert.deepEqual(command.binding_document,{enabled:false});assert.equal(command.provider,'demo');assert.equal(command.scope_type,'department');assert.equal(command.scope_id,'customer-success');
 assert.throws(()=>skillsAvailabilityBinding({...target,path:[],scope_type:'tenant',scope_id:''},'A',false),/trusted scoped target/);
 assert.throws(()=>skillsAvailabilityTarget({...defaultDemoContext,path:{...defaultDemoContext.path!,scope:{...defaultDemoContext.path!.scope,scope_id:'unrelated'}}}),/path|scope|workspace/i);
});
test('Skills effective policy resolves ID/name aliases in order, explicit boolean before action, provenance, and rejects foreign paths',()=>{
 const parsed=skillsAvailabilityPolicy(policy([binding('appointment',false),binding('A',true),binding('B',false,1)]),target);
 const records=applySkillsAvailability([{id:'A',name:'appointment',available:false},{id:'B',name:'other',available:true},{id:'C',name:'default',available:true}],parsed,target);
 assert.equal(records[0]!.available,true);assert.equal((records[0] as typeof records[0]&{scopeTone:string}).scopeTone,'warning');assert.equal(records[1]!.available,false);assert.equal((records[1] as typeof records[1]&{scopeTone:string}).scopeTone,'info');assert.equal(records[2]!.available,true);
 assert.throws(()=>skillsAvailabilityPolicy({...policy([]),provider_id:'foreign'},target),/does not match/);
 assert.throws(()=>skillsAvailabilityPolicy(policy([{...binding('A',false),scope_id:'foreign'}]),target),/outside the authorized path/);
});
test('Skills availability classifies known rejection separately from an uncertain response and does not infer readback',async t=>{
 let response=()=>Promise.resolve(new Response('{}',{status:422}));t.mock.method(globalThis,'fetch',()=>response());const repository=createDemoSkillsRepository(defaultDemoContext),signal=new AbortController().signal;
 await assert.rejects(repository.setEnabled('A',false,signal),e=>e instanceof SkillsAvailabilityError&&e.outcome==='rejected');
 response=()=>Promise.resolve(new Response('{}',{status:503}));await assert.rejects(repository.upsertBinding(skillsAvailabilityBinding(target,'A',false),signal),e=>e instanceof SkillsAvailabilityError&&e.outcome==='unknown');
 response=()=>Promise.resolve(new Response('{}'));await assert.rejects(repository.setEnabled('A',false,signal),e=>e instanceof SkillsAvailabilityError&&e.outcome==='unknown');
});
