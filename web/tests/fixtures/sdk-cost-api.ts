import { fixtureSession } from "./workspace-session.ts";
import { AuthenticationError } from "../../src/lib/responses/errors.ts";
import type { ScopePath } from "../../src/lib/responses/resources/admin_scopes.ts";
import {scopedCoreSession} from '../../src/lib/scoped-core-session.ts';
import {scopedHeaders} from '../../src/lib/scoped-sdk.ts';
import type {CostSdkRun} from '../../src/lib/sdk-cost-owner-repository';
import type {CostHost} from '../../src/lib/cost';
import type {WorkspaceContext} from '../../src/lib/workspace-scope';
import {costReportingApi} from './cost-reporting-api.ts';
import type {CostFixtureBase} from './cost-api';
import {sdkApiFixture,authorizedPath} from './sdk-agents-api.ts';

export function sdkCostApi(base:CostFixtureBase='P'){
 const api=costReportingApi(base),directory=sdkApiFixture(),host=structuredClone(api.records.host) as CostHost;
 const otherApi=costReportingApi(base);otherApi.records.host.tenantId='cost-tenant-b';otherApi.records.enforcement.tenant_name='cost-tenant-b';otherApi.records.budget.monthly_budget_usd=777.015;otherApi.records.budget.tenant_cap_usd=777.015;otherApi.records.budget.tenant_cap_usd_exact='777.015';otherApi.records.budget.primary_budget.effective_cap_usd=777.015;otherApi.records.budget.primary_budget.effective_cap_usd_exact='777.015';if(base==='P')otherApi.records.budget.primary_budget.subject.subject_id='cost-tenant-b';otherApi.records.summary.totals.cost_usd=900.5;otherApi.records.summary.totals.cost_usd_exact='900.5';
 type Principal={tenantId:string;userId:string|null;admin:boolean;tenantGrants?:string[]};
 const identities=new Map<string,Principal>([['cost-owner-a',{tenantId:'cost-tenant-a',userId:'sdk-cost-user-a',admin:true,tenantGrants:['cost-tenant-a','cost-tenant-b']}],['cost-owner-b',{tenantId:'cost-tenant-b',userId:'sdk-cost-user-b',admin:true}],['local-fixture-access-token',{tenantId:'cost-tenant-a',userId:'sdk-cost-user-a',admin:true,tenantGrants:['cost-tenant-a','cost-tenant-b']}]]);
 const tenantRoles=new Map<string,'admin'|'member'>([['cost-tenant-a','admin'],['cost-tenant-b','admin']]);
 host.capabilities.push('userBudget');
 const provider=structuredClone(directory.scopeProviders[0]!);provider.provider_id=provider.id=base.startsWith('X')?'fabrikam':'standalone';
 let scope:ScopePath|null=null;
 if(base!=='P'){
  scope=structuredClone(authorizedPath);const type=base==='XT'?'product':host.target?.subject_type??'account',id=base==='XT'?'cost-product':host.target?.subject_id??'cost-account';
  const leaf={provider:provider.provider_id,scope_type:type,scope_id:id},product={provider:provider.provider_id,scope_type:'product',scope_id:'cost-product'},hq={provider:provider.provider_id,scope_type:'hq_pool',scope_id:'cost-hq-a'};
  scope.provider_id=provider.provider_id;scope.path=base==='XT'?[product]:base==='XH'?[product,hq]:base.startsWith('X')?[product,hq,leaf]:[leaf];scope.scope=scope.path.at(-1)!;
  const template=scope.segments[0]!;scope.segments=scope.path.map((ref,index)=>({...template,id:ref.scope_id,value:ref.scope_id,ref,level_id:ref.scope_type,parent_level_id:scope!.path[index-1]?.scope_type??null,parent_ref:scope!.path[index-1]??null,parent_value:scope!.path[index-1]?.scope_id??null}));
  const levels=base.startsWith('X')?['product','hq_pool','account']:scope.path.map(ref=>ref.scope_type);provider.levels=levels.map((id,index)=>({...provider.levels[0]!,id,parent_level_id:levels[index-1]??null}));
 }
 const context:WorkspaceContext={provider,path:scope};
 const calls:Array<{path:string;method:string;body:Record<string,unknown>;headers:Headers;signal:AbortSignal|null|undefined}>=[];
 const failures=new Map<string,number>();
 const control={emptyUserQuery:false,omitExplicit:false,hostFailure:false,wrongScope:false,wrongAncestry:false,token:'cost-owner-a',standalone:false};
 let transform=(path:string,value:unknown)=>value;
 let before=async(_path:string,_method:string)=>{};
 function policy(server=api){
  return {provider_id:provider.provider_id,scope_type:scope!.scope.scope_type,scope_id:scope!.scope.scope_id,override:{id:'cost-override',provider:provider.provider_id,scope_type:scope!.scope.scope_type,scope_id:scope!.scope.scope_id,display_name:null,created_at:null,updated_at:null,created_by_user_id:null,updated_by_user_id:null,lock_version:server.records.policy.lockVersion,override_document:{appearance:{keep:'unrelated'},budget:{monthly_budget_usd:server.records.policy.monthlyBudgetUsd,partition_mode:server.records.policy.partitionMode??'inherit',pool_enabled:server.records.policy.poolEnabled}}}};
 }
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',body=init?.body?JSON.parse(String(init.body)):{};
  calls.push({path,method,body:structuredClone(body),headers:new Headers(init?.headers),signal:init?.signal});
  const requestHeaders=new Headers(init?.headers),token=requestHeaders.get('authorization')?.replace(/^Bearer /,'')??'',principal=identities.get(token),identity=principal?structuredClone(principal):null,selected=requestHeaders.get('x-agentflow-tenant');
  if(identity&&selected){if(selected!==identity.tenantId&&!identity.tenantGrants?.includes(selected))return Response.json({detail:'Synthetic selected tenant denied'},{status:403});identity.tenantId=selected;}
  const server=identity?.tenantId==='cost-tenant-b'?otherApi:api;
  await before(path,method);init?.signal?.throwIfAborted();
  const fail=failures.get(method+' '+path);if(fail)return Response.json({detail:'Synthetic Cost boundary failure'},{status:fail});
  if(!identity)return Response.json({detail:'Synthetic Cost authentication required'},{status:401});
  if(path==='/api/v1/tenants')return Response.json({detail:"Not Found"},{status:404});
  if(path==='/api/v1/standalone/access/tenants')return Response.json([...tenantRoles].filter(([tenant])=>tenant===identity.tenantId||identity.tenantGrants?.includes(tenant)).map(([tenant,role])=>({tenant,role:identity.admin?role:'member'})));
  if(control.standalone&&(!selected||!tenantRoles.has(selected)||tenantRoles.get(selected)!=='admin'||!identity.admin))return Response.json({detail:'Synthetic selected administrative tenant required'},{status:403});
  if(path==='/api/v1/settings')return Response.json(transform(path,{settings:{},tenant_name:identity.tenantId,user_id:identity.userId}));
  if(path.startsWith('/api/v1/admin/')&&!identity.admin)return Response.json({detail:'Synthetic tenant admin required'},{status:403});
  if(path==='/api/v1/standalone/cache-reports'||path==='/api/v1/admin/usage/cache-reports'){
   const data=transform(path,{range:url.searchParams.get('range')});
   if(data instanceof Response)return data;
   if(data&&typeof data==='object'&&('scope' in data||'status' in data))return Response.json(data);
   if(path==='/api/v1/admin/usage/cache-reports')return Response.json({status:'not_recorded',reason:'undeclared',covered_since:null});
   return Response.json({detail:'Missing report'},{status:404});
  }
  if(path.startsWith('/api/v1/admin/budget')){
   const names=['provider','type','id','path'];
   const expected=scope?[scope.provider_id,scope.scope.scope_type,scope.scope.scope_id]:null;
   let valid=expected?names.slice(0,3).every((name,index)=>requestHeaders.get('X-AgentFlow-Scope-'+name)===expected[index]):names.every(name=>!requestHeaders.has('X-AgentFlow-Scope-'+name));
   if(scope){
    try{const refs=JSON.parse(requestHeaders.get('X-AgentFlow-Scope-Path')??'null');valid=valid&&Array.isArray(refs)&&refs.length===scope.path.length&&refs.every((ref,index)=>ref&&Object.keys(ref).length===3&&ref.provider===scope!.path[index]!.provider&&ref.scopeType===scope!.path[index]!.scope_type&&ref.scopeId===scope!.path[index]!.scope_id);}
    catch{valid=false;}
   }
   if(!valid)return Response.json({detail:'Selected budget headers must identify one authorized canonical scope.'},{status:403});
  }
  if(path==='/api/v1/admin/scopes/extension-settings'&&method==='GET')return Response.json({version:0,sections:[]});
  if(path==='/api/v1/admin/scopes/providers')return Response.json(transform(path,{providers:[provider]}));
  if(path==='/api/v1/admin/scopes/path')return Response.json(transform(path,context.path));
  if(path==='/api/v1/admin/scopes/effective-config'||path==='/api/v1/admin/scopes/effective-config/resolve')return Response.json({provider_id:provider.provider_id,path:context.path?.path??[],config:{},sources:[],resource_bindings:[],resource_decisions:[],tool_decisions:[]});
  if(path==='/api/v1/admin/scopes/options'){const items=(context.path?.segments??[]).filter(item=>item.level_id===url.searchParams.get('level_id')&&item.parent_value===(url.searchParams.get('parent_value')||null));return Response.json({items,options:items});}
  let view='',requestMethod=method,payload:unknown=body;
  const target=new URL('https://fixture.invalid/demo/cost/unused');
  if(path==='/api/v1/admin/usage/summary'){view='summary';target.searchParams.set('range',url.searchParams.get('range')??'30d');}
  else if(path==='/api/v1/admin/usage/enforcement-reconciliation')view='enforcement';
  else if(path==='/api/v1/admin/usage/user-breakdown'){view='userDetail';target.searchParams.set('userId',url.searchParams.get('user_id')??'');target.searchParams.set('range',url.searchParams.get('range')??'7d');}
  else if(path==='/api/v1/admin/budget'){view=method==='GET'?'budget':'cap';requestMethod=method==='GET'?'GET':'PATCH';}
  else if(path==='/api/v1/admin/budget/usage'){view='reporting';target.searchParams.set('days',url.searchParams.get('days')??'30');}
  else if(path==='/api/v1/admin/scopes/overrides'){view='policy';}
  else if(path==='/api/v1/admin/scopes/overrides/budget'){view=Object.hasOwn(body.fields,'monthly_budget_usd')?'cap':'partition';requestMethod='PATCH';payload={expected_lock_version:body.expected_lock_version,fields:body.fields};}
  else if(path==='/api/v1/admin/budget/templates/fabrikam-independent-account'){view='template';requestMethod=method==='GET'?'GET':'PATCH';}
  else if(path==='/api/v1/admin/budget/users/query'){
   const ids=body.user_ids as string[];if(control.emptyUserQuery)return Response.json({users:[]});
   const users=[];for(const id of ids){const result=await server.fetch(new URL('https://fixture.invalid/demo/cost/userBudget?userId='+encodeURIComponent(id)),'GET');if(result.status!==200)return Response.json({detail:'Saved user unavailable'},{status:result.status});const raw=structuredClone(result.json) as Record<string,unknown>;if(control.omitExplicit)delete raw.monthly_budget_usd;users.push(raw);}
   return Response.json(transform(path,{users}));
  }
  else if(path==='/api/v1/admin/budget/users'){view='userCap';requestMethod='PATCH';}
  else return directory.fetcher(input,init);
  target.pathname='/demo/cost/'+view;
  const result=await server.fetch(target,requestMethod,payload);
  if('loseResponse'in result&&result.loseResponse)throw new TypeError('Synthetic committed response lost');
  let data:unknown=result.json;
  if(result.status===200&&view==='policy')data=policy(server);
  if(result.status===200&&path==='/api/v1/admin/scopes/overrides/budget')data=policy(server).override;
  if(result.status===200&&view==='budget'&&control.omitExplicit){data=structuredClone(data);delete (data as Record<string,unknown>).monthly_budget_usd;}
  return Response.json(transform(path,data),{status:result.status});
 };
 const frozenAuth={headers:async()=>({Authorization:'Bearer '+control.token}),refresh:async()=>{throw new AuthenticationError('Reload Cost session.',{status_code:401});}};
 const original=fixtureSession({endpoint:'https://cost-sdk.invalid',strategy:frozenAuth });
 const run:CostSdkRun=async(signal,work)=>{
  const bodies=new Map<string,unknown>();
  const capture:typeof fetch=async(input,init)=>{const response=await fetcher(input,init);if(response.ok){const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);bodies.set((init?.method??'GET')+' '+url.pathname,await response.clone().json());}return response;};
  const selected=control.wrongScope?null:scope?structuredClone(scope):null;if(selected&&control.wrongAncestry)selected.path[0]!.scope_id='different-parent';
  const fixed=await original.auth.headers(),fixedClient=fixtureSession({endpoint:original.endpoint,strategy:{headers:async()=>fixed,refresh:frozenAuth.refresh} });
  const request=scopedCoreSession(fixedClient,selected,capture)(signal);
  return work({request,headers:new Headers(scopedHeaders(fixedClient.transport.extra_headers,selected)),response(method,path){const key=method+' '+path;if(!bodies.has(key))throw new Error('Missing successful Cost response capture.');return bodies.get(key);}});
 };
 return {api,otherApi,identities,tenantRoles,directory,host,context,calls,control,failures,run,original,fetcher,policy,readHost:async(signal:AbortSignal)=>{signal.throwIfAborted();if(control.hostFailure)throw new Error('Synthetic current authority unavailable');return structuredClone(host);},setTransform(next:typeof transform){transform=next;},setBefore(next:typeof before){before=next;}};
}
