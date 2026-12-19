import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createDemoMentionsRepository } from '../src/lib/demo-mentions-repository.ts';
import { MentionSaveRejected, parseMentionDetail, parseMentionsHost } from '../src/lib/mentions-repository.ts';
import { buildMentionDraft, buildMentionSaveInput } from '../src/lib/mentions-draft.ts';
const original=()=>({id:'A',key:'priority',label:'Priority',description:'Original',trigger:'@',provider_key:'static',is_enabled:false,source_config:{options:[{id:'one',name:'One'}],nested:{retained:true}},display_config:{},drawer_config:{kind:'none'},hover_config:{},enrichment_config:{}});
const signal=()=>new AbortController().signal;
test('explicit preview transport clones committed input/response/readback and never writes enabled or key',async()=>{
 let stored=original();const calls:Record<string,unknown>[]=[];
 const fetcher=(async(input:RequestInfo|URL,init?:RequestInit)=>{
  const url=new URL(String(input),'http://preview.test');
  if(init?.method==='POST') {const body=JSON.parse(String(init.body));calls.push(body);stored={...stored,...structuredClone(body.input)};return Response.json({outcome:'accepted',record:structuredClone(stored)});}
  if(url.searchParams.get('view')==='host')return Response.json({host:{state:'ready',canManageTenant:true,canUpdate:true,operationsUrl:'/demo/mentions-operations'}});
  return Response.json({detail:structuredClone(stored)});
 }) as typeof fetch;
 const repo=createDemoMentionsRepository('transport-A',fetcher);await repo.host(signal());const draft=buildMentionDraft(await repo.retrieve('A',{includeSourceConfig:true},signal()));draft.description=' Changed ';
 const result=await repo.update!({id:'A',key:'priority',operationId:'operation-1'},buildMentionSaveInput(draft),signal());result.record.description='Response mutated';
 assert.equal((await repo.retrieve('A',{includeSourceConfig:true},signal())).description,'Changed');assert.equal(stored.is_enabled,false);assert.equal(calls[0]?.context,'transport-A');assert.equal(calls[0]?.operationId,'operation-1');assert.equal('is_enabled'in(calls[0]!.input as object),false);assert.equal('key'in(calls[0]!.input as object),false);
});
test('only explicit rejection establishes not accepted; partial and unknown responses retain their distinct contracts',async()=>{
 let payload:unknown={outcome:'rejected',message:'Explicit preacceptance'},status=503;
 const fetcher=(async(input:RequestInfo|URL,init?:RequestInit)=>init?.method==='POST'?Response.json(payload,{status}):Response.json({host:{state:'ready',canManageTenant:true,canUpdate:true,operationsUrl:'/demo/mentions-operations'}})) as typeof fetch;
 const repo=createDemoMentionsRepository('outcomes-A',fetcher);await repo.host(signal());const identity={id:'A',key:'priority',operationId:'op'},input=buildMentionSaveInput(buildMentionDraft(parseMentionDetail(original(),'A')));
 await assert.rejects(repo.update!(identity,input,signal()),MentionSaveRejected);
 payload={message:'Could have committed'};await assert.rejects(repo.update!(identity,input,signal()),error=>!(error instanceof MentionSaveRejected));
 status=200;payload={outcome:'partial',record:original(),availability:'unconfirmed',message:'Availability response lost'};assert.equal((await repo.update!(identity,input,signal())).outcome,'partial');
 payload={outcome:'accepted',record:{...original(),id:'B'}};await assert.rejects(repo.update!(identity,input,signal()));
});
test('manual preview store supports independent reads/context isolation without a static asset write fallback',async()=>{
 let posts=0;const fetcher=(async(_input:RequestInfo|URL,init?:RequestInit)=>{if(init?.method==='POST')posts++;return Response.json({host:{state:'ready',canManageTenant:true,canUpdate:true},details:{A:original()}});}) as typeof fetch;
 const context='manual-'+crypto.randomUUID(),repo=createDemoMentionsRepository(context,fetcher);await repo.host(signal());const draft=buildMentionDraft(await repo.retrieve('A',{includeSourceConfig:true},signal()));draft.description='Local manual save';await repo.update!({id:'A',key:'priority',operationId:'manual'},buildMentionSaveInput(draft),signal());
 const read=await repo.retrieve('A',{includeSourceConfig:true},signal());read.sourceConfig.nested={retained:false};assert.equal((await repo.retrieve('A',{includeSourceConfig:true},signal())).description,'Local manual save');assert.deepEqual((await repo.retrieve('A',{includeSourceConfig:true},signal())).sourceConfig.nested,{retained:true});
 const other=createDemoMentionsRepository(context+'other',fetcher);await other.host(signal());assert.equal((await other.retrieve('A',{includeSourceConfig:true},signal())).description,'Original');assert.equal(posts,0);
});
test('preview write capability is explicit and operations address cannot become a live or external transport',()=>{
 assert.deepEqual(parseMentionsHost({state:'ready',canManageTenant:true}),{state:'ready',canManageTenant:true});
 for(const operationsUrl of ['https://external.invalid','//external.invalid','/api/live','/demo/\\external','/demo/ops?other=1'])assert.throws(()=>parseMentionsHost({state:'ready',canManageTenant:true,canUpdate:true,operationsUrl}));
});
