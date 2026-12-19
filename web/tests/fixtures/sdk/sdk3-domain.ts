
import type {WireDomain,WireRequest,AgentTarget} from './types.ts';
import {agentWire,toolWire,skillWire,artifactTypeWire,knowledgeBaseWire as baseWire,guardrailWire,promptBlockWire} from '../sdk3-contract.ts';
import agentTemplate from '../sdk3-agent-summary.json' with {type:'json'};
import {rootId,type WireState} from './state.ts';
import {createDomain} from './create.ts';
import {coreMemoryPolicyDefaults,configDomain} from './config.ts';
import {instructionsDomain,promptDefaults} from './instructions.ts';
import {promptBuilderDomain} from './prompt-builder.ts';
import {deleteDomain} from './delete.ts';
import {knowledgeBaseVisible} from './knowledge-bases.ts';
import {knowledgeBasePaging} from './resources.ts';
import {toolApprovals} from './resources.ts';
const resourceKinds={tools:['tools','tool_ids',toolWire],skills:['skills','skill_ids',skillWire],'artifact-types':['artifactTypes','artifact_type_ids',artifactTypeWire],'knowledge-bases':['knowledgeBases','knowledge_base_ids',baseWire],guardrails:['guardrails','guardrail_ids',guardrailWire]} as const;
const assignedOnly=new WeakMap<WireState,Map<string,Record<string,unknown>>>();
export function seedAssignedOnly(state:WireState,kind:string,row:Record<string,unknown>){if(!assignedOnly.has(state))assignedOnly.set(state,new Map());assignedOnly.get(state)!.set(kind+':'+row.id,row);}
const assignedRow=(state:WireState,kind:string,id:string)=>assignedOnly.get(state)?.get(kind+':'+id);
export const sdk3Domain:WireDomain={name:'sdk3',async handle(request){
 const {state,path,method,body}=request,all=()=>[...new Map<string,Record<string,unknown>&{id:string;name:string;label?:unknown;display_name?:unknown;display_name_override?:unknown;llm_config?:Record<string,unknown>}>([...state.roots,...state.subs].map(row=>[row.id,row])).values()];
 if(path==='/api/v1/icons'&&method==='GET')return request.reply({icons:[],can_manage:false,max_icons:100,max_upload_bytes:1048576});
 const find=(id:string)=>all().find(row=>row.id===id),agent=(id:string,detail=false)=>{const row=find(id);return row?agentWire(row,{...state.configs[id],...(row.llm_config?{llm_config:{...state.configs[id]?.llm_config,...row.llm_config}}:{})},((state.configs[id]?.parent_ids??[])as string[]).flatMap(parent=>{const row=find(parent);return row?[row]:[];}),detail):null;};
 const catalog=(kind:keyof typeof resourceKinds)=>state.catalogs[resourceKinds[kind][0]];
 if(path==='/api/v1/agents'&&method==='GET')return request.reply(all().map(row=>agent(row.id)));
 if(path==='/api/v1/agents'&&method==='POST'){
  const id=Array.isArray(body.parent_ids)&&body.parent_ids[0]||rootId;
  const target:AgentTarget={id:String(id),root:String(id),sub:false,base:'/api/v1/agents',rest:'/subagents'};
  const result=await createDomain.handle?.({...request,target});if(!result||!result.ok)return result;
  const created=await result.json();return Response.json(agent(String(created.id),true),{status:201});
 }
 if(path==='/api/v1/agents/new-agent-template'&&method==='GET')return request.reply({tool_ids:[],knowledge_base_ids:[],skill_ids:[],artifact_type_ids:[],mention_type_ids:[],parent_ids:[rootId],prompt_block_ids:promptDefaults(state).blockIds,resolved_llm_config:agentTemplate.resolved_llm_config});
 if(path==='/api/v1/agents/new-agent-template/prompt-blocks'&&method==='GET'){
  const result=await instructionsDomain.handle?.({...request,path:'/api/v1/agent/prompts/block-defaults'});if(!result||!result.ok)return result;
  const value=await result.json();return request.reply({...value,blocks:value.blocks.map(promptBlockWire)});
 }
 if(path==='/api/v1/agents/preview'&&method==='POST')return instructionsDomain.handle?.({...request,path:'/api/v1/agent/prompts/prospective-full-preview'});
 const found=/^\/api\/v1\/agents\/([^/]+)(\/.*)?$/.exec(path);
 if(found){
  const id=decodeURIComponent(found[1]!),rest=found[2]??'',row=find(id);if(!row)return request.reply({code:'agent_not_found',message:`Agent '${id}' not found.`,details:{agent_id:id}},404);
  const target:AgentTarget={id,root:state.parents.get(id)??id,sub:state.subs.some(row=>row.id===id),base:'/api/v1/agents/'+id,rest};
  if(!rest&&(method==='GET'||method==='PATCH')){
   if(method==='PATCH'){const before=row.name;const result=request.applyPatch(target,'config');if(result)return result;if(request.writesEnabled){if(typeof body.name==='string'&&!row.label&&row.display_name===before)row.display_name=body.name;if(body.memory_policy&&typeof body.memory_policy==='object')state.configs[id].memory_policy={...coreMemoryPolicyDefaults,...body.memory_policy};if('label'in body)row.label=body.label;if('display_name_override'in body){row.display_name_override=body.display_name_override;row.display_name=body.display_name_override??row.label??row.name;}}}
   if(method==='PATCH'&&request.writesEnabled){
    if('icon'in body)Object.assign(row,{icon:body.icon,icon_display:body.icon,icon_url:null});
    if('icon_color'in body)Object.assign(row,{icon_color:body.icon_color});
   }
   return request.reply(agent(id,true));
  }
  if(!rest&&method==='DELETE'){
   const result=await deleteDomain.handle?.({...request,path:'/api/v1/agent/'+id});return result?.ok?request.empty():result;
  }
  if(rest==='/sub-agents'&&method==='GET')return request.reply(all().filter(child=>((state.configs[child.id]?.parent_ids??[])as string[]).includes(id)).map(child=>agent(child.id)));
  const child=/^\/sub-agents\/([^/]+)$/.exec(rest);
  if(child&&(method==='PUT'||method==='DELETE')){const childId=decodeURIComponent(child[1]!),config=state.configs[childId];if(!config)return request.fail(404);if(method==='PUT'){const seen=new Set<string>();const reaches=(from:string):boolean=>{if(from===childId)return true;if(seen.has(from))return false;seen.add(from);return ((state.configs[from]?.parent_ids??[])as string[]).some(reaches);};if(reaches(id))return request.fail(409,`Parent agent '${id}' would create a relationship cycle`);}if(request.writesEnabled){const parents=(config.parent_ids??[])as string[];const next=method==='PUT'?[...new Set([...parents,id])]:parents.filter(parent=>parent!==id);config.parent_ids=next;if(next.length)state.parents.set(childId,next[0]);else state.parents.delete(childId);}return method==='DELETE'?request.empty():request.reply(agent(childId));}
  if(rest==='/prompt-blocks'||rest==='/prompt-blocks/preview'){
   const legacy={...target,rest:rest.endsWith('/preview')?'/prompts/full-preview':method==='PUT'?'/prompts/config':'/prompts/blocks'};
   const mapped={...request,target:legacy};const response=await instructionsDomain.handle?.(mapped)??await promptBuilderDomain.handle?.(mapped);if(!response||!response.ok)return response;
   if(rest.endsWith('/preview'))return response;
   const prompt=state.prompts.get(id)!;const listing=await instructionsDomain.handle?.({...request,method:'GET',target:{...target,rest:'/prompts/blocks'}});const value=await listing!.json();return request.reply({...value,...prompt.config,blocks:value.blocks.map(promptBlockWire)});
  }
  const resource=/^\/(tools|skills|artifact-types|knowledge-bases|guardrails)(?:\/([^/]+))?$/.exec(rest);
  if(resource){
   const kind=resource[1]as keyof typeof resourceKinds,[,field,build]=resourceKinds[kind],assigned=state.configs[id][field]as string[],resourceId=resource[2]&&decodeURIComponent(resource[2]);
   if(!resourceId&&method==='GET')return request.reply(assigned.flatMap(id=>{const item=catalog(kind).find(item=>item.id===id)??assignedRow(state,kind,id);return item?[item]:[];}).map(item=>{const value=build({...item,...(kind==='tools'?{approval_required:toolApprovals(state).get(id+':'+item.id)??item.approval_required}:{})},kind==='tools');return kind==='guardrails'?{...value,assignment:{...guardrailWire(item),instance_id:'assignment-'+item.id}}:value;}));
   if(resourceId&&(method==='PUT'||method==='DELETE')){const item=catalog(kind).find(item=>item.id===resourceId)??assignedRow(state,kind,resourceId);if(!item)return request.fail(404);if(request.writesEnabled){(state.configs[id] as Record<string,unknown>)[field]=method==='PUT'?[...new Set([...assigned,resourceId])]:assigned.filter(value=>value!==resourceId);if(kind==='tools'&&typeof body.approval_required==='boolean')toolApprovals(state).set(id+':'+resourceId,body.approval_required);}return method==='DELETE'?request.empty():request.reply(kind==='guardrails'?{...guardrailWire(item),assignment:{...guardrailWire(item),instance_id:'assignment-'+item.id}}:build({...item,...(kind==='tools'?{approval_required:toolApprovals(state).get(id+':'+resourceId)??item.approval_required}:{} )},kind==='tools'));}
  }
 }
 const resource=/^\/api\/v1\/(tools|skills|artifact-types|knowledge-bases|guardrails)(?:\/([^/]+))?$/.exec(path);
 if(resource&&method==='GET'){
  const kind=resource[1]as keyof typeof resourceKinds,[,,build]=resourceKinds[kind],id=resource[2]&&decodeURIComponent(resource[2]);
  if(!id){let rows=catalog(kind).filter(item=>(request.url.searchParams.get('include_unavailable')==='true'||item.available!==false&&item.enabled!==false)&&(kind!=='knowledge-bases'||knowledgeBaseVisible(state,request.call,item)));if(kind==='knowledge-bases'){const mode=knowledgeBasePaging(state),offset=mode.ignoreOffset?0:Number(request.url.searchParams.get('offset')??0),limit=Math.min(Number(request.url.searchParams.get('limit')??100),mode.cap??Infinity);rows=rows.slice(offset,offset+limit);}return request.reply(rows.map(item=>build(item)));}
  if(kind==='tools'||kind==='guardrails'){const item=catalog(kind).find(row=>row.id===id);return item?request.reply(build(item)):request.fail(404);}
 }
 return undefined;
}};
