import{test}from'node:test';
import assert from'node:assert/strict';
import{createDemoSkillsRepository}from'../src/lib/demo-skills-repository.ts';
import{defaultDemoContext}from'../src/lib/demo-scope-directory.ts';
import{SkillsDeleteError}from'../src/lib/skills-delete.ts';
test('Skill ID absence requires a definitive missing response; failed, malformed and wrong-ID reads cannot establish deletion',async t=>{
 let response=()=>Promise.resolve(new Response('',{status:404}));t.mock.method(globalThis,'fetch',()=>response());const repo=createDemoSkillsRepository(defaultDemoContext),signal=new AbortController().signal;
 assert.equal(await repo.exists('A',signal),false);response=()=>Promise.resolve(new Response('',{status:503}));await assert.rejects(repo.exists('A',signal));response=()=>Promise.resolve(new Response('{}'));await assert.rejects(repo.exists('A',signal));response=()=>Promise.resolve(new Response(JSON.stringify({detail:{id:'B',name:'other',source:'User',description:'Other',body:'',files:[],tags:[],revision:1,available:true}})));await assert.rejects(repo.exists('A',signal),/identity/);
});
test('Delete transport captures original context and stable ID while distinguishing rejection from uncertainty',async t=>{
 const calls:{url:string;body:unknown}[]=[];let status=422;t.mock.method(globalThis,'fetch',async(url:string|URL|Request,options?:RequestInit)=>{calls.push({url:String(url),body:JSON.parse(String(options?.body))});return new Response('{}',{status});});const repo=createDemoSkillsRepository(defaultDemoContext),signal=new AbortController().signal;
 await assert.rejects(repo.delete('A',signal),e=>e instanceof SkillsDeleteError&&e.outcome==='rejected');status=503;await assert.rejects(repo.delete('A',signal),e=>e instanceof SkillsDeleteError&&e.outcome==='unknown');status=200;await assert.rejects(repo.delete('A',signal),e=>e instanceof SkillsDeleteError&&e.outcome==='unknown');assert.deepEqual(calls[0]!.body,{id:'A'});assert.equal(new URL(calls[0]!.url,'https://demo.invalid').searchParams.get('scopeId'),'customer-success');
});
