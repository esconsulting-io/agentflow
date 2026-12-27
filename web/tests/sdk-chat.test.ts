import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkChatRepository,retireSdkChatSession} from '../src/lib/sdk-chat-repository.ts';
import {runCancellationPath, sdkChatApi,savedChatId} from './fixtures/sdk-chat-api.ts';
import {rootId,authorizedPath} from './fixtures/sdk-agents-api.ts';
import {modelInfo,setCreationModels,type WireModel} from './fixtures/sdk/create.ts';
import type {ChatEntry,ChatSnapshot,ChatTurnSettings} from '../src/lib/live-chat.ts';
function setup(scoped=false,wire=sdkChatApi()){const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:scoped?structuredClone(authorizedPath):null},fetch:wire.fetcher});return{wire,client,repository};}
test('plan writes reject another conversation and a viewer, and return saved steps for a stale version',async()=>{
 const {wire,repository}=setup(true),signal=new AbortController().signal;
 const id='retention-plan';
 const content={version:3,steps:[{id:'step_1',content:'Review renewal dates',status:'in_progress'}]};
 const action={id,version:2,operation:{type:'add-step',content:'Call the account owner'}} as const;
 wire.artifacts.set(id,{id,conversation_id:'another-conversation',artifact_type:'draft_plan',content});
 await assert.rejects(repository.changePlan!(savedChatId,id,action,signal),/does not belong/);
 wire.artifacts.get(id)!.conversation_id=savedChatId;
 const conversation=wire.conversations.get(savedChatId)!;
 conversation.access_level='viewer';
 await assert.rejects(repository.changePlan!(savedChatId,id,{...action,version:3},signal),/not available to edit/);
 conversation.access_level='editor';
 assert.deepEqual(await repository.changePlan!(savedChatId,id,action,signal),{
  status:'conflict',content:{version:3,steps:[{id:'step_1',content:'Review renewal dates',status:'in-progress'}]},
 });
 assert(!wire.calls.some(call=>call.method==='PATCH'));
 repository.retire();
});
test('podcast access checks the saved file and blocks regeneration for a conversation viewer',async()=>{
 const {wire,repository}=setup(true),signal=new AbortController().signal;
 const id='renewal-podcast';
 wire.artifacts.set(id,{id,conversation_id:savedChatId,artifact_type:'podcast_episode',content:{audio_file_id:'saved-audio'}});
 wire.conversations.get(savedChatId)!.access_level='viewer';
 const episode=await repository.artifact!(savedChatId,id,signal);
 const request={context:{id},signal};
 await assert.rejects(episode.media!.resolveAsset!({...request,asset:{id:'another-file',filename:'audio.wav'}}),(err: unknown) => err instanceof Error && err.message === 'Couldn’t load audio.' && err.cause instanceof Error && err.cause.message.includes('saved audio changed'));
 await assert.rejects(episode.media!.regeneratePodcast!({...request,voices:['ara','rex']}),/not available to edit/);
 assert(!wire.calls.some(call=>call.path.endsWith('/download')||call.path.endsWith('/regenerate')));
 repository.retire();
});
test('artifact downloads recheck conversation membership and the selected file', async () => {
 const {wire, repository} = setup(true), signal = new AbortController().signal;
 const id = 'saved-file';
 const record = {id, conversation_id: savedChatId, artifact_type: 'saved_file', content: {file_id: 'original-file'}};
 wire.artifacts.set(id, record);
 const file = await repository.artifact!(savedChatId, id, signal);
 record.conversation_id = 'another-conversation';
 await assert.rejects(file.download!(undefined, signal), /does not belong/);
 record.conversation_id = savedChatId;
 record.content.file_id = 'replacement-file';
 await assert.rejects(file.download!(undefined, signal), /saved file changed/);
 assert(!wire.calls.some(call => call.path.endsWith('/download')));
 repository.retire();
});
test('live SDK Chat lists visible server conversations, loads history and saves streamed turns for reopening',async()=>{
 const {wire,repository}=setup(true),signal=new AbortController().signal;const list=await repository.list(signal);assert.equal(list.agent?.id,rootId);assert.equal(list.conversations[0]?.id,savedChatId);assert.equal((await repository.load(savedChatId,signal)).entries[1]?.text,'My saved answer');
 const updates:ChatEntry[]=[];const saved=await repository.send(savedChatId,'Hello',{messageId:'message-live',agentId:rootId,create:false,signal},entry=>updates.push(entry),()=>{});assert.equal(saved.entries.at(-1)?.text,'Hello from Core');assert(updates.some(x=>x.text==='Hello from Core'));assert.equal((await repository.load(savedChatId,signal)).entries.at(-1)?.text,'Hello from Core');
 const tool = updates.find(entry => entry.kind === 'tool' && entry.status === 'completed');
 assert.equal(tool?.parentId, 'message-live:response');
 assert.equal(saved.entries.at(-1)?.callId, 'root-call');
 const listRequest=wire.calls.find(x=>x.path==='/api/v1/conversations'&&x.method==='GET')!;assert.equal(new URLSearchParams(listRequest.query).get('scope'),'visible');assert.equal(listRequest.headers['x-agentflow-scope-id'],authorizedPath.scope.scope_id);assert(wire.calls.every(x=>x.headers['x-agentflow-tenant']===wire.base.identity.tenant));repository.retire();
});
test('live SDK Chat creates a caller-identified MainAgent conversation and never changes model or permissions',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;await repository.list(signal);const id='10000000-0000-4000-8000-000000000009';const saved=await repository.send(id,'Hello',{messageId:'new-message',agentId:rootId,create:true,signal},()=>{},()=>{});assert.notEqual(saved.conversation.id,id);assert.equal(wire.conversations.get(saved.conversation.id)?.agent_id,rootId);const writes=wire.calls.filter(x=>x.method!=='GET');assert.deepEqual(writes.map(x=>x.path),['/api/v1/conversations',`/api/v1/agents/${rootId}/chat`]);assert.equal(writes[0]!.body.origin_id,id);repository.retire();
});
test('SDK Chat sends reasoning visibility only when all models on the request support it',async(t)=>{
 const preferences={showReasoning:true};
 const {wire,repository}=setup(false,sdkChatApi(preferences)),signal=new AbortController().signal;
 t.after(()=>repository.retire());
 const direct={...modelInfo('openai/gpt-5.4-nano'),provider:'openai'};
 const unsupported={...modelInfo('openrouter/unsupported'),provider:'openrouter'};
 const supported={...modelInfo('openrouter/supported'),provider:'openrouter'};
 const budgeted={...modelInfo('openrouter/budgeted'),provider:'openrouter'};
 setCreationModels(wire.base.core.state,[{
  ...direct,capabilities:{...direct.capabilities,supports_reasoning:true,
   reasoning:{state:'supported',effort_support:'allowlist',supported_efforts:['low']}},
 },unsupported,{
  ...supported,capabilities:{...supported.capabilities,supports_reasoning:true,
   reasoning:{state:'supported',effort_support:'none',supports_enabled:true}},
 },{
  ...budgeted,capabilities:{...budgeted.capabilities,supports_reasoning:true,
   reasoning:{state:'supported',effort_support:'none',supports_max_tokens:true}},
 }] as WireModel[]);
 Object.assign(wire.base.core.roots[0]!,{llm_config:{model:supported.id}});
 await repository.list(signal);
 await repository.models!(signal);
 async function send(messageId:string,settings?:ChatTurnSettings){
  await repository.send(savedChatId,'Check the launch date',{messageId,agentId:rootId,create:false,signal,settings},()=>{},()=>{});
  return wire.calls.find(call=>call.method==='POST'&&call.body.message_id===messageId)!.body;
 }
 const inherited=await send('inherited-openrouter');
 assert.equal(inherited.include_reasoning,true);
 assert.equal(Object.hasOwn(inherited,'model'),false);
 preferences.showReasoning=false;
 assert.equal((await send('openrouter-hidden',{model:supported.id})).include_reasoning,false);
 for(const model of [direct.id,unsupported.id,'openrouter/unknown']){
  assert.equal(Object.hasOwn(await send(model,{model}),'include_reasoning'),false,model);
 }
 const supportedComparison=await send('openrouter-comparison',{responseVariants:[{temperature:0.3},{model:budgeted.id,temperature:0.5}]});
 assert.equal(supportedComparison.include_reasoning,false);
 const mixed=await send('mixed-comparison',{responseVariants:[{temperature:0.3},{model:direct.id,temperature:0.5}]});
 assert.equal(Object.hasOwn(mixed,'include_reasoning'),false);
});
test('live SDK Chat fences a changed actor before history or messages can be read under the old session',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;await repository.list(signal);const before=wire.calls.length;wire.base.identity.user='another-user';await assert.rejects(repository.load(savedChatId,signal),/session changed/);assert(wire.calls.slice(before).every(x=>x.path==='/api/v1/settings'));await assert.rejects(repository.list(signal),/session changed/);
});
test('SDK Stop waits for its matching server run receipt, cancels once and reads inactive saved history',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;wire.hold(true);wire.hideRunReceipt();await repository.list(signal);let stop!:(()=>Promise<void>),ready!:()=>void;const controlReady=new Promise<void>(resolve=>{ready=resolve;});
 const sending=repository.send(savedChatId,'Wait',{messageId:'held-message',agentId:rootId,create:false,signal},()=>{},control=>{stop=control;ready();});await controlReady;const stopping=stop();await wire.streamStarted;assert.equal(wire.calls.filter(x=>x.path.includes('/cancel')).length,0);wire.revealRunReceipt();await stopping;const saved=await sending;assert.equal(saved.conversation.active,false);assert.equal(saved.entries.findLast(entry=>entry.kind==='assistant')?.status,'cancelled');
 assert.equal(saved.entries.at(-1)?.text,'Response stopped.');
 assert.equal(wire.calls.filter(x=>x.path.includes('/cancel')).length,1);repository.retire();
});
test('only positively verified owner or editor authority permits sending',async()=>{
 for(const [level,owner,expected] of [['viewer',null,false],[null,null,false],['future',null,false],['owner',null,true],['editor',null,true],[null,'current',true]] as const){const {wire,repository}=setup();Object.assign(wire.conversations.get(savedChatId)!,{access_level:level,owner_user_id:owner==='current'?wire.base.identity.user:'someone-else'});const page=await repository.list(new AbortController().signal);assert.equal(page.conversations[0]?.canSend,expected,String(level));repository.retire();}
});
test('old inactive history cannot confirm an ambiguous send with no matching execution receipt',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;await repository.list(signal);wire.failures.set(`POST /api/v1/agents/${rootId}/chat`,503);await assert.rejects(repository.send(savedChatId,'Unconfirmed',{messageId:'unknown-send',agentId:rootId,create:false,signal},()=>{},()=>{}));await assert.rejects(repository.load(savedChatId,signal),/not yet confirmed/);assert.equal(wire.calls.filter(x=>x.method==='POST'&&x.path.endsWith('/chat')).length,1);repository.retire();
});
test('retiring the captured operation session prevents all later SDK requests',async()=>{
 const {wire,repository,client}=setup(),signal=new AbortController().signal;await repository.list(signal);const before=wire.calls.length;retireSdkChatSession(client);await assert.rejects(repository.load(savedChatId,signal),/session changed/);assert.equal(wire.calls.length,before);repository.retire();
});
test('a lost create acknowledgement recovers its server ID and restores the unsent prompt without creating again',async()=>{
 const wire=sdkChatApi();let lose=true;
 const fetcher:typeof fetch=async(input,init)=>{const result=await wire.fetcher(input,init);if(lose&&init?.method==='POST'&&String(input).endsWith('/api/v1/conversations')){lose=false;throw new TypeError('Lost create acknowledgement');}return result;};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });
 const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:fetcher}),signal=new AbortController().signal,id='10000000-0000-4000-8000-000000000008';
 await repository.list(signal);await assert.rejects(repository.send(id,'Retain this prompt',{messageId:'lost-create',agentId:rootId,create:true,signal},()=>{},()=>{}));
 const recovered=await repository.load(id,signal);assert.notEqual(recovered.conversation.id,id);assert.equal(recovered.unsentText,'Retain this prompt');assert.equal(recovered.entries.length,0);assert.equal(wire.calls.filter(x=>x.method==='POST'&&x.path==='/api/v1/conversations').length,1);assert.equal(wire.calls.filter(x=>x.path.endsWith('/chat')).length,0);repository.retire();
});
test('a closed cancellation stream waits for the delayed backend acknowledgement before resolving the send',async()=>{
 const wire=sdkChatApi();wire.hold();wire.terminalOnCancel();let acknowledge!:()=>void,seen!:()=>void,finished=false;const ack=new Promise<void>(r=>{acknowledge=r;}),cancelSeen=new Promise<void>(r=>{seen=r;});
 const fetcher:typeof fetch=async(input,init)=>{const response=await wire.fetcher(input,init);if(String(input).includes('/cancel')){seen();await ack;}return response;};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-token'}),refresh:async()=>{}},extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant} });
 const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:fetcher}),signal=new AbortController().signal;
 await repository.list(signal);let stop!:(()=>Promise<void>),ready!:()=>void;const controlReady=new Promise<void>(r=>{ready=r;});
 const sending=repository.send(savedChatId,'Wait',{messageId:'delayed-ack',agentId:rootId,create:false,signal},()=>{},value=>{stop=value;ready();});const observed=sending.finally(()=>{finished=true;});void observed.catch(()=>{});
 await controlReady;const stopping=stop();await cancelSeen;await new Promise<void>(r=>setImmediate(r));try{assert.equal(finished,false);}finally{acknowledge();await stopping;repository.retire();}assert.equal((await observed).conversation.active,false);
});
test('pending backend cancellation is checked again until saved execution is inactive',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;wire.hold();wire.cancelPending();await repository.list(signal);let stop!:(()=>Promise<void>),ready!:()=>void;const controlReady=new Promise<void>(r=>{ready=r;});
 const sending=repository.send(savedChatId,'Wait',{messageId:'pending-cancel',agentId:rootId,create:false,signal},()=>{},value=>{stop=value;ready();});void sending.catch(()=>{});
 await controlReady;try{await stop();assert.equal((await sending).conversation.active,false);assert.equal(wire.calls.filter(x=>x.path.includes('/cancel')).length,2);}finally{repository.retire();}
});
test('a persisted active conversation can stop its verified run after the original stream is gone',async()=>{
 const {wire,repository}=setup(),signal=new AbortController().signal;wire.conversations.get(savedChatId)!.has_active_generation=true;wire.runs.set(savedChatId,[{id:'resume-run',conversation_id:savedChatId,message_id:'resume-message',done:false,status:'running'}]);
 await repository.list(signal);const saved=await repository.cancel!(savedChatId,'resume-run',signal);assert.equal(saved.conversation.active,false);assert(wire.calls.some(x=>x.path===runCancellationPath('resume-run')));assert.equal(wire.calls.filter(x=>x.path.endsWith('/chat')).length,0);repository.retire();
});
test('artifact reads require server-confirmed membership in the selected conversation',async()=>{
 const {wire,repository}=setup(true),signal=new AbortController().signal;wire.artifacts.set('report-one',{id:'report-one',conversation_id:savedChatId,artifact_type:'report',content:{title:'Team guide',content:'# Meeting guide'},state:{}});
 await repository.list(signal);const value=await repository.artifact!(savedChatId,'report-one',signal);assert.equal(value.title,'Team guide');assert.equal(value.type,'report');await assert.rejects(repository.artifact!(savedChatId,'foreign-report',signal),/does not belong/);assert.equal(wire.calls.some(x=>x.path==='/api/v1/artifacts/foreign-report'),false);assert.equal(wire.calls.some(x=>x.path==='/api/v1/artifacts/types'),false);repository.retire();
});

