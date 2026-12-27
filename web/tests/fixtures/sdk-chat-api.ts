import {sdk3Wire,toolWire,skillWire,artifactTypeWire} from './sdk3-contract.ts';
import {sdkToolsApi} from './sdk-tools-api.ts';
import {rootId} from './sdk-agents-api.ts';
import {creationModels} from './sdk/create.ts';
export function runCancellationPath(id:string) {
 return '/api/v1/runs/'+encodeURIComponent(id)+'/cancel';
}
export const savedChatId='10000000-0000-4000-8000-000000000001';
export const uploadedChatFileId='10000000-0000-4000-8000-000000000002';
const sseHeaders = { 'Content-Type': 'text/event-stream' };
function sameReasoning(left: Record<string, unknown>, right: Record<string, unknown>) {
 return (left.mode??'omitted')===(right.mode??'omitted') && (left.effort??null)===(right.effort??null) &&
  (left.reasoning_budget_tokens??null)===(right.reasoning_budget_tokens??null);
}
/** Only the external HTTP boundary is synthetic; consumers use the real installed SDK. */
export function sdkChatApi(reasoningSettings?:{showReasoning:boolean}){
 const base=sdkToolsApi();base.core.roots[0]!.name='MainAgent';
 const conversations=new Map<string,Record<string,unknown>>(),messages=new Map<string,Record<string,unknown>[]>(),runs=new Map<string,Record<string,unknown>[]>();
 const uploadedFiles=new Map<string,File>();
 const markers = new Map<string, Record<string, unknown>>();
 const activeMarkers = (id: string) => [...markers.values()].filter(marker => marker.conversation_id === id && marker.state === 'active');
 function conversationInfo(id: string) {
  const conversation = conversations.get(id)!;
  const active = activeMarkers(id);
  return { creation_scope:{status:"unknown"},latest_run_status:null,owner_principal:null,...conversation, attention_status: ['needs_approval', 'needs_reply', 'needs_review'].find(kind => active.some(marker => marker.kind === kind)) ?? null };
 }
 const initial={creation_scope:{status:"unknown"},latest_run_status:null,owner_principal:null,id:savedChatId,agent_id:rootId,title:'Saved conversation',owner_user_id:base.identity.user,origin_type:'user_chat',access_level:'owner',has_active_generation:false};
 conversations.set(savedChatId,initial);messages.set(savedChatId,[{id:'saved-user',role:'user',content:'My saved question'},{id:'saved-answer',role:'assistant',content:'My saved answer'}]);
 const calls:{path:string;method:string;body:Record<string,unknown>;headers:Record<string,string>;query:string}[]=[],failures=new Map<string,number>();let hold=false,gate=false,release:()=>void=()=>{},firstFrame:()=>void=()=>{},advance:()=>void=()=>{},started!:()=>void;
 const artifactViews=new Map<string, {
  mdx_source?:string;example_data?:Record<string, unknown>;
  default_status?:string;in_progress_status?:string;state_actions?:Record<string,string|null>;
 }>();
 const artifactTypes=new Map<string, "inline" | "panel">();
 const artifacts=new Map<string,Record<string,unknown>>();let answer='Hello from Core',pendingCancellations=0,terminalCancellation=false,script:Record<string,unknown>[]|undefined,recovery:Record<string,unknown>[]|undefined,finishPending:()=>void=()=>{},runReceiptVisible=true,attachments=false;
 let savedEvents:Record<string,unknown>[]|undefined,cancelledEvents:Record<string,unknown>[]|undefined,holdRecovery=false,finishRecovery=()=>{},advanceRecovery=()=>{};
 const savedStreams = new Map<string, (signal?: AbortSignal | null) => Response>();
 const backgroundTasks = new Map<string, Record<string, unknown>>();
 const backgroundStreams = new Map<string, (signal?: AbortSignal | null) => Response>();
 function watchBackground(id: string) {
  const listeners = new Set<ReadableStreamDefaultController<Uint8Array>>();
  const encoder = new TextEncoder();
  let revision = 0;
  function send(target: ReadableStreamDefaultController<Uint8Array>) {
   const event = { type: 'conversation_changed', event_id: id + ':' + revision, content: { conversation_id: id, revision: String(revision) } };
   target.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`));
  }
  backgroundStreams.set(id, signal => {
   let stream: ReadableStreamDefaultController<Uint8Array>;
   return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
     stream = controller;
     listeners.add(controller);
     signal?.addEventListener('abort', () => { if (listeners.delete(controller)) controller.close(); }, { once: true });
     send(controller);
    },
    cancel() { listeners.delete(stream); },
   }), { headers: sseHeaders });
  });
  return {
   connected: () => listeners.size,
   publish() { revision++; for (const listener of listeners) send(listener); },
   disconnect() { for (const listener of listeners) listener.close(); listeners.clear(); },
  };
 }
 function followSaved(id: string) {
  let sequence = 0;
  const listeners = new Set<ReadableStreamDefaultController<Uint8Array>>();
  const encoder = new TextEncoder();
  function publish(target: ReadableStreamDefaultController<Uint8Array>, initial: boolean, seq: number) {
   const conversation = conversationInfo(id);
   const currentRuns = runs.get(id) ?? [];
   const activeIds = currentRuns.filter(run => !run.done && run.status !== 'waiting_for_user').map(run => run.id);
   const cursor = { max_seq: seq, conversation_replay_version: 1 };
   const common = { conversation, messages: messages.get(id) ?? [], runs: currentRuns, markers: activeMarkers(id),
    is_active: Boolean((conversation as Record<string,unknown>).has_active_generation) || activeIds.length > 0, active_run_ids: activeIds, cursor };
   const event = initial
    ? { type: 'conversation_snapshot', content: { ...common, parts: [] } }
    : { type: 'conversation_update', content: { conversation_id: id, cursor, delta: {
     ...common, removed_message_ids: [], changed_parts: [], removed_part_ids: [],
    } } };
   target.enqueue(encoder.encode(`id: ${id}:${seq}\ndata: ${JSON.stringify({ ...event, conversation_id: id, event_id: `${id}:${seq}`, seq })}\n\n`));
  }
  function disconnect(target: ReadableStreamDefaultController<Uint8Array>) {
   if (listeners.delete(target)) target.close();
  }
  savedStreams.set(id, signal => {
   let connection: ReadableStreamDefaultController<Uint8Array>;
   return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
     connection = controller;
     listeners.add(controller);
     signal?.addEventListener('abort', () => disconnect(controller), { once: true });
     publish(controller, true, ++sequence);
    },
    cancel() { listeners.delete(connection); },
   }), { headers: sseHeaders });
  });
  return {
   connected: () => listeners.size,
   publish() { const seq = ++sequence; for (const listener of listeners) publish(listener, false, seq); },
   disconnect() { for (const listener of listeners) disconnect(listener); },
  };
 }
 const streamStarted=new Promise<void>(resolve=>{started=resolve;});
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET';
  const headers=new Headers(init?.headers),multipart=headers.get('content-type')?.startsWith('multipart/form-data');
  const form=multipart?await new Response(init?.body,{headers}).formData():null;
  const file=form?.get('file');
  const body=form?{filename:file instanceof File?file.name:null,conversation_id:form.get('conversation_id')}:init?.body?JSON.parse(String(init.body)):{};
  calls.push({path,method,body:structuredClone(body),headers:Object.fromEntries(new Headers(init?.headers)),query:url.search});
  const error=failures.get(method+' '+path);if(error)return Response.json({detail:'Synthetic failure'},{status:error});
  const reply=(value:unknown)=>Response.json(sdk3Wire(structuredClone(value)));
  if(path==='/api/v1/settings'&&reasoningSettings)return reply({
   user_id:base.identity.user,tenant_name:base.identity.tenant,settings:{general:reasoningSettings},
  });
  if(path==='/api/v1/agent-lab/sessions'&&method==='GET')return reply({sessions:[],total:0,limit:25,offset:0});
  if(path==='/api/v1/agent-lab/candidates'){
   return reply({candidates:base.core.roots.map(agent=>({
    id:agent.id,agent_id:agent.id,name:agent.display_name,display_name:agent.display_name,kind:'agent',tool_count:0,is_available:true,
   }))});
  }
  if(path==='/api/v1/agent-lab/seed'){
   const seed=Object.fromEntries(['source_conversation_id','source_user_part_id','source_assistant_part_id','source_agent_id']
    .map(key=>[key,url.searchParams.get(key)]));
   const conversation=conversations.get(seed.source_conversation_id??'');
   const rows=messages.get(seed.source_conversation_id??'');
   const user=rows?.find(row=>row.role==='user'&&row.id===seed.source_user_part_id);
   const assistant=rows?.find(row=>row.role==='assistant'&&row.id===seed.source_assistant_part_id&&row.request_user_part_id===user?.id);
   if(!base.identity.admin||!user||!assistant||conversation?.agent_id!==seed.source_agent_id){
    return Response.json({detail:'Invalid seed'},{status:404});
   }
   return reply({...seed,prompt:user.content,response:assistant.content});
  }
  if(path==='/api/v1/llm/recommend'&&method==='POST'&&Array.isArray(body.candidates)&&body.candidates.length===2){
   return reply({index:1,reason:'It covers the requested regions.',model:'rollout-model'});
  }
  const savedStream = method === 'GET' && path.match(/^\/api\/v1\/conversations\/([^/]+)\/stream$/);
  if (savedStream) {
   const stream = savedStreams.get(decodeURIComponent(savedStream[1]!));
   if (stream) return stream(init?.signal);
  }
  const backgroundStream = method === 'GET' && path.match(/^\/api\/v1\/conversations\/([^/]+)\/changes\/stream$/);
  if (backgroundStream) {
   const stream = backgroundStreams.get(decodeURIComponent(backgroundStream[1]!));
   if (stream) return stream(init?.signal);
  }
  if (method === 'GET' && path === '/api/v1/batches/sub-agent-tasks') {
   const tasks = [...backgroundTasks.values()].filter(task => task.conversation_id === url.searchParams.get('conversation_id'));
   return reply({ tasks, total: tasks.length, offset: 0, limit: 100, has_more: false, next_offset: null });
  }
  const backgroundCancel = method === 'POST' && path.match(/^\/api\/v1\/cancel\/background-task\/([^/]+)$/);
  if (backgroundCancel) {
   const task_id = decodeURIComponent(backgroundCancel[1]!);
   const task = backgroundTasks.get(task_id);
   if (!task || !['queued', 'processing'].includes(String(task.raw_status))) return Response.json({detail:'Task is no longer active'},{status:409});
   return reply({ success: true, task_id, status: 'cancellation_requested' });
  }
  if (method === 'GET' && path === '/api/v1/attachments' && url.searchParams.get('file_type') === '.csv') {
   const conversationId = url.searchParams.get('conversation_id');
   if (!conversationId || !conversations.has(conversationId)) return Response.json({detail:'Conversation not found'},{status:404});
   return reply({ attachments: [], total_count: 0, query_params: {
    conversation_id: conversationId, offset: Number(url.searchParams.get('offset') ?? 0),
   } });
  }
  if(attachments&&path==='/api/v1/attachments/policy')return reply({max_file_size_bytes:4096,max_file_count:2,max_context_tokens_per_file:4000});
  if(attachments&&method==='POST'&&[ '/api/v1/attachments', `/api/v1/agents/${rootId}/attachments` ].includes(path)&&file instanceof File){
   const id=uploadedFiles.size?crypto.randomUUID():uploadedChatFileId;
   uploadedFiles.set(id,file);
   return reply({id,filename:file.name,size:file.size,file_type:file.type,processing_status:'ready',can_delete:true});
  }
  const downloaded=path.match(/^\/api\/v1\/attachments\/([^/]+)\/download$/);
  if(attachments&&method==='GET'&&downloaded){
   const id=downloaded[1]!,messageId=url.searchParams.get('message_id');
   const owner=[...messages.values()].flat().find(message=>message.role==='user'&&message.id===messageId);
   const file=uploadedFiles.get(id);
   if(file&&Array.isArray(owner?.attachments)&&owner.attachments.some(attachment=>attachment.file_id===id))return new Response(file);
   return Response.json({detail:'Attachment not found'},{status:404});
  }
  if(method==='GET'&&/\/conversations\/[^/]+\/stream$/.test(path)&&recovery){
   const frames=recovery.map(event=>'data: '+JSON.stringify({event_id:`conversation:${event.conversation_id}:seq:${event.seq}`,...event})+'\n\n');
   const last=recovery.at(-1)!;
   const {conversation_id,seq}=last;
   const {cursor}=last.content as Record<string,unknown>;
   frames.push('data: '+JSON.stringify({type:'conversation_stream_complete',event_id:`complete:${conversation_id}:${seq}`,conversation_id,seq,content:{conversation_id,cursor}})+'\n\n');
   const headers={'Content-Type':'text/event-stream'};
   if(!holdRecovery){finishPending();return new Response(frames.join(''),{headers});}
   return new Response(new ReadableStream({start(controller){
    const encoder=new TextEncoder();
    let closed=false,next=1;
    const close=()=>{if(!closed){closed=true;controller.close();}};
    init?.signal?.addEventListener('abort',close,{once:true});
    controller.enqueue(encoder.encode(frames[0]));
    advanceRecovery=()=>{if(!closed&&next<frames.length)controller.enqueue(encoder.encode(frames[next++]));};
    finishRecovery=()=>{
     if(closed)return;
     finishPending();
     controller.enqueue(encoder.encode(frames.slice(next).join('')));
     close();
    };
   }}),{headers});
  }
  if(/^\/api\/v1\/conversations\/[^/]+\/artifacts$/.test(path))return reply([...artifacts.values()].filter(item=>item.conversation_id===decodeURIComponent(path.split('/')[4]!)));
  if(method==='GET'&&path==='/api/v1/artifact-types')return Response.json(Array.from(artifactTypes, ([name, display_mode]) => artifactTypeWire({
    id: name + '-type', name, display_mode, source: 'system', render_spec: undefined, example_content: undefined, ...artifactViews.get(name),
  })));
  if(method==='GET'&&artifacts.has(decodeURIComponent(path.split('/').at(-1)!)))return reply(artifacts.get(decodeURIComponent(path.split('/').at(-1)!)));
  if(path==='/api/v1/admin/scopes/effective-config'&&method==='POST'&&Array.isArray(body.path)){
   const leaf=body.path.at(-1);
   const effectivePath=leaf?base.core.scopePaths.get(leaf.scope_id)?.path:[];
   return reply({provider_id:body.provider_id,path:effectivePath??[],config:{},sources:[],resource_bindings:[],resource_decisions:[],tool_decisions:[]});
  }
  if(path==='/api/v1/conversations'){
   if(method==='POST'){const value={...initial,id:crypto.randomUUID(),agent_id:body.agent_id,title:'New conversation',origin_id:body.origin_id,origin_metadata:body.origin_metadata};conversations.set(String(value.id),value);messages.set(String(value.id),[]);return reply({conversation:value});}
   const title=url.searchParams.get('title_query')?.toLocaleLowerCase(),attention=url.searchParams.get('attention_status');
   const entries=[...conversations.keys()].map(conversationInfo)
    .filter(entry=>!title||String((entry as {title?:unknown}).title??'').toLocaleLowerCase().includes(title))
    .filter(entry=>!attention||entry.attention_status===(attention==='none'?null:attention));
   const offset=Number(url.searchParams.get('cursor')??0),limit=Number(url.searchParams.get('limit')??50);
   const next=offset+limit;
   return reply({conversations:entries.slice(offset,next),next_cursor:next<entries.length?String(next):null,has_more:next<entries.length});
  }
  const attention = path.match(/^\/api\/v1\/conversations\/([^/]+)\/(?:attention\/dismiss|markers(?:\/([^/]+)\/resolve)?)$/);
  if (attention) {
   const id = decodeURIComponent(attention[1]!);
   if (!conversations.has(id)) return Response.json({ detail: 'Not found' }, { status: 404 });
   if (method === 'GET') {
    const active = activeMarkers(id);
    return reply({ markers: active, total: active.length, limit: 100, offset: 0 });
   }
   if (conversations.get(id)?.access_level === 'viewer') return Response.json({ detail: 'Forbidden' }, { status: 403 });
   const single = attention[2];
   const ids: string[] = single ? [decodeURIComponent(single)] : Array.isArray(body.marker_ids) ? body.marker_ids : [];
   const selected = ids.map(markerId => markers.get(markerId));
   if (!ids.length || selected.some(marker => marker?.conversation_id !== id)) return Response.json({ detail: 'Not found' }, { status: 404 });
   const timestamp = new Date().toISOString();
   const resolved = selected.map(marker => {
    const next = { ...marker, state: 'resolved', resolved_at: timestamp, updated_at: timestamp };
    markers.set(String(marker!.id), next);
    return next;
   });
   return single ? reply(resolved[0]) : reply({ markers: resolved });
  }
  const titleUpdate = method === 'PATCH' && path.match(/^\/api\/v1\/conversations\/([^/]+)$/);
  if (titleUpdate && typeof body.title === 'string') {
   const id = decodeURIComponent(titleUpdate[1]!);
   const conversation = conversations.get(id);
   if (!conversation) return Response.json({detail:'Not found'},{status:404});
   conversation.title = body.title;
   return reply(conversationInfo(id));
  }
  const match=path.match(/^\/api\/v1\/conversations\/([^/]+)(\/messages|\/timeline)?$/);
  if(match){const id=decodeURIComponent(match[1]!);if(!conversations.has(id))return Response.json({detail:'Not found'},{status:404});if(match[2]==='/timeline')return reply({conversation:conversationInfo(id),messages:messages.get(id),markers:activeMarkers(id)});return match[2]?reply({messages:messages.get(id),total:messages.get(id)!.length,limit:100,offset:0}):reply({...conversationInfo(id),messages:messages.get(id)});}
  const runMatch=path.match(/^\/api\/v1\/conversations\/([^/]+)\/runs$/);if(runMatch){const records=runReceiptVisible?runs.get(decodeURIComponent(runMatch[1]!))??[]:[];return reply({runs:records,total:records.length,limit:100,offset:0});}
  const selection=path.match(/^\/api\/v1\/conversations\/([^/]+)\/compare\/select$/);
  if(selection&&method==='POST'){
   const id=selection[1]!, rows=messages.get(id)??[];
   const metadata=(row:Record<string,unknown>)=>row.metadata as Record<string,unknown>|undefined;
   const wanted=rows.find(row=>metadata(row)?.root_call_id===body.root_call_id);
   const group=wanted&&metadata(wanted)?.compare_group_id;
   if(!group)return Response.json({detail:'Comparison variant not found'},{status:404});
   const discarded=rows.filter(row=>row!==wanted&&metadata(row)?.compare_group_id===group);
   messages.set(id,rows.filter(row=>!discarded.includes(row)));
   return reply({conversation_id:id,kept_root_call_id:body.root_call_id,discarded_root_call_ids:discarded.map(row=>metadata(row)?.root_call_id),parts_replaced:discarded.length});
  }
  const part=path.match(/^\/api\/v1\/conversations\/([^/]+)\/parts\/([^/]+)(\/feedback)?$/);
  if(part){
   const [,id,partId,feedback]=part;
   const rows=messages.get(id!);
   const index=rows?.findIndex(message=>message.id===partId)??-1;
   if(!rows||index<0)return Response.json({detail:'Part not found'},{status:404});
   if(method==='PATCH'&&feedback&&rows[index]?.role==='assistant'){
    rows[index]={...rows[index],feedback:body.feedback};
    return reply({success:true,conversation_id:id,part_id:partId,feedback:body.feedback,feedback_updated_at:null});
   }
   if(method==='DELETE'&&!feedback&&rows[index]?.role==='user'){
    rows.splice(index);
    return new Response(null,{status:204});
   }
  }
  const chatAgentId=method==='POST'&&path.match(/^\/api\/v1\/agents\/([^/]+)\/chat$/)?.[1];
  if(chatAgentId&&base.core.roots.some(agent=>agent.id===chatAgentId)){
   const id=String(body.conversation_id),rows=messages.get(id)!,conversation=conversations.get(id)!;
   const anchor=body.regenerate_after_user_part_id;
   if(anchor){
    const index=rows.findIndex(message=>message.id===anchor&&message.role==='user');
    if(index===-1)return Response.json({detail:'Regeneration prompt not found'},{status:400});
    rows.splice(index+1);
   }
   const previousAgentId=conversation.agent_id;
   const changes:{kind?:string;from_id?:string;to_id?:string;from_reasoning:Record<string,unknown>&{mode?:string;effort?:string};to_reasoning:Record<string,unknown>&{mode?:string;effort?:string}}[]=Array.isArray(body.chat_configuration_changes)?body.chat_configuration_changes:[];
   const modelChange=changes.find(item=>item.kind==='model');
   if(modelChange&&(modelChange.to_id!==body.model||!body.reasoning||!modelChange.to_reasoning||
     !sameReasoning(modelChange.to_reasoning,body.reasoning))){
    return Response.json({detail:'The configuration change must match the applied model and reasoning'},{status:400});
   }
   if(previousAgentId!==chatAgentId&&conversation.origin_type!==null&&conversation.origin_type!=='user_chat')return Response.json({detail:'Conversation agent mismatch'},{status:404});
   conversation.agent_id=chatAgentId;
   conversation.has_active_generation=true;
   const change=changes.find(item=>item.kind==='root_agent');
   if(change&&change.from_id===previousAgentId&&change.to_id===chatAgentId){
    const from=base.core.roots.find(agent=>agent.id===change.from_id)?.display_name;
    const to=base.core.roots.find(agent=>agent.id===change.to_id)?.display_name;
    rows.push({id:'ctx_chat_configuration_'+String(body.message_id)+'_root_agent',type:'event',role:'event',content:`Root agent changed from ${from} to ${to}.`,
     metadata:{trigger_type:'chat_configuration_changed',chat_change_kind:'root_agent',chat_change_from_id:change.from_id,chat_change_to_id:change.to_id,chat_change_from:from,chat_change_to:to}});
   }
   if(modelChange){
    const models=creationModels(base.core.state);
    const from=models.find(model=>model.id===modelChange.from_id)?.name??modelChange.from_id;
    const to=models.find(model=>model.id===modelChange.to_id)?.name??modelChange.to_id;
    const effortLabel = (config: {mode?: string; effort?: string}) => config.mode === 'disabled' ? 'Off' :
     config.effort ? config.effort[0]!.toUpperCase() + config.effort.slice(1) : 'Default';
    const fromEffort = effortLabel(modelChange.from_reasoning);
    const toEffort = effortLabel(modelChange.to_reasoning);
    const display = [
     modelChange.from_id !== modelChange.to_id && `Model changed from ${from} to ${to}.`,
     fromEffort !== toEffort && `Reasoning effort changed from ${fromEffort} to ${toEffort}.`,
    ].filter(Boolean).join(' ');
    rows.push({id:'ctx_chat_configuration_'+String(body.message_id)+'_model',type:'event',role:'event',content:display,timestamp:Date.now(),
     metadata:{trigger_type:'chat_configuration_changed',chat_change_kind:'model',chat_change_from_id:modelChange.from_id,chat_change_to_id:modelChange.to_id,
      chat_change_from:from,chat_change_to:to,chat_change_reasoning_effort_from_display:fromEffort,chat_change_reasoning_effort_to_display:toEffort}});
   }
   if(!anchor)rows.push({id:body.message_id,role:'user',content:body.message,attachments:
    Array.isArray(body.attachment_ids)?body.attachment_ids.flatMap((id:string)=>{
     const file=uploadedFiles.get(id);
     return file?[{file_id:id,original_name:file.name,file_type:file.type,file_size:file.size}]:[];
    }):undefined});
   const run={id:'run-'+String(body.message_id),conversation_id:id,message_id:body.message_id,status:'running',done:false};runs.set(id,[run,...(runs.get(id)??[])]);
   const variants=Array.isArray(body.response_variants)?(body.response_variants as {model?:string;temperature?:number}[]).map((variant,index)=>({
    callId:'comparison-root-v'+index,answer:['Start with a pilot rollout.','Roll out to two regions first.'][index],
    metadata:{compare_group_id:'comparison-'+body.message_id,variant_index:index,root_call_id:'comparison-root-v'+index,
     model:variant.model??body.model??(base.core.roots.find(agent=>agent.id===chatAgentId) as {llm_config?:{model?:string}}|undefined)?.llm_config?.model,temperature:variant.temperature},
   })):undefined;
   const events=variants?.flatMap((variant,index)=>[
    {type:'delta',call_id:variant.callId,root_call_id:variant.callId,seq:2*index+1,content:variant.answer,metadata:variant.metadata},
    {type:'end',call_id:variant.callId,root_call_id:variant.callId,seq:2*index+2,content:{role:'agent',result:variant.answer},metadata:variant.metadata},
   ])??script??[{type:'delta',call_id:'root-call',seq:1,content:answer.slice(0,6)},{type:'start',call_id:'tool-call',parent_call_id:'root-call',root_call_id:'root-call',seq:2,content:{name:'read_notes',role:'tool',input:{source:'notes'}}},{type:'end',call_id:'tool-call',parent_call_id:'root-call',root_call_id:'root-call',seq:3,content:{name:'read_notes',result:'Read the notes',duration:1},metadata:{content_type:'json'}},{type:'delta',call_id:'root-call',seq:4,content:answer.slice(6)},{type:'end',call_id:'root-call',seq:5,content:{role:'agent',result:answer}}];
   const finish=()=>{
    const model=body.model??(base.core.roots.find(agent=>agent.id===chatAgentId) as {llm_config?:{model?:string}}|undefined)?.llm_config?.model;
    const reasoning=body.reasoning?.effort??body.reasoning_effort;
    if(variants)rows.push(...variants.map(variant=>({
     id:'answer-'+String(body.message_id)+'-'+variant.metadata.variant_index,role:'assistant',content:variant.answer,
     status:'completed',request_user_part_id:body.message_id,call_id:variant.callId,metadata:variant.metadata,
    })));
    else rows.push({id:'answer-'+String(body.message_id),role:'assistant',content:answer,status:'completed',request_user_part_id:anchor??body.message_id,
     metadata:{model,reasoning_effort:reasoning,...(savedEvents?{root_call_id:'root-call'}:{})},
     ...(savedEvents?{unifiedEvents:savedEvents}:{call_id:'root-call'})});
    conversations.get(id)!.has_active_generation=false;run.status='completed';run.done=true;
   };
   if(!hold){if(recovery)finishPending=finish;else finish();return new Response(events.map(event=>'data: '+JSON.stringify(event)+'\n\n').join(''),{headers:{'Content-Type':'text/event-stream'}});}
   return new Response(new ReadableStream({start(controller){let closed=false,next=0;const close=()=>{if(!closed){closed=true;controller.close();}};firstFrame=()=>{if(!closed&&next<events.length)controller.enqueue(new TextEncoder().encode('data: '+JSON.stringify(events[next++])+'\n\n'));};advance=()=>{if(closed)return;firstFrame();if(next===events.length){if(recovery)finishPending=finish;else finish();close();}};if(!gate)firstFrame();release=()=>{
    rows.push({id:'answer-'+String(body.message_id),role:'assistant',content:cancelledEvents?answer:answer.slice(0,6),
     ...(cancelledEvents?{status:'completed',metadata:{root_call_id:'root-call'},unifiedEvents:cancelledEvents,request_user_part_id:body.message_id}:{status:'cancelled'})});
    conversations.get(id)!.has_active_generation=false;run.status='cancelled';run.done=true;if(terminalCancellation&&!closed)controller.enqueue(new TextEncoder().encode('data: '+JSON.stringify({type:'run_cancelled',content:{conversation_id:id,conversation_run_id:run.id,message_id:body.message_id}})+'\n\n'));close();};init?.signal?.addEventListener('abort',close,{once:true});started();}}),{headers:{'Content-Type':'text/event-stream'}});
  }
  const runCancel = method === 'POST' && path.match(/^\/api\/v1\/runs\/([^/]+)\/cancel$/);
  if (runCancel) {
   const runId = decodeURIComponent(runCancel[1]!);
   const target = [...runs.values()].flat().find(run => run.id === runId);
   if (!target) return Response.json({ detail: 'Run not found' }, { status: 404 });
   const pending = pendingCancellations-- > 0;
   if (!pending || terminalCancellation) {
    if (!target.done) release();
    target.done = true;
    target.status = 'cancelled';
    conversations.get(String(target.conversation_id))!.has_active_generation = false;
   }
   return reply({ success: true, fully_cancelled: !pending, retryable: pending,
    status: pending ? 'cancellation_requested' : 'cancelled', run_id: runId,
    conversation_id: target.conversation_id, message_id: target.message_id });
  }
  return base.fetcher(input,init);
 };
 return{base,conversations,messages,runs,artifacts,artifactTypes,artifactViews,markers,followSaved,backgroundTasks,watchBackground,answer(text:string){answer=text;},events(values:Record<string,unknown>[]){script=structuredClone(values);},saveTimeline(values:Record<string,unknown>[]){savedEvents=structuredClone(values);},saveCancelledTimeline(values:Record<string,unknown>[]){cancelledEvents=structuredClone(values);},recovery(values:Record<string,unknown>[],holdAfterFirst=false){recovery=structuredClone(values);holdRecovery=holdAfterFirst;},advanceRecovery(){advanceRecovery();},finishRecovery(){finishRecovery();},hideRunReceipt(){runReceiptVisible=false;},revealRunReceipt(){runReceiptVisible=true;},calls,failures,fetcher,streamStarted,enableAttachments(){attachments=true;},hold(beforeFirstFrame=false){hold=true;gate=beforeFirstFrame;},advance(){advance();},cancelPending(count=1){pendingCancellations=count;},terminalOnCancel(){terminalCancellation=true;},releaseFirstFrame(){firstFrame();},release(){release();}};
}
