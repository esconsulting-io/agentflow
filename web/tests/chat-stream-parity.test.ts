import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkChatRepository} from '../src/lib/sdk-chat-repository.ts';
import type {ChatEntry} from '../src/lib/live-chat.ts';
import {sdkChatApi,savedChatId} from './fixtures/sdk-chat-api.ts';
import {rootId} from './fixtures/sdk-agents-api.ts';
import {liveChatStreamContract} from './fixtures/live-chat-stream-contract.ts';

async function stream(events=liveChatStreamContract){
 const wire=sdkChatApi();wire.events(events);
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });
 const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:wire.fetcher}),signal=new AbortController().signal;
 const updates:(ChatEntry&{progress?:Record<string,unknown>;partial?:Record<string,unknown>})[]=[];
 try{await repository.list(signal);await repository.send(savedChatId,'Read my notes',{messageId:'parity-message',agentId:rootId,create:false,signal},entry=>updates.push(entry),()=>{});return updates;}finally{repository.retire();}
}
test('live stream parity retains the latest tool progress and partial result without mixing them into answer text',async()=>{
 const updates=await stream(),live=updates.filter(x=>x.id==='tool-call'&&x.status==='pending').at(-1);
 assert.equal(live?.progress?.status,'Summarizing notes');assert.equal(live?.partial?.text,'Latest visible result');
 assert.equal(updates.filter(x=>x.kind==='assistant').some(x=>/Summarizing notes|visible result/.test(x.text)),false);
 const completed=updates.findLast(x=>x.id==='tool-call');assert.equal(completed?.status,'completed');assert.equal(completed?.progress,undefined);assert.equal(completed?.partial,undefined);
});
test('live stream parity treats a root start as Main and preserves the call start name through a display-only end',async()=>{
 const updates=await stream();assert.equal(updates.some(x=>x.kind==='agent'&&x.id==='root-call'),false);
 assert.equal(updates.findLast(x=>x.id==='tool-call')?.name,'read_notes');
 assert(updates.some(x=>x.kind==='assistant'&&x.artifacts?.some(a=>a.id==='report-live')));
});
test('live stream parity retains called-agent input and accumulated text across duplicate frames and completion',async()=>{
 const child={call_id:'child-call',parent_call_id:'root-call',root_call_id:'root-call'},delta={...child,type:'delta',seq:3,content:'Partial child reply'};
 const updates=await stream([
  liveChatStreamContract[0]!,{...child,type:'start',seq:2,content:{name:'NotesAgent',role:'sub_agent',input:{goal:'Review notes'}}},delta,delta,
  {...child,type:'end',seq:4,content:{result:'Complete child reply',duration:1},metadata:{role:'sub_agent',display_name:'Notes finished'}},
  {type:'end',call_id:'root-call',root_call_id:'root-call',seq:5,content:{role:'agent',result:'Done'}},
 ]);
 const partial=updates.find(x=>x.id==='child-call'&&x.text==='Partial child reply'),completed=updates.findLast(x=>x.id==='child-call');
 assert.equal(partial?.input,JSON.stringify({goal:'Review notes'},null,2));assert.equal(partial?.name,'NotesAgent');
 assert.equal(completed?.text,'Complete child reply');assert.equal(completed?.name,'NotesAgent');assert.equal(completed?.input,partial?.input);assert.equal(completed?.kind,'agent');
});
test('an existing text marker does not replace the later live artifact body and title',async()=>{
 const root={call_id:'root-call',root_call_id:'root-call'};
 const updates=await stream([liveChatStreamContract[0]!,{...root,type:'delta',seq:2,content:'<artifact-marker type="report" id="report-live" stream_status="executing" />'},
  {...root,type:'delta',seq:3,content:{type:'artifact_result_delta',artifact_id:'report-live',artifact_type:'report',conversation_id:savedChatId,content:{title:'Updated report',content_preview:'Latest section.'}},metadata:{content_type:'artifact_result_delta',live_output:true}},
  {...root,type:'delta',seq:4,content:{type:'artifact_progress',artifact_id:'report-live',artifact_type:'report',status:'Saving the report'}},
  {...root,type:'end',seq:5,content:{role:'agent',result:'Done'}},
 ]);
 const ref=updates.findLast(row=>row.status==='pending'&&row.artifacts?.some(item=>item.id==='report-live'))?.artifacts?.find(item=>item.id==='report-live');
 assert.equal(ref?.title,'Updated report');assert.deepEqual(ref?.update?.content,{title:'Updated report',content_preview:'Latest section.'});
});

test('live artifact cards use the server preview title and state status label through completion', async () => {
 const root={call_id:'root-call',root_call_id:'root-call'};
 const artifactId='art_renewal_email';
 const marker=(status:string)=>`<artifact-marker type="draft_email" id="${artifactId}" stream_status="${status}" />`;
 const reply='Here is the renewal email. '+marker('executing')+marker('complete');
 const updates=await stream([
  {...root,type:'start',seq:1,content:{role:'agent'}},
  {...root,type:'delta',seq:2,content:'Here is the renewal email. '+marker('executing')},
  {...root,type:'delta',seq:3,content:{type:'artifact_result_delta',artifact_id:artifactId,artifact_type:'draft_email',
   conversation_id:savedChatId,content:{subject:'Renewal follow-up'},preview:{title:'Renewal follow-up email'},
   state:{status_label:'Draft ready for review'}}},
  {...root,type:'delta',seq:4,content:marker('complete')},
  {...root,type:'end',seq:5,content:{role:'agent',result:reply}},
 ]);
 const ref=updates.findLast(entry=>entry.kind==='assistant')?.artifacts?.find(item=>item.id===artifactId);
 assert.deepEqual([ref?.title,ref?.statusLabel,ref?.state],['Renewal follow-up email','Draft ready for review','ready']);
});

test('delayed result and progress events cannot roll back the latest artifact metadata', async () => {
 const root={call_id:'root-call',root_call_id:'root-call'};
 const identity={artifact_id:'art_forecast',artifact_type:'report'};
 const result=(seq:number,title:string,statusLabel:string)=>({...root,type:'delta',seq,content:{
  ...identity,type:'artifact_result_delta',conversation_id:savedChatId,
  preview:{title},state:{status_label:statusLabel},content:{content:title},
 }});
 const progress=(seq:number,status:string)=>({...root,type:'delta',seq,content:{...identity,type:'artifact_progress',status}});
 const marker='<artifact-marker type="report" id="art_forecast" stream_status="executing" />';
 const updates=await stream([
  {...root,type:'delta',seq:1,content:marker},
  result(5,'Pilot forecast','Pilot ready'),progress(7,'Checking the forecast'),result(4,'Old outline','Preparing outline'),
  result(6,'Launch forecast','Draft ready'),
  progress(6,'Writing draft'),
  {...root,type:'end',seq:8,content:{role:'agent',result:marker}},
 ]);
 const ref=updates.findLast(entry=>entry.kind==='assistant'&&entry.status==='pending')?.artifacts?.[0];
 assert.deepEqual([ref?.title,ref?.statusLabel,ref?.progressLabel,ref?.update?.seq],
  ['Launch forecast','Draft ready','Checking the forecast',6]);
});
