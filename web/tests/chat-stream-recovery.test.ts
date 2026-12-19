import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkChatRepository} from '../src/lib/sdk-chat-repository.ts';
import {createLiveChat} from '../src/lib/live-chat.ts';
import {sdkChatApi,savedChatId} from './fixtures/sdk-chat-api.ts';

test('a detached response retries a rejected chat cursor and replaces transient entries with canonical snapshots',async()=>{
 const wire=sdkChatApi(),messageId='recovery-message',answerId='answer-'+messageId,runId='run-'+messageId;
 wire.messages.get(savedChatId)![1]!.artifact_refs=[{artifact_id:'recovered-report',artifact_type:'report',title:'Report'}];wire.artifacts.set('recovered-report',{id:'recovered-report',conversation_id:savedChatId,artifact_type:'report',content:{content:'Initial report'},state:{stream_status:'executing'}});
 wire.answer('Recovered answer');wire.events([{type:'delta',call_id:'root-call',root_call_id:'root-call',seq:1,event_id:'root-call:1',content:'Recovered '}]);
 const messages=[...wire.messages.get(savedChatId)!,{id:messageId,role:'user',content:'Recover this response'},{id:answerId,role:'assistant',content:'Recovered ',status:'running'}];
 const snapshot=(active:boolean,seq:number)=>({type:'conversation_snapshot',conversation_id:savedChatId,seq,content:{conversation:{...wire.conversations.get(savedChatId),has_active_generation:active},messages:messages.map(row=>row.id===answerId?{...row,content:active?'Recovered ':'Recovered answer',status:active?'running':'completed',display_metadata:{artifact_partials:[{artifact_id:'recovered-report',artifact_type:'report',content:{title:'Report',content:active?'Recovered live section':'Final streamed section'}}]}}:row),parts:[],runs:[{id:runId,conversation_id:savedChatId,message_id:messageId,status:active?'running':'completed',done:!active}],markers:[],is_active:active,active_run_ids:active?[runId]:[],cursor:{max_seq:seq,conversation_replay_version:1}}});
 wire.recovery([snapshot(true,3),snapshot(false,4)]);
 const recoveryCursors:(string|null)[]=[];
 const fetcher:typeof fetch=(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);
  if(url.pathname.endsWith('/stream')){
   const cursor=url.searchParams.get('cursor')??new Headers(init?.headers).get('last-event-id');
   recoveryCursors.push(cursor);
   if(cursor)return Promise.resolve(Response.json({detail:'Invalid conversation stream cursor'},{status:400}));
  }
  return wire.fetcher(input,init);
 };
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });
 const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:fetcher});let chat:ReturnType<typeof createLiveChat>;const histories:{id:string;text:string}[][]=[],bodies:string[]=[];
 chat=createLiveChat(repository,()=>{if(chat?.active)histories.push(chat.active.entries.map(({id,text})=>({id,text})));const body=chat?.active?.artifact?.value?.content;if(body&&typeof body==='object'&&'content'in body&&typeof body.content==='string')bodies.push(body.content);},()=>messageId);
 try{await chat.load();await chat.openArtifact(chat.active!.entries.flatMap(row=>row.artifacts??[])[0]!);wire.artifacts.set('recovered-report',{id:'recovered-report',conversation_id:savedChatId,artifact_type:'report',content:{content:'Saved final report'},state:{stream_status:'complete'}});await chat.send('Recover this response');assert.deepEqual(recoveryCursors,['root-call:1',null]);assert.equal(wire.calls.filter(x=>x.method==='GET'&&x.path.endsWith('/stream')).length,1);const canonical=histories.filter(rows=>rows.some(row=>row.id===answerId));assert(canonical.some(rows=>rows.some(row=>row.id===answerId&&row.text==='Recovered ')));assert(canonical.every(rows=>!rows.some(row=>row.id===messageId+':response')));assert.equal(chat.active?.active,false);assert.equal(chat.active?.entries.filter(row=>row.text==='Recovered answer').length,1);assert.equal(wire.calls.filter(x=>x.method==='POST'&&x.path.endsWith('/chat')).length,1);assert(bodies.includes('Recovered live section'));assert(bodies.includes('Final streamed section'));}finally{chat.dispose();repository.retire();}
});