test('saved artifact cards keep their status label and exclude hidden timeline text', async () => {
 const {wire,repository}=setup(),signal=new AbortController().signal;
 const marker=(id:string)=>`<artifact-marker type="report" id="${id}" stream_status="complete" />`;
 const root={call_id:'root-call',root_call_id:'root-call'};
 wire.messages.get(savedChatId)!.push({
  id:'forecast-answer',role:'assistant',content:'Forecast: '+marker('art_visible'),metadata:{root_call_id:root.call_id},
  artifact_refs:[{artifact_id:'art_visible',artifact_type:'report',title:'Forecast',status_label:'Draft'}],
  unifiedEvents:[
   {...root,seq:1,type:'delta',content:'Forecast: '+marker('art_visible')},
   {...root,seq:2,type:'delta',content:marker('art_hidden'),display_config:{show_in_timeline:false}},
   {...root,seq:3,type:'end',content:{role:'agent'}},
  ],
 });
 try {
  const result=await repository.load(savedChatId,signal);
  const entry=result.entries.find(item=>item.id==='forecast-answer');
  assert.deepEqual(entry?.artifacts?.map(({id,statusLabel})=>({id,statusLabel})),[{id:'art_visible',statusLabel:'Draft'}]);
  assert.deepEqual(entry?.timeline,[{kind:'text',text:'Forecast: '},{kind:'artifact',id:'art_visible'}]);
 } finally {repository.retire();}
});

