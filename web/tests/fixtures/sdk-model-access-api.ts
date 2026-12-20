import {createHash} from 'node:crypto';
import {modelAccessApi} from './model-access-api.ts';
import type {LlmAdminModelOptions} from '../../src/lib/responses/models.ts';

export function modelAccessSdkWire(options:{standalone?:boolean}={}){
 const tenants=new Map<string,ReturnType<typeof modelAccessApi>>();
 const identity={tenant:'sdk-tenant-a',user:'sdk-user-a',admin:true,authenticated:true};
 const grants=new Map<string,'admin'|'member'>([['standalone_dev_a','admin'],['standalone_dev_b','admin']]);
 const state=(tenant=identity.tenant)=>{let value=tenants.get(tenant);if(!value){value=modelAccessApi();const embeddings=new Set([...value.catalog.agentflow_catalog_models,...value.catalog.byo_credential_models].filter(model=>model.category==='embedding').map(model=>model.id));for(const config of value.config.configurations)config.allowed_models=config.allowed_models.filter(id=>!embeddings.has(id));value.config.allowed_models=value.config.configurations.flatMap(config=>config.allowed_models);tenants.set(tenant,value);}return value;};
 const calls:{path:string;method:string;body:Record<string,unknown>;tenant:string;authenticated:boolean;scopeHeaders:Record<string,string>;tenantHeader:string|null}[]=[];
 const failures=new Map<string,number>(),malformed=new Set<string>(),outcomes=new Map<string,'lost-before'|'lost-after'|'readback-failed'>();
 const fingerprints=new Map<string,string>();
 let before:((call:typeof calls[number])=>Promise<void>)|null=null,sourceReadbackStatus=503;
 const digest=(value:string)=>createHash('sha256').update(value).digest('hex');
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url,'https://sdk.example.invalid');
  const path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=(init?.method??'GET').toUpperCase(),headers=new Headers(init?.headers);
  const selected=headers.get('x-agentflow-tenant'),owner={...identity,...options.standalone?{tenant:selected??'',admin:selected!==null&&grants.get(selected)==='admin'}:{}},api=state(owner.tenant),body=init?.body?JSON.parse(String(init.body)):{};
  const safe=structuredClone(body);for(const field of ['api_key','aws_access_key_id','aws_secret_access_key','aws_session_token'])if(field in safe)safe[field]='[redacted]';
  const call={path,method,body:safe,tenant:owner.tenant,authenticated:Boolean(headers.get('authorization')),scopeHeaders:Object.fromEntries([...headers].filter(([key])=>key.startsWith('x-agentflow-scope-'))),tenantHeader:selected};calls.push(call);
  const saved=api.inspect(),catalog=api.read('catalog') as LlmAdminModelOptions;
  if(before)await before(call);init?.signal?.throwIfAborted();
  if(!owner.authenticated)return Response.json({detail:'Synthetic authentication denied'},{status:401});
  const failure=failures.get(`${method} ${path}`);if(failure)return Response.json({detail:'Synthetic request failure'},{status:failure});
  if(malformed.has(`${method} ${path}`))return Response.json({});
  if(options.standalone&&path==='/api/v1/tenants'&&method==='GET')return Response.json({detail:"Not Found"},{status:404});
  if(options.standalone&&path==='/api/v1/standalone/access/tenants'&&method==='GET')return Response.json([...grants].map(([tenant,role])=>({tenant,role})));
  if(options.standalone&&(!selected||!grants.has(selected)||!owner.admin))return Response.json({detail:'Synthetic selected-tenant access denied'},{status:403});
  if(path==='/api/v1/settings'&&method==='GET')return Response.json({settings:{},user_id:owner.user,tenant_name:owner.tenant});
  if(!path.startsWith('/api/v1/llm/config'))return Response.json({detail:'Synthetic route absent'},{status:404});
  if(!owner.admin)return Response.json({detail:'Synthetic admin access denied'},{status:403});
  if(path==='/api/v1/llm/config'&&method==='GET')return Response.json(saved);
  if(path==='/api/v1/llm/config/model-options'&&method==='GET')return Response.json(catalog);
  const operation=method==='PUT'&&path.endsWith('/mode')?'source':method==='PUT'&&path.endsWith('/embedding-availability')?'embedding':method==='PUT'&&path.endsWith('/availability')?'availability':method==='POST'&&path.endsWith('/model-options/discover')?'discover':method==='POST'&&path.endsWith('/test-key')?'test':method==='POST'&&path==='/api/v1/llm/config'?'provider-save':method==='DELETE'&&path.startsWith('/api/v1/llm/config/')?'provider-remove':null;
  if(!operation)return Response.json({detail:'Synthetic operation absent'},{status:404});
  if(outcomes.get(operation)==='lost-before')return Response.json({detail:'Synthetic transport unknown before application'},{status:503});
  let result:unknown;
  if(operation==='source'){
   if(!['platform','byo'].includes(body.mode))return Response.json({detail:'Synthetic invalid mode'},{status:422});
   api.config.mode=body.mode;result={mode:body.mode};
  }
  if(operation==='embedding'){api.config.enabled_embedding_models=[...body.enabled_embedding_models];result=api.inspect();}
  if(operation==='availability'){api.config.enabled_models=[...body.enabled_models];api.config.disabled_providers=[...body.disabled_providers];result=api.inspect();}
  if(operation==='provider-save'){
   const embeddings=new Set([...catalog.agentflow_catalog_models,...catalog.byo_credential_models].filter(model=>model.category==='embedding').map(model=>model.id));
   if(body.allowed_models.some((id:string)=>embeddings.has(id)))return Response.json({detail:'Provider model allowlists must not contain embedding models.'},{status:400});
   const previous=api.config.configurations.find(value=>value.provider===body.provider),replacement=Boolean(body.api_key||body.aws_access_key_id&&body.aws_secret_access_key);
   const record={...previous,uuid:previous?.uuid??`sdk-saved-${body.provider}`,provider:body.provider,provider_type:'llm',has_custom_key:replacement||previous?.has_custom_key===true,allowed_models:[...body.allowed_models],key_last_four:replacement?String(body.api_key??body.aws_access_key_id).slice(-4):previous?.key_last_four??null,auth_mode:body.auth_mode??previous?.auth_mode??'api_key',aws_region:body.aws_region??previous?.aws_region??null,is_active:true};
   if(replacement)fingerprints.set(`${owner.tenant}/${body.provider}`,digest(String(body.api_key??body.aws_access_key_id)));
   api.config.configurations=api.config.configurations.filter(value=>value.provider!==body.provider).concat(record);api.config.allowed_models=[...new Set(api.config.configurations.flatMap(value=>value.allowed_models))];result={...record,model_preferences:null};
  }
  if(operation==='provider-remove'){
   const uuid=decodeURIComponent(path.slice('/api/v1/llm/config/'.length)),present=api.config.configurations.some(value=>value.uuid===uuid);
   api.config.configurations=api.config.configurations.filter(value=>value.uuid!==uuid);api.config.allowed_models=[...new Set(api.config.configurations.flatMap(value=>value.allowed_models))];result={success:present};
  }
  if(operation==='test')result={valid:true,error:null,tested_models:[...(body.models??[])]};
  if(operation==='discover')result=catalog;
  if(outcomes.get(operation)==='readback-failed')failures.set('GET /api/v1/llm/config',operation==='source'?sourceReadbackStatus:503);
  if(outcomes.get(operation)==='lost-after')return Response.json({detail:'Synthetic transport unknown after application'},{status:503});
  return Response.json(result);
 };
 return{identity,grants,state,calls,failures,malformed,outcomes,fetcher,setBefore(value:typeof before){before=value;},setSourceReadbackStatus(value:number){sourceReadbackStatus=value;},hasReplacement(tenant:string,provider:string,key:string){return fingerprints.get(`${tenant}/${provider}`)===digest(key);}};
}
