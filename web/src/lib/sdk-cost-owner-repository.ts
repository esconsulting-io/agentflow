import { AgentFlowError } from "./responses/errors.ts";
import { parseUsageEnforcementReconciliation, parseUsageSummary, parseUsageUserBreakdown, parseUserBudgetList, parseBudgetUsageSummary, parseBudgetPolicyTemplate, parseTenantBudget, parseUserBudget } from "./responses/usage.ts";
import { parseScopedConfigOverride, parseScopedConfigOverrideResult } from "./responses/resources/admin_scopes.ts";
import {
 getUsageSummaryApiV1AdminUsageSummaryGet, getUsageUserBreakdownApiV1AdminUsageUserBreakdownGet,
 getBudgetApiV1AdminBudgetGet, getBudgetUsageApiV1AdminBudgetUsageGet,
 getUsageEnforcementReconciliationApiV1AdminUsageEnforcementReconciliationGet,
 getScopedConfigOverrideApiV1AdminScopesOverridesGet, getBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdGet,
 queryUserBudgetsApiV1AdminBudgetUsersQueryPost, updateBudgetApiV1AdminBudgetPut,
 patchScopedBudgetOverrideApiV1AdminScopesOverridesBudgetPatch, putBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdPut,
 updateUserBudgetApiV1AdminBudgetUsersPut,
} from '@es-agentflow/sdk';
import { cacheNotRecorded, scopedCacheReport } from './scoped-cache-report.ts';
import type {coreSession} from './core-session.ts';
import {costContextKey,costObject,isCostRange,parseCostHost,parseCostReporting} from './cost.ts';
import type {CostHost,CostRange,CostRepository,CostUserBudget} from './cost';
import {costAuthorityKey} from './cost-operations.ts';
import {CostMutationError} from './cost-mutations.ts';
import {accountDefaultPolicyId,parseCostTemplate} from './cost-template.ts';
import {costSdkBudget,costSdkPolicy,costSdkReportingWithoutAuthority,costSdkSummary,costSdkUserBudget,costSdkUserDetail} from './cost-sdk-data.ts';
import {validateScopePath} from './scoped-sdk.ts';
import {contextLabel, usesPooledBudgets, type WorkspaceContext} from './workspace-scope.ts';
import { costCachingData } from './cost-caching.ts';

export interface CostSdkOperation {
 request:ReturnType<typeof coreSession>;
 headers:Headers;
 response(method:string,path:string):unknown;
}
export type CostSdkRun=<T>(signal:AbortSignal,work:(operation:CostSdkOperation)=>Promise<T>)=>Promise<T>;
export interface SdkCostOwnerOptions {
 context:WorkspaceContext;
 host:CostHost;
 sessionKey:string;
 readHost(signal:AbortSignal):Promise<CostHost>;
 run:CostSdkRun;
}

