import{test}from'node:test';
import assert from'node:assert/strict';
import{skillsAuthoringForm,skillsAuthoringContent,skillsAuthoringValidation,parseSkillsAuthoringArtifact}from'../src/lib/skills-authoring.ts';
import{createDemoSkillsAuthoringHost}from'../src/lib/demo-skills-authoring.ts';
import{defaultDemoContext}from'../src/lib/demo-scope-directory.ts';
import{readFile}from'node:fs/promises';
const content={name:'appointment-planning',description:'Plan appointments',body:'# Steps',tags:['first'],required_tools:['schedule_appointment'],files:{'refs/example.md':'\n"raw" \\text\n'}};
const occurrence={artifactId:'draft-A',version:4,type:'draft_skill' as const,attemptId:'attempt-A',occurrenceId:'occurrence-A'};
test('Skill authoring normalizes only name/list delimiters while preserving raw text and rejects independent field boundaries',()=>{
 const form=skillsAuthoringForm(content);form.name='  appointment-planning  ';form.tags=' first; second, third ';form.requiredTools='schedule_appointment;lookup_customer';assert.deepEqual(skillsAuthoringContent(form),{...content,tags:['first','second','third'],required_tools:['schedule_appointment','lookup_customer']});assert.equal(skillsAuthoringValidation(form),'');
 for(const patch of[{name:'a'.repeat(65)},{description:' outer '},{description:'a'.repeat(1025)},{body:'a'.repeat(200001)},{tags:'first;first'},{tags:Array.from({length:11},(_,i)=>'tag-'+i).join(',')},{requiredTools:'schedule_appointment;schedule_appointment'}])assert.notEqual(skillsAuthoringValidation({...form,...patch}),'');
 assert.equal(skillsAuthoringValidation({...form,name:'a'.repeat(64),description:'a'.repeat(1024),body:'a'.repeat(200000)}),'');
});
test('Skill artifact hydration rejects the wrong ID or older version and clones raw file content',()=>{
 const raw={id:'draft-A',version:4,type:'draft_skill',content,state:{},persistable:true,editable:true};const result=parseSkillsAuthoringArtifact(raw,occurrence);result.content.files['refs/example.md']='local';assert.equal(raw.content.files['refs/example.md'],'\n"raw" \\text\n');assert.throws(()=>parseSkillsAuthoringArtifact({...raw,id:'B'},occurrence),/mismatched/);assert.throws(()=>parseSkillsAuthoringArtifact({...raw,version:3},occurrence),/mismatched/);assert.throws(()=>parseSkillsAuthoringArtifact({...raw,content:{...content,required_tools:[12]}},occurrence),/mismatched/);
});
test('Skill authoring service pins the fresh conversation and current context; configured reset failure never becomes demo success',async t=>{
 let response:unknown={conversationId:'fresh'};const calls:{url:URL;body:unknown}[]=[];let status=200;t.mock.method(globalThis,'fetch',async(url:string|URL|Request,options?:RequestInit)=>{calls.push({url:new URL(String(url),'https://demo.invalid'),body:options?.body?JSON.parse(String(options.body)):null});return new Response(JSON.stringify(response),{status});});const host=createDemoSkillsAuthoringHost(defaultDemoContext),signal=new AbortController().signal;
 assert.equal(await host.startNewConversation(signal),'fresh');response={conversationId:'old',text:'wrong',occurrences:[]};await assert.rejects(host.send('fresh','prompt',signal),/Wrong skill conversation/);assert.deepEqual(calls[1]!.body,{conversationId:'fresh',text:'prompt'});assert.equal(calls[1]!.url.searchParams.get('scopeId'),'customer-success');status=503;await assert.rejects(host.startNewConversation(signal),/unavailable/);assert.equal(calls.length,3);
});
test('Explicit static Skills authoring seed supports reset, same-conversation delivery and independent ID/version hydration',async t=>{
 const seed=JSON.parse(await readFile(new URL('../public/demo/skills-authoring.json',import.meta.url),'utf8'));t.mock.method(globalThis,'fetch',async()=>new Response(JSON.stringify(seed)));const host=createDemoSkillsAuthoringHost(defaultDemoContext),signal=new AbortController().signal;
 const id=await host.startNewConversation(signal),reply=await host.send(id,'Prompt',signal);assert.equal(reply.conversationId,id);assert.equal(reply.occurrences.length,1);const artifact=await host.read(reply.occurrences[0]!,signal);assert.equal(artifact.id,seed.artifact.id);assert.equal(artifact.version,seed.artifact.version);assert.equal(artifact.content.name,'appointment-planning');await assert.rejects(host.send('old-conversation','Prompt',signal),/not current/);
});
