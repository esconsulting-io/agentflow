import {sdk3Wire,toolWire,skillWire,artifactTypeWire,artifactWire} from './sdk3-contract.ts';
import {sdkToolsApi} from './sdk-tools-api.ts';
import {artifactTypes} from './artifacts-api.ts';
import {rootId} from './sdk-agents-api.ts';
import {resourceAuthor} from './resource-author.ts';
export function sdkArtifactsApi(){
 const base=sdkToolsApi(),types=artifactTypes().map(artifactTypeWire) as Record<string,unknown>[];
 const conversation={id:'conversation-sdk-tools',agent_id:resourceAuthor.id as string,title:'Artifact design',created_at:'2026-11-15T04:00:00Z',updated_at:'2026-11-15T04:00:00Z'};
 const failures=new Map<string,number>(),lostAfter=new Set<string>();
 const control={invalidFinalization:false,childEvents:false};
 const drafts:Record<string,unknown>[]=[{id:'draft-renderer-one',conversation_id:'conversation-sdk-tools',artifact_type:'draft_artifact_renderer',content:{mdx:{catalog_id:'basic',source:'@surface summary catalog=basic\n@root\n<Text id="title">{{ /title }}</Text>',retained:'catalog metadata'},example_data:{'/title':'Generated title'},label:'Generated renderer',metadata:{saved:false},retained:{nested:['keep']}},state:{},metadata:{saved:false},preview:null,created_at:'2026-11-15T04:00:00Z',updated_at:'2026-11-15T04:00:00Z'}].map(artifactWire);
 const calls:{path:string;method:string;body:Record<string,unknown>;scope:string|null}[]=[];
 let before:((path:string,method:string)=>Promise<void>)|null=null;
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET';
  const body=init?.body?JSON.parse(String(init.body)):{};
  calls.push({path,method,body:structuredClone(body),scope:new Headers(init?.headers).get('X-AgentFlow-Scope-Path')});
  if(before)await before(path,method);init?.signal?.throwIfAborted();
  const status=failures.get(method+' '+path);if(status)return Response.json({detail:'Synthetic rejection'},{status});
  const reply=(value:unknown)=>Response.json(sdk3Wire(structuredClone(value)));
  if(path==='/api/v1/conversations'&&method==='POST'){conversation.agent_id=String(body.agent_id);return reply({conversation});}
  if(path==='/api/v1/conversations/'+conversation.id)return reply(conversation);
  if([`/api/v1/agents/${rootId}/chat`,`/api/v1/agents/${resourceAuthor.id}/chat`].includes(path)&&method==='POST')return new Response([...(control.childEvents?[{type:'delta',call_id:'child-call',parent_call_id:'call-renderer',root_call_id:'call-renderer',content:'Child text'},{type:'error',call_id:'child-call',parent_call_id:'call-renderer',root_call_id:'call-renderer',content:'Handled child failure'}]:[]),{type:'delta',call_id:'call-renderer',content:'Designing…'},{type:'end',call_id:'call-renderer',content:{role:'agent',result:'Designed the generated renderer.'}}].map(frame=>'data: '+JSON.stringify(frame)+'\n\n').join(''),{headers:{'Content-Type':'text/event-stream'}});
  if(path==='/api/v1/conversations/conversation-sdk-tools/artifacts')return reply(drafts);
  const instance=path.match(/^\/api\/v1\/artifacts\/([^/]+)(\/content)?$/);
  if(instance){const draft=drafts.find(item=>item.id===instance[1]);if(!draft)return Response.json({detail:'Missing draft'},{status:404});if(method==='PATCH'&&instance[2]){draft.content=structuredClone(body.content);draft.content_hash=JSON.stringify(draft.content);draft.updated_at='2026-11-15T04:01:00Z';if(lostAfter.delete(method+' '+path))throw Error('Synthetic lost acknowledgement');}return reply(draft);}
  if(path==='/api/v1/artifact-types/from-draft'&&method==='POST'){
   const draft=drafts.find(item=>item.id===body.draft_id);if(!draft)return Response.json({detail:'Missing draft'},{status:404});
   const type={...structuredClone(types[1]),id:'created-type-one',name:'created_renderer',label:'Generated renderer'};if(!types.some(item=>item.id===type.id))types.push(type);draft.state={...(draft.state as object),saved:true,saved_artifact_id:type.id};
   if(lostAfter.delete(method+' '+path))throw Error('Synthetic lost acknowledgement');return reply(control.invalidFinalization?{message:'Accepted without identity'}:type);
  }
  if(path===`/api/v1/agents/${rootId}/artifact-types/created-type-one`&&method==='PUT'){
   if(!(base.core.configs[rootId].artifact_type_ids as string[]).includes('created-type-one'))(base.core.configs[rootId].artifact_type_ids as string[]).push('created-type-one');
   if(lostAfter.delete(method+' '+path))throw Error('Synthetic lost acknowledgement');return reply(types.find(type=>type.id==='created-type-one'));
  }
  if(path==='/api/v1/artifact-types')return reply(types);
  if(path===`/api/v1/agents/${rootId}/artifact-types`)return reply(types.filter(type=>(base.core.configs[rootId].artifact_type_ids as string[]).includes(String(type.id))));
  const match=path.match(/^\/api\/v1\/artifact-types\/([^/]+)(\/availability)?$/);
  if(match){
   const type=types.find(type=>type.id===decodeURIComponent(match[1]!));if(!type)return Response.json({detail:'Missing type'},{status:404});
   if(method==='PATCH'){if(!base.identity.admin)return Response.json({detail:'Denied'},{status:403});Object.assign(type,body);if(lostAfter.delete(method+' '+path))throw Error('Synthetic lost acknowledgement');}
   return reply(type);
  }
  return base.fetcher(input,init);
 };
 return{base,types,drafts,control,failures,lostAfter,calls,fetcher,setBefore(value:typeof before){before=value;}};
}