test('replay restores preview metadata over an incomplete saved partial and honors an explicit status clear', async () => {
 const {wire,repository}=setup(),signal=new AbortController().signal;
 const root={call_id:'root-call',root_call_id:'root-call'};
 const identity={artifact_id:'art_forecast',artifact_type:'report'};
 const marker='<artifact-marker type="report" id="art_forecast" stream_status="complete" />';
 wire.messages.get(savedChatId)!.push({
  id:'forecast-answer',role:'assistant',content:marker,metadata:{root_call_id:root.call_id},
  display_metadata:{
   artifact_refs:[{...identity,status_label:'Writing draft'}],
   artifact_partials:[{...identity,content:{content:'Earlier body'}}],
  },
  unifiedEvents:[
   {...root,seq:1,type:'delta',content:marker},
   {...root,seq:2,type:'delta',content:{...identity,type:'artifact_result_delta',conversation_id:savedChatId,
    content:{content:'Finished forecast'},preview:{title:'Launch forecast'},state:{status_label:null}}},
   {...root,seq:3,type:'delta',content:{...identity,type:'artifact_progress',conversation_id:savedChatId,status:'Checking the forecast'}},
   {...root,seq:4,type:'delta',content:{...identity,type:'artifact_progress',conversation_id:'another-conversation',status:'Foreign progress'}},
  ],
 });
 try {
  const snapshot=await repository.load(savedChatId,signal);
  const ref=snapshot.entries.find(entry=>entry.id==='forecast-answer')?.artifacts?.[0];
  assert.equal(ref?.title,'Launch forecast');
  assert.equal(ref?.statusLabel,undefined);
  assert.equal(ref?.progressLabel,'Checking the forecast');
 } finally {repository.retire();}
});

