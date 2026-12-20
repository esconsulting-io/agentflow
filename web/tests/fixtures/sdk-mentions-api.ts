import {sdkToolsApi} from './sdk-tools-api.ts';

export function sdkMentionsApi(){
 const base=sdkToolsApi();
 const records:Record<string,unknown>[]=[{id:'mention-sdk-a',key:'sdk_priority',label:'SDK Priority',description:'Saved through Core',trigger:'@',icon:'tag',icon_color:'gray',provider_key:'static',source_config:{options:[{id:'high',name:'High',subtitle:'Urgent'}],opaque:'retained'},display_config:{},drawer_config:{kind:'none'},hover_config:{},enrichment_config:{},ref_config:{},is_system:false,is_enabled:true,locked:false,source:'tenant',origin:'user',created_by_user_id:'sdk-tools-user',created_at:null,updated_at:null}];
 const providers=[{key:'static',label:'Manual choices',description:'Saved choices',generic_search_available:true,generic_hydration_available:true,custom_config_available:true,config_schema:{},integration_id:null}];
 const calls:{path:string;method:string;body:Record<string,unknown>;headers:Headers;search:string}[]=[],failures=new Map<string,number>(),malformed=new Map<string,unknown>(),lostAfter=new Set<string>();
 let before:((path:string,method:string)=>Promise<void>)|null=null,serial=0;
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',body:Record<string,unknown>=init?.body?JSON.parse(String(init.body)):{};
  calls.push({path,method,body:structuredClone(body),headers:new Headers(init?.headers),search:url.search});
  if(before)await before(path,method);init?.signal?.throwIfAborted();
  const key=method+' '+path,deny=(status:number)=>Response.json({detail:'Synthetic mention rejection'},{status});
  if(path.startsWith('/api/v1/admin/')&&!base.identity.admin)return deny(403);
  if(failures.has(key))return deny(failures.get(key)!);
  const canonical=(value:unknown):unknown=>Array.isArray(value)?value.map(canonical):value&&typeof value==='object'&&'id'in value&&'key'in value?(()=>{const row=value as Record<string,unknown>;return {...row,name:row.name??row.key,source:row.is_system?'system':'custom',available:row.available??row.is_enabled,editable:!row.locked&&!row.is_system,default_for_new_agent:false,agents:[],searchable:true,source_connected:true,source_config:base.identity.admin&&!row.locked&&!row.is_system?row.source_config??null:null};})():value;
  const reply=(value:unknown)=>Response.json(structuredClone(malformed.has(key)?malformed.get(key):canonical(value)));
  const accepted=(value:unknown)=>{if(lostAfter.delete(key))throw Error('Synthetic lost acknowledgement');return reply(value);};
  if(path.startsWith('/api/v1/mention-types')){
   const managing=method!=='GET'||url.searchParams.get('include_source_config')==='true';
   if(managing&&!base.identity.admin)return deny(403);
   if(path==='/api/v1/mention-types/providers')return reply(providers);
   if(path==='/api/v1/mention-types'){
    if(method==='POST'){if(records.some(row=>row.key===body.name))return deny(409);const row={...records[0],...structuredClone(body),id:'mention-created-'+ ++serial,key:body.name,is_enabled:true,is_system:false,locked:false};records.push(row);return accepted(row);}
    return reply(records);
   }
   const match=path.match(/^\/api\/v1\/mention-types\/([^/]+)(\/(search|enabled))?$/),id=match?decodeURIComponent(match[1]!):'',row=records.find(row=>row.id===id||row.key===id);
   if(!row)return deny(404);
   if(method==='GET'&&url.searchParams.get('include_source_config')==='true'&&(row.is_system||!row.created_by_user_id))return deny(409);
   if(match?.[3]==='search')return reply(row.is_enabled?row.source_config&&typeof row.source_config==='object'?(row.source_config as {options?:unknown[]}).options??[]:[]:[]);
   if(method==='DELETE'){records.splice(records.indexOf(row),1);return accepted({message:'Deleted'});}
   if(method==='PATCH'){if(match?.[3]==='enabled'){row.is_enabled=body.enabled;return accepted(null);}Object.assign(row,structuredClone(body),typeof body.available==='boolean'?{is_enabled:body.available}:{});return accepted(row);}
   if(url.searchParams.get('include_source_config')==='true')return reply(row);
   return reply(row);
  }
  return base.fetcher(input,init);
 };
 return{base,records,providers,calls,failures,malformed,lostAfter,fetcher,setBefore(value:typeof before){before=value;}};
}
export function sdkMentionsTenantsApi(){
 const a=sdkMentionsApi(),b=sdkMentionsApi();a.base.identity.tenant='mentions-a';b.base.identity.tenant='mentions-b';a.records[0]!.label='Tenant A priority';b.records[0]!.label='Tenant B priority';a.records[0]!.description='Saved in A';b.records[0]!.description='Saved in B';
 const fetcher:typeof fetch=async(input,init)=>{const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);if(url.pathname.endsWith('/api/v1/tenants'))return Response.json({detail:"Not Found"},{status:404});
  if(url.pathname.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'mentions-a',role:'admin'},{tenant:'mentions-b',role:'admin'}]);const tenant=new Headers(init?.headers).get('x-agentflow-tenant');return tenant==='mentions-a'?a.fetcher(input,init):tenant==='mentions-b'?b.fetcher(input,init):Response.json({detail:'Select an authorized tenant'},{status:403});};
 return{...a,fetcher,tenants:{a,b}};
}