export function createSdkCostOwnerRepository(options:SdkCostOwnerOptions):CostRepository {
 const context=structuredClone(options.context),owner=structuredClone(parseCostHost(options.host));
 const scope=context.path?validateScopePath(context.path,context.provider.provider_id):null;
 if(owner.pooledBudgets!==usesPooledBudgets(context.provider))throw new Error('Cost host belongs to another provider.');
 const defaultPolicyId=accountDefaultPolicyId(context.provider.provider_id);
 const tenantRoot=owner.target?.provider===context.provider.provider_id&&owner.target?.subject_type==='tenant'&&owner.target.subject_id===owner.tenantId;
 const sameTarget=scope&&owner.target?.provider===scope.scope.provider&&owner.target?.subject_type===scope.scope.scope_type&&owner.target?.subject_id===scope.scope.scope_id;
 if(scope?(owner.presentation!=='scoped'||!sameTarget&&!(owner.pooledBudgets&&scope.scope.scope_type==='product'&&tenantRoot)):(owner.presentation==='package'?owner.target!=null:!tenantRoot))throw new Error('Cost host belongs to another scope.');
 const cacheScope = scope?.scope;
 const legacyCacheScope = scope?.provider_id === 'standalone'
  && (scope.scope.scope_type === 'product' || scope.scope.scope_type === 'division') ? scope.scope : null;
 const authority=costAuthorityKey(owner);
 const key=JSON.stringify(['sdk-cost-owner',options.sessionKey,costContextKey(context),authority]);
 function has(name:string){return owner.enabled&&owner.state==='ready'&&owner.canManageTenant===true&&owner.capabilities.includes(name);}
 function required(name:string){if(!has(name))throw new Error('These Cost settings are unavailable in this workspace.');}
 function assertScope(headers:Headers){
  if(!scope){if(['provider','type','id','path'].some(key=>headers.has('x-agentflow-scope-'+key)))throw new Error('Cost transport belongs to another scope.');return;}
  if(headers.get('x-agentflow-scope-provider')!==scope.provider_id||headers.get('x-agentflow-scope-type')!==scope.scope.scope_type||headers.get('x-agentflow-scope-id')!==scope.scope.scope_id)throw new Error('Cost transport belongs to another scope.');
  let path:unknown;try{path=JSON.parse(headers.get('x-agentflow-scope-path')??'null');}catch{throw new Error('Cost transport ancestry is unavailable.');}
  if(!Array.isArray(path)||path.length!==scope.path.length||path.some((value,index)=>{const ref=costObject(value),expected=scope.path[index]!;return ref.provider!==expected.provider||ref.scopeType!==expected.scope_type||ref.scopeId!==expected.scope_id;}))throw new Error('Cost transport ancestry changed.');
 }
 function run<T>(signal:AbortSignal,work:(operation:CostSdkOperation)=>Promise<T>){signal.throwIfAborted();return options.run(signal,operation=>{assertScope(operation.headers);return work(operation);});}
 function finiteCap(value:number|null){if(value!==null&&(!Number.isFinite(value)||value<.01))throw new CostMutationError('rejected','Enter at least $0.01 or leave the field empty.');}
 async function write(name:string,signal:AbortSignal,work:(operation:CostSdkOperation)=>Promise<void>){
  if(!has(name)||owner.canManageBudget===false)throw new CostMutationError('rejected','These Cost settings are read-only.');
  try{
   const fresh=await options.readHost(signal);signal.throwIfAborted();
   if(costAuthorityKey(fresh)!==authority||!fresh.enabled||fresh.state!=='ready'||fresh.canManageTenant!==true||fresh.canManageBudget===false||!fresh.capabilities.includes(name))throw new CostMutationError('rejected','Current Cost workspace or permission changed. Reload before saving.');
  }catch(reason){if(reason instanceof CostMutationError)throw reason;throw new CostMutationError('rejected','Current Cost permission could not be verified. Reload before saving.');}
  try{await run(signal,work);}
  catch(reason){
   if(reason instanceof CostMutationError)throw reason;
   const status=reason instanceof AgentFlowError?reason.status_code:null;
   const outcome=status===409?'conflict':status!==null&&[400,401,403,404,422].includes(status)?'rejected':'unknown';
   throw new CostMutationError(outcome,outcome==='conflict'?'Saved Cost settings changed. Reload before another update.':outcome==='rejected'?'The Cost update was rejected. Reload permissions or saved settings before retrying.':'The Cost update could not be confirmed. Check saved settings before another write.');
  }
 }
 function scopedTarget(){if(!scope)throw new CostMutationError('rejected','Choose a scoped Cost workspace first.');return {provider_id:scope.provider_id,scope_type:scope.scope.scope_type,scope_id:scope.scope.scope_id,path:scope.path};}
 const repository:CostRepository={
  mode:'live',key,sessionKey:options.sessionKey,host:signal=>options.readHost(signal),
  async summary(range,signal){
   required('summary');if(!isCostRange(range))throw new Error('Invalid Cost range.');
   return run(signal,async({request,response})=>{const query={range};
    if(range==='mtd')await request().client.get({...request(),url:'/api/v1/admin/usage/summary',query});
    else await getUsageSummaryApiV1AdminUsageSummaryGet({...request(),query:{range}});const raw=response('GET','/api/v1/admin/usage/summary');parseUsageSummary(raw);return costSdkSummary(raw,range);});
  },
  ...(cacheScope ? {
   cachingScopeLabel: contextLabel(context),
   async scopedCaching(range: CostRange, signal: AbortSignal) {
    required('summary');
    if (!isCostRange(range)) throw new Error('Invalid Cost range.');
    try {
     return await run(signal, async ({ request }) => {
      const read = async (url: string) => (await request().client.get({...request(),url,query:{range}})).data;
      let data: unknown;
      let fallback = false;
      try {
       data = await read('/api/v1/admin/usage/cache-reports');
       const unavailable = cacheNotRecorded.safeParse(data);
       if (unavailable.success) {
        if (unavailable.data.reason !== 'undeclared') return null;
        fallback = true;
       }
      } catch (reason) {
       if (!(reason instanceof AgentFlowError) || reason.status_code !== 404
        || (reason.code !== null && reason.code !== 'not_found')) throw reason;
       fallback = true;
      }
      if (fallback) {
       if (cacheScope.provider !== 'standalone') return { status: 'summary' as const };
       if (!legacyCacheScope) return { status: 'tenant-required' as const };
       signal.throwIfAborted();
       try {
        data = await read('/api/v1/standalone/cache-reports');
       } catch (reason) {
        if (reason instanceof AgentFlowError && reason.status_code === 404) return { status: 'tenant-required' as const };
        throw reason;
       }
      }
      const report = scopedCacheReport.parse(data);
      if (report.tenant_name !== owner.tenantId || report.range !== range
       || report.scope.provider !== cacheScope.provider || report.scope.scope_type !== cacheScope.scope_type
       || report.scope.scope_id !== cacheScope.scope_id) {
       throw new Error('Caching report belongs to another workspace or range.');
      }
      if (report.since < report.covered_since
       || report.coverage_limited && report.since !== report.covered_since
       || report.by_day.some(day => day.date < report.since)
       || report.by_day_model.some(day => day.date < report.since)
       || report.comparison && (range === 'all' || report.coverage_limited
        || report.comparison.previous_since < report.covered_since || report.comparison.previous_until !== report.since
        || report.comparison.previous_since >= report.comparison.previous_until)) {
       throw new Error('Caching report coverage is invalid.');
      }
      return {
       range, caching: costCachingData(report, report.comparison),
       coverage: { since: report.since, limited: report.coverage_limited },
      };
     });
    } catch (reason) {
     if (reason instanceof AgentFlowError && reason.status_code === 503 && reason.code === 'usage_summary_refreshing') {
      return { status: 'refreshing' as const };
     }
     throw reason;
    }
   },
  } : {}),
  async budget(signal){required('budget');return run(signal,async({request,response})=>{await getBudgetApiV1AdminBudgetGet(request());const raw=response('GET','/api/v1/admin/budget');parseTenantBudget(raw);return costSdkBudget(raw);});},
  async enforcement(signal){required('enforcement');return run(signal,async({request})=>{const saved=parseUsageEnforcementReconciliation((await getUsageEnforcementReconciliationApiV1AdminUsageEnforcementReconciliationGet(request())).data);if(saved.tenant_name!==owner.tenantId)throw new Error('Cost diagnostics belong to another tenant.');return saved;});},
  async reporting(window,signal){
   required('reporting');if(window!=='mtd'&&(!Number.isInteger(window)||window<1||window>365))throw new Error('Cost reporting days must be between 1 and 365.');
   return run(signal,async({request,response})=>{
    let report;
    const range = window === 'mtd' ? { period: window } as const : { days: window };
    try{parseBudgetUsageSummary((await getBudgetUsageApiV1AdminBudgetUsageGet({...request(),query:range})).data);report=parseCostReporting(response('GET','/api/v1/admin/budget/usage'));}
    catch(reason){if(!(reason instanceof TypeError))throw reason;report=costSdkReportingWithoutAuthority(response('GET','/api/v1/admin/budget/usage'));}
    const dayMs = 86_400_000;
    const expectedDays = window === 'mtd' ? new Date(Date.parse(report.before) - dayMs).getUTCDate() : window;
    if(Date.parse(report.before)-Date.parse(report.since)!==expectedDays*dayMs)throw new Error('Cost reporting window did not match the requested range.');
    return report;
   });
  },
  async policy(signal){required('policy');const target=scopedTarget();return run(signal,async({request,response})=>{await getScopedConfigOverrideApiV1AdminScopesOverridesGet({...request(),query:{provider_id:target.provider_id,scope_type:target.scope_type,scope_id:target.scope_id}});const raw=response('GET','/api/v1/admin/scopes/overrides');parseScopedConfigOverrideResult(raw);return costSdkPolicy(raw,scope!.scope);});},
  async template(signal){required('template');return run(signal,async({request,response})=>{await getBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdGet({...request(),path:{policy_id:defaultPolicyId}});const raw=response('GET','/api/v1/admin/budget/templates/'+defaultPolicyId);parseBudgetPolicyTemplate(raw);const template=parseCostTemplate(raw);if(template.policy_id!==defaultPolicyId)throw new Error('Invalid account default template.');return template;});},
  async userDetail(userId,range,signal){
   required('userDetail');if(!userId.trim()||!isCostRange(range))throw new Error('Invalid Cost user or range.');
   return run(signal,async({request,response})=>{const query={user_id:userId,range};
    if(range==='mtd')await request().client.get({...request(),url:'/api/v1/admin/usage/user-breakdown',query});
    else await getUsageUserBreakdownApiV1AdminUsageUserBreakdownGet({...request(),query:{user_id:userId,range}});const raw=response('GET','/api/v1/admin/usage/user-breakdown');parseUsageUserBreakdown(raw);return costSdkUserDetail(raw,userId,range);});
  },
  async userBudget(userId,signal){
   required('userBudget');if(!userId.trim())throw new Error('Choose an attributed user.');
   return run(signal,async({request,response})=>{await queryUserBudgetsApiV1AdminBudgetUsersQueryPost({...request(),body:{user_ids:[userId],limit:1}});const raw=costObject(response('POST','/api/v1/admin/budget/users/query'));parseUserBudgetList(raw);if(!Array.isArray(raw.users)||raw.users.length!==1)throw new Error('The saved user override could not be verified.');return costSdkUserBudget(raw.users[0],userId);});
  },
  async setCap(update,signal){
   finiteCap(update.value);
   if(update.kind==='tenant'){
    if(owner.presentation==='scoped'&&owner.target?.subject_type!=='tenant')throw new CostMutationError('rejected','This cap belongs to another Cost owner.');
    await write('setTenantCap',signal,async({request})=>{parseTenantBudget((await updateBudgetApiV1AdminBudgetPut({...request(),body:{tenant_cap_usd:update.value}})).data);});
   }else{
    const target=scopedTarget();if(owner.target?.subject_type==='tenant')throw new CostMutationError('rejected','This Cost workspace has no scoped cap override.');
    if(!Number.isSafeInteger(update.expectedLockVersion)||update.expectedLockVersion<0)throw new CostMutationError('rejected','Reload the saved Cost policy before saving.');
    await write('setScopedCap',signal,async({request})=>{parseScopedConfigOverride((await patchScopedBudgetOverrideApiV1AdminScopesOverridesBudgetPatch({...request(),body:{...target,expected_lock_version:update.expectedLockVersion,fields:{monthly_budget_usd:update.value}}})).data);});
   }
  },
  async setTemplate(update,signal){
   if(!owner.pooledBudgets||owner.presentation!=='scoped'||owner.target?.subject_type!=='tenant')throw new CostMutationError('rejected','Account defaults belong to the tenant Cost workspace.');
   const value=Number(update.document.monthly_cap_usd);if(!Number.isFinite(value)||value<.01||typeof update.document.monthly_cap_usd==='string'&&!update.document.monthly_cap_usd.trim())throw new CostMutationError('rejected','Enter at least $0.01.');
   if(!Number.isSafeInteger(update.expected_lock_version)||update.expected_lock_version<1)throw new CostMutationError('rejected','Reload the saved account default before saving.');
   const captured=structuredClone(update);await write('setTemplate',signal,async({request})=>{parseBudgetPolicyTemplate((await putBudgetPolicyTemplateApiV1AdminBudgetTemplatesPolicyIdPut({...request(),path:{policy_id:defaultPolicyId},body:captured})).data);});
  },
  async setPartition(update,signal){
   const target=scopedTarget(),fields=structuredClone(update.fields),keys=Object.keys(fields);
   const hq=owner.pooledBudgets&&owner.target?.subject_type==='hq_pool'&&keys.length===1&&keys[0]==='pool_enabled'&&typeof fields.pool_enabled==='boolean';
   const account=owner.pooledBudgets&&owner.target?.subject_type==='account'&&keys.length===1&&keys[0]==='partition_mode'&&['inherit','independent'].includes(String(fields.partition_mode));
   if(!hq&&!account||!Number.isSafeInteger(update.expected_lock_version)||update.expected_lock_version<0)throw new CostMutationError('rejected','Reload the saved Cost partition before saving.');
   const budgetFields:Record<string,boolean|string>={};if(hq)budgetFields.pool_enabled=fields.pool_enabled!;else budgetFields.partition_mode=fields.partition_mode!;
   await write('setPartition',signal,async({request})=>{parseScopedConfigOverride((await patchScopedBudgetOverrideApiV1AdminScopesOverridesBudgetPatch({...request(),body:{...target,expected_lock_version:update.expected_lock_version,fields:budgetFields}})).data);});
  },
  async setUserCap(userId,value,signal){
   finiteCap(value);if(!userId.trim()||owner.pooledBudgets&&owner.presentation==='scoped')throw new CostMutationError('rejected','User caps are unavailable in this Cost workspace.');
   let saved:CostUserBudget;
   try{saved=await repository.userBudget(userId,signal);}
   catch{throw new CostMutationError('rejected','The saved user cap could not be checked. The update was not sent.');}
   if(saved.explicit_cap_known===false||Object.hasOwn(saved,'can_update')&&saved.can_update!==true)throw new CostMutationError('rejected','This saved user override could not be verified as editable.');
   await write('setUserCap',signal,async({request})=>{parseUserBudget((await updateUserBudgetApiV1AdminBudgetUsersPut({...request(),body:{user_id:userId,user_cap_usd:value}})).data);});
  },
 };
 return repository;
}
