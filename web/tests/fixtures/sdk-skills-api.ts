import {sdk3Wire,toolWire,skillWire,artifactTypeWire} from './sdk3-contract.ts';
import {sdkToolsApi} from './sdk-tools-api.ts';
import {rootId} from './sdk-agents-api.ts';
import {resourceAuthor} from './resource-author.ts';

export function sdkSkillsApi(){
 const base=sdkToolsApi();
 const records:Record<string,unknown>[]=[{id:'skill-sdk-a',name:'sdk-appointments',description:'SDK saved appointment guidance.',body:'# SDK appointments\nUse the calendar.',tags:['appointments'],required_tools:['calendar'],agents:['MainAgent'],origin:'user',editable:true,managed:false,revision:7,available:true,default_for_new_agent:false,registered_to_agent:null}];
 const files=new Map<string,Record<string,string>>([['skill-sdk-a',{'references/guide.md':'# SDK guide\nExact saved content.','scripts/check.py':'print("ready")\n'}]]);
 const calls:{path:string;method:string;body:Record<string,unknown>;scope:Record<string,string>}[]=[],failures=new Map<string,number>(),lostAfter=new Set<string>(),malformed=new Map<string,unknown>();
 const conversationMessages=new Map<string,Record<string,unknown>[]>(),conversations=new Map<string,Record<string,unknown>>(),artifacts:Record<string,unknown>[]=[];
 const control:{draftType:string|null;streamFailure:boolean}={draftType:'draft_skill',streamFailure:false};
 let before:((path:string,method:string)=>Promise<void>)|null=null,sequence=0;
 const detail=(row:Record<string,unknown>)=>({...structuredClone(row),files:Object.entries(files.get(String(row.id))??{}).map(([path,content])=>({path,size:new TextEncoder().encode(content).length}))});
 const reply=(value:unknown)=>Response.json(sdk3Wire(structuredClone(value))),deny=(status:number)=>Response.json({detail:'Synthetic SDK Skills rejection'},{status});
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',body:Record<string,unknown>=init?.body?JSON.parse(String(init.body)):{};
  calls.push({path,method,body:structuredClone(body),scope:Object.fromEntries([...new Headers(init?.headers)].filter(([name])=>name.startsWith('x-agentflow-scope-')))});
  if(before)await before(path,method);init?.signal?.throwIfAborted();const key=method+' '+path;
  if(failures.has(key))return deny(failures.get(key)!);if(malformed.has(key))return reply(malformed.get(key));
  const accepted=(value:unknown)=>{if(lostAfter.delete(key))throw Error('Synthetic lost acknowledgement');return reply(value);};
  if(path==='/api/v1/skills/preview')return reply({name:'sdk-imported',description:'Imported through SDK',body:'# Raw imported body',tags:['imported'],required_tools:['calendar'],required_skills:[],required_artifacts:[],frontmatter:{},files:{'references/import.md':'\nExact imported text\n'}});
  if(path==='/api/v1/skills'){
   if(method==='POST'){if(records.some(row=>row.name===body.name))return deny(409);const row:Record<string,unknown>={...records[0],...structuredClone(body),id:'skill-created-'+ ++sequence,origin:'user',editable:true,revision:1};delete row.files;records.push(row);files.set(String(row.id),structuredClone(body.files)as Record<string,string>);return accepted(detail(row));}
   return reply(records.map(detail));
  }
  const fileRoute=path.match(/^\/api\/v1\/skills\/([^/]+)\/files\/(.+)$/);if(fileRoute){const id=decodeURIComponent(fileRoute[1]!),path=decodeURIComponent(fileRoute[2]!),content=files.get(id)?.[path];return content===undefined?deny(404):reply({path,content});}
  const skill=path.match(/^\/api\/v1\/skills\/([^/]+)(\/(content|enabled))?$/);
  if(skill){
   const identity=decodeURIComponent(skill[1]!),row=records.find(row=>row.id===identity||row.name===identity);if(!row)return deny(404);
   if(method==='DELETE'){records.splice(records.indexOf(row),1);files.delete(String(row.id));return accepted({message:'Deleted'});}
   if(method==='PATCH'&&Object.hasOwn(body,'available')){row.available=body.available;return accepted(detail(row));}
   if(method==='PATCH'){if(body.expected_revision!==row.revision)return deny(409);Object.assign(row,structuredClone(body),{revision:Number(row.revision)+1});delete row.files;const saved=files.get(String(row.id))??{};Object.assign(saved,body.files);for(const path of body.delete_files as string[]??[])delete saved[path];files.set(String(row.id),saved);return accepted(detail(row));}
   if(skill[3]==='enabled'&&method==='PATCH'){row.available=body.enabled;row.available=body.enabled;return accepted(detail(row));}
   if(skill[3]==='content'){const path=url.searchParams.get('file_path'),content=path?(files.get(String(row.id))??{})[path]:String(row.body);return content===undefined?deny(404):reply({id:row.id,name:row.name,file_path:path,content});}
   return reply(detail(row));
  }
  if(path==='/api/v1/conversations'&&method==='POST'){const conversation={id:'conversation-skills-'+ ++sequence,agent_id:body.agent_id,title:'Skills SDK authoring',created_at:'2026-11-19T05:00:00Z',updated_at:'2026-11-19T05:00:00Z'};conversations.set(conversation.id,conversation);return accepted({conversation});}
  if(/^\/api\/v1\/conversations\/[^/]+\/messages$/.test(path)){const rows=conversationMessages.get(path.split('/')[4]!)??[];return reply({messages:rows,total:rows.length,limit:500,offset:0});}
  if(/^\/api\/v1\/conversations\/[^/]+$/.test(path)){const conversation=conversations.get(path.split('/')[4]!);if(conversation)return reply(conversation);}
  if([`/api/v1/agents/${rootId}/chat`,`/api/v1/agents/${resourceAuthor.id}/chat`].includes(path)&&method==='POST'){
   const conversation=String(body.conversation_id);if(!conversations.has(conversation))return deny(404);
   if(control.streamFailure)return new Response('data: '+JSON.stringify({type:'error',call_id:'skills-root',content:'provider_rejected_request: synthetic unavailable model'})+'\n\n',{headers:{'Content-Type':'text/event-stream'}});
   conversationMessages.set(conversation,[...(conversationMessages.get(conversation)??[]),{id:body.message_id,role:'user',content:body.message},{id:'assistant-'+body.message_id,role:'assistant',content:control.draftType?'Review the skill draft.':'What representative requests should this skill handle?'}]);
   if(control.draftType&&!artifacts.some(row=>row.conversation_id===conversation))artifacts.push({id:'draft-'+conversation,conversation_id:conversation,artifact_type:control.draftType,version:1,content:{name:'sdk-authored',description:'SDK generated draft',body:'# Generated instructions',tags:['authored'],required_tools:['calendar'],required_skills:[],required_artifacts:[],frontmatter:{},files:{'references/authored.md':'Exact authored file'}},state:{},created_at:'2026-11-19T05:00:00Z',updated_at:'2026-11-19T05:00:00Z'});
   return new Response([{type:'delta',call_id:'skills-root',content:'Designing skill…'},{type:'end',call_id:'skills-root',content:{role:'agent',result:control.draftType?'Review the skill draft.':'What representative requests should this skill handle?'}}].map(frame=>'data: '+JSON.stringify(frame)+'\n\n').join(''),{headers:{'Content-Type':'text/event-stream'}});
  }
  if(/^\/api\/v1\/conversations\/[^/]+\/artifacts$/.test(path))return reply(artifacts.filter(row=>row.conversation_id===decodeURIComponent(path.split('/')[4]!)));
  const artifact=path.match(/^\/api\/v1\/artifacts\/([^/]+)(\/(content|state))?$/);
  if(artifact){const row=artifacts.find(row=>row.id===decodeURIComponent(artifact[1]!));if(!row)return deny(404);if(method==='PATCH'){if(artifact[3]==='content'){if(body.expectedUpdatedAt!==undefined&&body.expectedUpdatedAt!==row.updated_at)return deny(409);row.content=structuredClone(body.content);}else row.state={...row.state as object,...body.state as object};row.version=Number(row.version)+1;row.updated_at='2026-11-19T05:01:00Z';return accepted(row);}return reply(row);}
  const response=await base.fetcher(input,init);
  if(path==='/api/v1/admin/scopes/effective-config'&&method==='GET'&&response.ok){const effective=await response.json();for(const binding of effective.resource_bindings)if(binding.resource_type==='skill'){binding.created_at='2026-11-19T15:00:00Z';binding.updated_at='2026-11-19T15:00:00Z';}for(const decision of effective.resource_decisions)if(decision.resource_type==='skill')decision.strategy='catalog';return reply(effective);}
  return response;
 };
 return{base,records,files,calls,failures,lostAfter,malformed,conversations,artifacts,control,fetcher,setBefore(value:typeof before){before=value;}};
}
export function sdkSkillsTenantsApi(){
 const a=sdkSkillsApi(),b=sdkSkillsApi();a.base.identity.tenant='skills-tenant-a';b.base.identity.tenant='skills-tenant-b';
 a.records[0]!.name='sdk-tenant-a';a.records[0]!.description='Authoritative tenant A';b.records[0]!.name='sdk-tenant-b';b.records[0]!.description='Authoritative tenant B';
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);if(url.pathname.endsWith('/api/v1/tenants'))return Response.json({detail:"Not Found"},{status:404});
  if(url.pathname.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'skills-tenant-a',role:'admin'},{tenant:'skills-tenant-b',role:'admin'}]);const tenant=new Headers(init?.headers).get('x-agentflow-tenant');if(!['skills-tenant-a','skills-tenant-b'].includes(tenant??''))return Response.json({detail:'Synthetic authorized tenant required'},{status:403});return(tenant==='skills-tenant-a'?a:b).fetcher(input,init);};
 return{...a,fetcher,tenants:{a,b}};
}
