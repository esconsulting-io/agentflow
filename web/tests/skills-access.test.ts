import{test}from'node:test';
import assert from'node:assert/strict';
import{defaultDemoContext}from'../src/lib/demo-scope-directory.ts';
import{parseSkillsAccess,readDemoSkillsAccess,noSkillsPermissions}from'../src/lib/skills-access.ts';
import{createSkillsLeaveController}from'../src/lib/skills-leave.ts';
const permissions={read:true,create:true,update:true,delete:true,availability:true,authoring:true};
const access={provider_id:'demo',path:defaultDemoContext.path!.path,state:'ready',permissions};
test('Skills access requires exact trusted context and explicit booleans; unready/denied states never inherit mutation authority',()=>{
 assert.equal(parseSkillsAccess({...access,permissions:{...permissions,update:false}},defaultDemoContext).permissions.update,false);assert.deepEqual(parseSkillsAccess({...access,state:'checking'},defaultDemoContext).permissions,noSkillsPermissions());assert.equal(parseSkillsAccess({...access,permissions:{...permissions,read:false}},defaultDemoContext).state,'denied');
 assert.throws(()=>parseSkillsAccess({...access,provider_id:'foreign'},defaultDemoContext),/trusted workspace/);assert.throws(()=>parseSkillsAccess({...access,path:[]},defaultDemoContext),/trusted workspace/);assert.throws(()=>parseSkillsAccess({...access,permissions:{read:true}},defaultDemoContext),/unresolved/);
});
test('Retired access reads reject late data without substituting static demo permissions',async t=>{
 let release!:(response:Response)=>void;t.mock.method(globalThis,'fetch',()=>new Promise<Response>(resolve=>{release=resolve;}));const controller=new AbortController(),pending=readDemoSkillsAccess(defaultDemoContext,controller.signal);controller.abort();release(new Response(JSON.stringify(access)));await assert.rejects(pending,{name:'AbortError'});
});
test('Skills leave decisions admit one original owner, reject pending writes and never discard or execute against a replacement owner',async()=>{
 let owner='A',dirty=true,blocked=false,discarded=0,called=0;
 const leave=createSkillsLeaveController({owner:()=>owner,dirty:()=>dirty,blocked:()=>blocked,name:()=>owner,discard(){discarded++;dirty=false;}});
 blocked=true;assert.equal(await leave.request(()=>{called++;},null),false);assert.equal(leave.confirmation.value,null);blocked=false;
 const pending=leave.request(()=>{called++;},null);assert.equal(await leave.request(()=>{called+=10;},null),false);owner='B';await leave.decide(true);assert.equal(await pending,false);assert.equal(discarded,0);assert.equal(called,0);
 const accepted=leave.request(()=>{called++;},null);await leave.decide(true);assert.equal(await accepted,true);assert.equal(discarded,1);assert.equal(called,1);dirty=true;const retired=leave.request(()=>{called++;},null);leave.retire();assert.equal(await retired,false);assert.equal(called,1);leave.dispose();
});
