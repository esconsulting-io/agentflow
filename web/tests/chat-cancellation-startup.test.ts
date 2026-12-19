import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkChatRepository} from '../src/lib/sdk-chat-repository.ts';
import {runCancellationPath, sdkChatApi,savedChatId} from './fixtures/sdk-chat-api.ts';
import {rootId} from './fixtures/sdk-agents-api.ts';
type Wire=ReturnType<typeof sdkChatApi>;
function setup(cancel?:(wire:Wire,path:string,attempt:number)=>Response|null){
 const wire=sdkChatApi(),paths:string[]=[];
 const fetcher:typeof fetch=async(input,init)=>{const path=new URL(String(input)).pathname;if(path.includes('/cancel')){paths.push(path);const response=cancel?.(wire,path,paths.length);if(response)return response;}return wire.fetcher(input,init);};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });
 return{wire,paths,repository:createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:fetcher}),signal:new AbortController().signal};
}
test('Stop uses the exact persisted request run without waiting for a first text frame',async()=>{
 const {wire,paths,repository,signal}=setup();wire.hold(true);await repository.list(signal);let stop!:(()=>Promise<void>),ready!:()=>void;const controlled=new Promise<void>(resolve=>{ready=resolve;});
 const sending=repository.send(savedChatId,'Hold text',{messageId:'startup-message',agentId:rootId,create:false,signal},()=>{},value=>{stop=value;ready();});void sending.catch(()=>{});await controlled;await wire.streamStarted;const stopping=stop();void stopping.catch(()=>{});
 try{await new Promise<void>(resolve=>setImmediate(resolve));assert.deepEqual(paths,[runCancellationPath('run-startup-message')]);await stopping;assert.equal((await sending).conversation.active,false);}finally{wire.releaseFirstFrame();repository.retire();await Promise.allSettled([sending,stopping]);}
});
test('the specific Core cancellation-handle readiness conflict stays pending until the same run can stop',async()=>{
 const {wire,paths,repository,signal}=setup((_wire,_path,attempt)=>attempt===1?Response.json({detail:"Conversation run 'startup-run' does not have a cancellation handle yet"},{status:409}):null);
 wire.conversations.get(savedChatId)!.has_active_generation=true;wire.runs.set(savedChatId,[{id:'startup-run',conversation_id:savedChatId,message_id:'startup-message',status:'running',done:false}]);
 try{await repository.list(signal);assert.equal((await repository.cancel!(savedChatId,'startup-run',signal)).conversation.active,false);assert.deepEqual(paths,[runCancellationPath('startup-run'),runCancellationPath('startup-run')]);}finally{repository.retire();}
});
test('a terminal saved run reconciles a completion conflict without another cancellation request',async()=>{
 const {wire,paths,repository,signal}=setup((value)=>{value.conversations.get(savedChatId)!.has_active_generation=false;Object.assign(value.runs.get(savedChatId)![0]!,{status:'completed',done:true});return Response.json({detail:"Conversation run 'finished-run' is already completed and cannot be cancelled"},{status:409});});
 wire.conversations.get(savedChatId)!.has_active_generation=true;wire.runs.set(savedChatId,[{id:'finished-run',conversation_id:savedChatId,message_id:'finished-message',status:'running',done:false}]);
 try{await repository.list(signal);assert.equal((await repository.cancel!(savedChatId,'finished-run',signal)).conversation.active,false);assert.deepEqual(paths,[runCancellationPath('finished-run')]);}finally{repository.retire();}
});
test('a cancelled run still waits for its confirmed cancellation receipt',async()=>{
 const {wire,paths,repository,signal}=setup();
 wire.conversations.get(savedChatId)!.has_active_generation=true;
 wire.runs.set(savedChatId,[{id:'draining-run',conversation_id:savedChatId,message_id:'draining-message',status:'running',done:false}]);
 wire.cancelPending();wire.terminalOnCancel();
 try{
  await repository.list(signal);
  const result=await repository.cancel!(savedChatId,'draining-run',signal);
  assert.equal(result.conversation.active,false);
  assert.deepEqual(paths,Array(2).fill(runCancellationPath('draining-run')));
 }finally{repository.retire();}
});
test('a pending receipt from a different run cannot confirm Stop',async()=>{
 const {wire,repository,signal}=setup(()=>Response.json({
  success:true,fully_cancelled:false,retryable:true,status:'cancellation_requested',run_id:'different-run',
 }));
 wire.conversations.get(savedChatId)!.has_active_generation=true;
 wire.runs.set(savedChatId,[{id:'target-run',conversation_id:savedChatId,message_id:'target-message',status:'running',done:false}]);
 try{
  await repository.list(signal);
  await assert.rejects(repository.cancel!(savedChatId,'target-run',signal),/receipt did not match/);
 }finally{repository.retire();}
});
test('a retained receipt for another root cannot confirm Stop after the target finishes',async()=>{
 const {wire,paths,repository,signal}=setup(value=>{
  value.conversations.get(savedChatId)!.has_active_generation=false;
  Object.assign(value.runs.get(savedChatId)![0]!,{status:'completed',done:true});
  return Response.json({
   detail:"Conversation run 'target-run' is already completed and cannot be cancelled",
   cancellation_receipt:{protocol:'retained_run_v1',run_id:'target-run',conversation_id:savedChatId,
    message_id:'target-message',root_call_id:'different-root',status:'STOPPED',confirmed:true},
  },{status:409});
 });
 wire.conversations.get(savedChatId)!.has_active_generation=true;
 wire.runs.set(savedChatId,[{id:'target-run',conversation_id:savedChatId,message_id:'target-message',
  root_call_id:'target-root',status:'running',done:false}]);
 try{
  await repository.list(signal);
  await assert.rejects(repository.cancel!(savedChatId,'target-run',signal),/receipt did not match/);
  assert.deepEqual(paths,[runCancellationPath('target-run')]);
 }finally{repository.retire();}
});
test('an unrelated active-run conflict is surfaced without repeating the cancellation write',async()=>{
 const {wire,paths,repository,signal}=setup(()=>Response.json({detail:'A different conflict needs attention'},{status:409}));
 wire.conversations.get(savedChatId)!.has_active_generation=true;wire.runs.set(savedChatId,[{id:'conflict-run',conversation_id:savedChatId,message_id:'conflict-message',status:'running',done:false}]);
 try{await repository.list(signal);await assert.rejects(repository.cancel!(savedChatId,'conflict-run',signal));assert.deepEqual(paths,[runCancellationPath('conflict-run')]);}finally{repository.retire();}
});
test('confirmed Stop retains the received text when the saved cancelled reply is empty',async()=>{
 const {wire,repository,signal}=setup();
 const partial='Start with the delivery dates.';
 wire.events([{type:'delta',call_id:'root-call',seq:1,content:partial}]);
 wire.hold();
 const fetch=wire.fetcher;
 wire.fetcher=async(input,init)=>{
  const response=await fetch(input,init);
  if(new URL(String(input)).pathname===runCancellationPath('run-partial-message')){
   const row=wire.messages.get(savedChatId)!.findLast(message=>message.role==='assistant')!;
   Object.assign(row,{call_id:'root-call',content:'',request_user_part_id:'partial-message'});
  }
  return response;
 };
 let stop!:()=>Promise<void>;
 let received!:()=>void;
 const textSeen=new Promise<void>(resolve=>{received=resolve;});
 try{
  await repository.list(signal);
  const sending=repository.send(savedChatId,'Draft a delivery plan',
   {messageId:'partial-message',agentId:rootId,create:false,signal},
   entry=>{if(entry.text===partial)received();},control=>{stop=control;});
  await textSeen;
  await stop();
  const saved=await sending;
  const reply=saved.entries.findLast(entry=>entry.kind==='assistant');
  assert.equal(reply?.status,'cancelled');
  assert.equal(reply?.text,partial);
  assert.equal(reply?.timeline?.find(item=>item.kind==='text')?.text,partial);
 }finally{repository.retire();}
});