for (const interruption of ['detach', 'body read failure'] as const) {
test(`a ${interruption} recovers the saved reply and its artifact anchor without resending`, async () => {
 const wire=sdkChatApi();
 const originalFetch=wire.fetcher;
 if(interruption==='body read failure'){
  wire.fetcher=async(input,init)=>{
   const response=await originalFetch(input,init);
   if(init?.method!=='POST'||!String(input).endsWith('/chat'))return response;
   const reader=response.body!.getReader();
   return new Response(new ReadableStream({
    async pull(controller){
     const chunk=await reader.read();
     if(chunk.done)controller.error(new TypeError('Load failed'));
     else controller.enqueue(chunk.value);
    },
    cancel:reason=>reader.cancel(reason),
   }),{headers:response.headers});
  };
 }
 const {repository}=setup(false,wire),signal=new AbortController().signal;
 const messageId='forecast-request';
 const root={call_id:'root-call',root_call_id:'root-call'};
 const marker='<artifact-marker type="report" id="art_forecast" stream_status="complete" />';
 const before='Here is the forecast.';
 const after='The pilot is ready.';
 const content=before+marker+after;
 const delta=(text:string)=>({...root,type:'delta',seq:2,content:text});
 const completion={...root,type:'end',seq:3,content:{role:'agent',result:content}};
 const history=(active:boolean,seq:number)=>({
  type:'conversation_snapshot',conversation_id:savedChatId,seq,
  content:{
   conversation:{...wire.conversations.get(savedChatId),has_active_generation:active},
   messages:[
    {id:messageId,role:'user',content:'Show the forecast'},
    {id:'forecast-answer',role:'assistant',content:active?before:content,request_user_part_id:messageId,
     metadata:{root_call_id:root.call_id},unifiedEvents:active?[delta(before)]:[delta(content),completion]},
   ],
   runs:[{id:'run-'+messageId,conversation_id:savedChatId,message_id:messageId,root_call_id:root.call_id,
    status:active?'running':'completed',done:!active}],
   parts:[],markers:[],is_active:active,active_run_ids:active?['run-'+messageId]:[],
   cursor:{max_seq:seq,conversation_replay_version:1},
  },
 });
 wire.answer(content);
 wire.saveTimeline([delta(content),completion]);
 wire.events([{...root,type:'start',seq:1,content:{role:'agent'}},delta(content),
  ...(interruption==='detach'?[{type:'stream_detached',seq:3,content:{conversation_id:savedChatId}}]:[])]);
 wire.recovery([history(true,4),history(false,5)]);
 const publications:ChatEntry[]=[];
 const replacements:ChatSnapshot[]=[];
 try {
  const settled=await repository.send(savedChatId,'Show the forecast',{messageId,agentId:rootId,create:false,signal},
   entry=>publications.push(entry),()=>{},snapshot=>replacements.push(snapshot));
  const ordered=[{kind:'text',text:before},{kind:'artifact',id:'art_forecast'},{kind:'text',text:after}];
  assert.deepEqual(publications.find(entry=>entry.artifacts?.some(ref=>ref.id==='art_forecast'))?.timeline,ordered);
  assert.deepEqual(replacements.map(snapshot=>snapshot.entries.at(-1)?.timeline),[ordered]);
  assert.deepEqual(settled.entries.at(-1)?.timeline,ordered);
  assert.equal(wire.calls.filter(call=>call.method==='POST' && call.path.endsWith('/chat')).length,1);
  assert(wire.calls.some(call=>call.method==='GET' && call.path.endsWith('/stream')));
 } finally {repository.retire();}
});
}

