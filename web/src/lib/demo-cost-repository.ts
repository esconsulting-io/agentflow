import {parseCostTemplate} from './cost-template.ts';
import type {WorkspaceContext} from './workspace-scope';
import {contextUrl} from './workspace-scope.ts';
import {costContextKey,costObject,parseCostHost,parseCostSummary,parseCostBudget,parseCostEnforcement,parseCostReporting,parseCostPolicy,parseCostUserBudget,reportingDays} from './cost.ts';
import type {CostRange,CostRepository} from './cost';
import { parseUsageUserBreakdown } from "./responses/usage.ts";
import {CostMutationError} from './cost-mutations.ts';
import type {CostCapUpdate} from './cost';

const dayMs = 86_400_000;

function utcDate(value: unknown): number {
 if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return NaN;
 const date = Date.parse(value);
 return Number.isFinite(date) && new Date(date).toISOString().startsWith(value) ? date : NaN;
}

function previewSummary(value: unknown, range: CostRange) {
 const wire = costObject(value);
 if (!Object.hasOwn(wire, 'preview_as_of')) {
  if (wire.range !== range) throw new Error('The preview Cost summary belongs to another range.');
  return parseCostSummary(wire);
 }

 const end = utcDate(wire.preview_as_of);
 if (!Number.isFinite(end) || !Array.isArray(wire.by_day) || !Array.isArray(wire.by_day_model)) {
  throw new Error('The preview Cost snapshot has invalid dates.');
 }
 const count = range === 'mtd' ? new Date(end).getUTCDate() : reportingDays(range);
 const start = range === 'all' ? 0 : end - (count - 1) * dayMs;
 const days = wire.by_day.map(costObject);
 const byDate = new Map(days.map(row => [row.date, row]));
 if (byDate.size !== days.length || [...days, ...wire.by_day_model.map(costObject)].some(({ date }) => {
  const timestamp = utcDate(date);
  return !Number.isFinite(timestamp) || timestamp < start || timestamp > end || !byDate.has(date);
 })) throw new Error('The preview Cost snapshot does not fit the requested range.');

 const by_day = range === 'all' ? days : Array.from({ length: count }, (_, index) => {
  const date = new Date(start + index * dayMs).toISOString().slice(0, 10);
  return byDate.get(date) ?? { date, cost_usd: 0, cost_usd_exact: '0', requests: 0, input_tokens: 0, output_tokens: 0 };
 });
 return parseCostSummary({ ...wire, range, since: new Date(start).toISOString(), by_day, comparison: null });
}

export function createDemoCostRepository(context:WorkspaceContext,fetcher:typeof fetch=fetch,sessionKey='preview-default'):CostRepository {
 const key=JSON.stringify([costContextKey(context),sessionKey]);
 const identityUrl=new URL(contextUrl(new URL('/demo/cost/context','https://preview.invalid'),context),'https://preview.invalid');
 identityUrl.searchParams.set('path',JSON.stringify(context.path?.path??[]));
 const identityQuery=identityUrl.search;
 function endpoint(view:string,params:Record<string,string>={}){
  const url=new URL(`/demo/cost/${view}${identityQuery}`,'https://preview.invalid');
  for(const [key,value]of Object.entries(params))url.searchParams.set(key,value);
  return url.pathname+url.search;
 }
 async function read(view:string,signal:AbortSignal,params:Record<string,string>={}){
  const response=await fetcher(endpoint(view,params),{signal,cache:'no-store',headers:{Accept:'application/json'}});
  if(!response.ok){let message=`Could not load ${view}.`;try{const body=await response.json();if(typeof body.message==='string')message=body.message;}catch{}throw new Error(message);}
  const result=await response.json();signal.throwIfAborted();return result;
 }
 async function setCap(update:CostCapUpdate,signal:AbortSignal){
  const body=update.kind==='tenant'?{tenant_cap_usd:update.value}:{expected_lock_version:update.expectedLockVersion,fields:{monthly_budget_usd:update.value}};
  return write('cap',body,signal);
 }
 async function write(view:string,body:unknown,signal:AbortSignal){
  const response=await fetcher(endpoint(view),{method:'PATCH',signal,cache:'no-store',headers:{Accept:'application/json','Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!response.ok){let detail:Record<string,unknown>={};try{detail=await response.json();}catch{}
   const outcome=response.status===409?'conflict':detail.outcome==='rejected'||[400,401,403,404,422].includes(response.status)?'rejected':'unknown';
   throw new CostMutationError(outcome,typeof detail.message==='string'?detail.message:'The cap update could not be confirmed.');
  }
  signal.throwIfAborted();
 }
 return {mode:'demo',key,host:async signal=>parseCostHost(await read('host',signal)),summary:async(range,signal)=>previewSummary(await read('summary',signal,{range}),range),budget:async signal=>parseCostBudget(await read('budget',signal)),enforcement:async signal=>parseCostEnforcement(await read('enforcement',signal)),reporting:async(window,signal)=>parseCostReporting(await read('reporting',signal,window==='mtd'?{period:window}:{days:String(window)})),policy:async signal=>parseCostPolicy(await read('policy',signal)),template:async signal=>parseCostTemplate(await read('template',signal)),setTemplate:(update,signal)=>write('template',update,signal),setPartition:(update,signal)=>write('partition',update,signal),userDetail:async(userId,range,signal)=>parseUsageUserBreakdown(await read('userDetail',signal,{userId,range})),setCap,userBudget:async(userId,signal)=>{const saved=parseCostUserBudget(await read('userBudget',signal,{userId}));if(saved.user_id!==userId)throw new Error('Saved user cap belongs to another user.');return saved;},setUserCap:(userId,value,signal)=>write('userCap',{user_id:userId,user_cap_usd:value},signal)};
}