test('shared Chat settings keep the verified bearer actor across renewal without granting legacy ownership', async () => {
 const wire=sdkChatApi(),signal=new AbortController().signal;
 let subject='shared-actor',renewal=0,historyReads=0;
 const fetcher:typeof fetch=async(input,init)=>{
  const path=new URL(String(input)).pathname;
  if(path==='/api/v1/settings')return Response.json({tenant_name:wire.base.identity.tenant,user_id:null,settings:{}});
  if(path.startsWith('/api/v1/conversations'))historyReads++;
  return wire.fetcher(input,init);
 };
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',extra_headers:{'x-agentflow-tenant':wire.base.identity.tenant},strategy:{headers:async()=>({
  Authorization:`Bearer fixture.${Buffer.from(JSON.stringify({iss:'https://issuer.example.invalid',sub:subject,jti:String(renewal)})).toString('base64url')}.signature`,
 })}
  });
 const repository=createSdkChatRepository({client,session:client,context:{provider:wire.base.core.scopeProviders[0]!,path:null},fetch:fetcher});
 Object.assign(wire.conversations.get(savedChatId)!,{access_level:null,owner_user_id:subject});
 assert.equal((await repository.list(signal)).conversations[0]?.canSend,false);
 renewal++;
 Object.assign(wire.conversations.get(savedChatId)!,{access_level:'editor'});
 assert.equal((await repository.load(savedChatId,signal)).conversation.canSend,true);
 const verifiedReads=historyReads;
 subject='other-shared-actor';
 await assert.rejects(repository.load(savedChatId,signal),/session changed/);
 assert.equal(historyReads,verifiedReads);
});

test('chat inherits the native resolved model when its raw agent model is absent',async()=>{
 const {wire,repository}=setup();Object.assign(wire.base.core.roots[0],{llm_config:{},resolved_llm_config:{model:'inherited-runtime-model'}});
 const page=await repository.list(new AbortController().signal);assert.equal(page.agent?.defaultModel,'inherited-runtime-model');repository.retire();
});

test('idle subagent activity retries a failed task refresh without another conversation change', { timeout: 7500 }, async () => {
 const {wire,repository}=setup(),controller=new AbortController();
 wire.watchBackground(savedChatId);
 const call={call_id:'review-subagent',root_call_id:'review-root',parent_call_id:'review-root',call_type:'sub_agent'};
 wire.messages.get(savedChatId)!.push({
  id:'review-answer',role:'assistant',content:'I delegated the review.',metadata:{root_call_id:call.root_call_id},
  unifiedEvents:[{...call,type:'start',content:{input:{message:'Review the renewal notes.',blocking:false}},metadata:{execution_status:'queued'}}],
 });
 wire.backgroundTasks.set('renewal-review',{
  task_id:'renewal-review',kind:'background_sub_agent',conversation_id:savedChatId,tool_call_id:call.call_id,
  root_call_id:call.root_call_id,raw_status:'completed',status:'completed',stale:false,
 });
 const taskPath='GET /api/v1/batches/sub-agent-tasks';
 wire.failures.set(taskPath,503);
 const updates=repository.watchBackground!(savedChatId,controller.signal)[Symbol.asyncIterator]();
 try {
  const stale=await updates.next();
  assert.equal(stale.value?.entries.some((entry:ChatEntry)=>entry.id===call.call_id),true);
  assert.equal(stale.value?.backgroundTasks,null);
  wire.failures.delete(taskPath);
  assert.equal((await updates.next()).value?.backgroundTasks?.[0]?.raw_status,'completed');
 } finally {
  controller.abort();
  await updates.return?.();
  repository.retire();
 }
});
