import { routedViews } from './routed-views.ts';
import{usageCoverage,usageDate,type UsageCoverage}from'./usage-normalization.ts';
import{usageDiagnosticTotals,usageHeatmap,type UsageDiagnosticTotals,type UsageHeatmapBucket}from'./usage-diagnostics.ts';
import{usageRows,type UsageRow,type UsageTool}from'./usage-tables.ts';
import{usageLatencyTotals,usageLatencyDay,type UsageLatencyTotals,type UsageLatencyDay}from'./usage-latency.ts';
export const usagePath=routedViews.usage.path;
export const usageRanges=[{value:'7d',label:'Last 7 days'},{value:'30d',label:'Last 30 days'},{value:'90d',label:'Last 90 days'},{value:'all',label:'All time'}]as const;
export type UsageRange=typeof usageRanges[number]['value'];
export const usageTabs = Object.entries(routedViews.usage.tabs).map(([id, { label }]) => ({ id, label }));
export type UsageTab = keyof typeof routedViews.usage.tabs;
export interface UsageHost{enabled:boolean;state:'ready'|'checking'|'target-selection'|'provisioning'|'verification-error'|'session-expired';identityKey?:string;metricsAvailable?:boolean;canManageTenant:boolean|null;presentation:'scoped'|'package'}
export interface UsageDay extends UsageLatencyDay {
 date:string;
 requests:number;
 tool_calls:number|null;
 sub_agent_calls:number|null;
}
const headlineDeltaFields = [
 'active_users_percent_change', 'conversations_percent_change',
 'p95_request_duration_ms_percent_change', 'requests_percent_change',
] as const;
const additionalDeltaFields = [
 'avg_request_duration_ms_percent_change', 'p50_request_duration_ms_percent_change',
 'p95_tool_duration_ms_percent_change', 'avg_sub_agent_duration_ms_percent_change',
 'avg_sub_agent_reasoning_duration_ms_percent_change', 'avg_sub_agent_response_duration_ms_percent_change',
 'avg_sub_agent_nested_tool_duration_ms_percent_change', 'avg_tool_calls_per_sub_agent_call_percent_change',
 'tool_calls_percent_change', 'sub_agent_calls_percent_change', 'requests_per_active_user_percent_change',
 'input_tokens_percent_change', 'output_tokens_percent_change', 'total_tokens_percent_change',
 'success_rate_percentage_point_change',
] as const;
export type UsageMetricComparison = {
 previous_since: string;
 previous_until: string;
} & Record<typeof headlineDeltaFields[number], number | null>
  & Partial<Record<typeof additionalDeltaFields[number], number | null>>;
export interface UsageMetrics{coverage:UsageCoverage;heatmap:UsageHeatmapBucket[];by_user:UsageRow[];by_agent:UsageRow[];by_model:UsageRow[];by_tool:UsageRow[];by_sub_agent:UsageRow[];range:UsageRange;since:string;totals:UsageLatencyTotals&UsageDiagnosticTotals&{requests:number;active_users:number;conversations:number;total_tokens:number;success_rate:number|null;p95_request_duration_ms:number|null};by_day:UsageDay[];dailyEntityCounts:ReadonlyMap<string,ReadonlyMap<string,number>>;comparison?:UsageMetricComparison|null}
export interface UsageRepository{readonly mode:'demo'|'live';readonly key:string;cachedHost?():UsageHost|null;cachedSnapshot?(range:UsageRange):{metrics:UsageMetrics;tools?:UsageTool[]}|null;hostAndInitial?(range:UsageRange,signal:AbortSignal):Promise<{host:UsageHost;metrics?:UsageMetrics;tools?:UsageTool[];metricsError?:unknown}>;warmUp?():void;retire?():void;host(signal:AbortSignal):Promise<UsageHost>;metrics(range:UsageRange,signal:AbortSignal,options?:{force?:boolean}):Promise<UsageMetrics>;comparison?(window:Pick<UsageMetrics,'range'|'since'>,signal:AbortSignal):Promise<UsageMetricComparison|null>;isFresh?(range:UsageRange):boolean;subscribeHost?(listener:(host:UsageHost)=>void):()=>void;tools?(signal:AbortSignal):Promise<UsageTool[]>}
function record(value:unknown):Record<string,unknown>{if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('Usage response is invalid.');return value as Record<string,unknown>;}
function count(value:unknown):number{if(typeof value!=='number'||!Number.isFinite(value)||value<0)throw new Error('Usage measurement is invalid.');return value;}
function nullable(value:unknown):number|null{return value===null?null:count(value);}
export function parseUsageHost(value:unknown):UsageHost{
 const x=record(value);if(typeof x.enabled!=='boolean'||!(x.canManageTenant===null||typeof x.canManageTenant==='boolean')||!['ready','checking','target-selection','provisioning','verification-error','session-expired'].includes(String(x.state))||!['scoped','package'].includes(String(x.presentation)))throw new Error('Usage workspace response is invalid.');
 if(x.metricsAvailable!==undefined&&typeof x.metricsAvailable!=='boolean'||x.identityKey!==undefined&&(typeof x.identityKey!=='string'||!x.identityKey))throw new Error('Usage authority response is invalid.');
 return{identityKey:typeof x.identityKey==='string'?x.identityKey:undefined,metricsAvailable:x.metricsAvailable!==false,enabled:x.enabled,canManageTenant:x.canManageTenant,state:x.state as UsageHost['state'],presentation:x.presentation as UsageHost['presentation']};
}
function parseComparison(value: unknown, window: Pick<UsageMetrics, 'range' | 'since'>, deferred = false): UsageMetricComparison | null {
 if (value === null) return null;
 const { previous_since, previous_until, ...fields } = record(value);
 const start = Date.parse(window.since);
 const days = window.range === 'all' ? 0 : Number.parseInt(window.range, 10);
 if (!days || typeof previous_since !== 'string' || typeof previous_until !== 'string' ||
     Date.parse(previous_until) !== start || Date.parse(previous_since) !== start - days * 86_400_000) {
  throw new Error('Usage comparison window does not match the selected range.');
 }
 const change = (key: string) => {
  const amount = fields[key];
  if (amount === null) return null;
  if (typeof amount !== 'number' || !Number.isFinite(amount)) throw new Error('Usage comparison measurement is invalid.');
  return amount;
 };
 return {
  previous_since, previous_until,
  ...Object.fromEntries(headlineDeltaFields.map(key => [key, change(key)])) as Record<typeof headlineDeltaFields[number], number | null>,
  ...Object.fromEntries(additionalDeltaFields.filter(key => deferred || key in fields).map(key => [key, change(key)])),
 };
}

export function parseUsageComparison(value: unknown, window: Pick<UsageMetrics, 'range' | 'since'>): UsageMetricComparison | null {
 const result = record(value);
 if (result.range !== window.range || typeof result.since !== 'string' || Date.parse(result.since) !== Date.parse(window.since)) {
  throw new Error('Usage comparison does not match the selected range.');
 }
 return parseComparison(result.comparison, window, true);
}

const deltaNumber = new Intl.NumberFormat('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1, signDisplay: 'exceptZero' });
type UsageDeltaField = typeof headlineDeltaFields[number] | typeof additionalDeltaFields[number];
export function usageDelta(comparison: UsageMetricComparison | null | undefined, field: UsageDeltaField) {
 const value = comparison?.[field];
 if (value == null) return null;
 const formatted = deltaNumber.formatToParts(value);
 const direction = formatted.some(part => part.type === 'plusSign') ? 1 : formatted.some(part => part.type === 'minusSign') ? -1 : 0;
 const isSuccessRate = field === 'success_rate_percentage_point_change';
 const unit = isSuccessRate ? ' pp' : '%';
 const text = formatted.map(part => part.value).join('') + unit;
 const preferredDirection = isSuccessRate ? 1 : field.endsWith('_duration_ms_percent_change') ? -1 : null;
 const tone = direction === 0 ? 'neutral' : preferredDirection === null ? 'info' : direction === preferredDirection ? 'success' : 'danger';
 return { text, tone } as const;
}
export function parseUsageMetrics(value:unknown,range:UsageRange):UsageMetrics{
 const x=record(value),t=record(x.totals);if(x.range!==range||typeof x.since!=='string'||!Number.isFinite(Date.parse(x.since))||x.by_day!==undefined&&!Array.isArray(x.by_day))throw new Error('Usage response does not match the selected range.');
 const comparison = x.comparison === undefined ? undefined : parseComparison(x.comparison, { range, since: x.since });
 const by_day = ((x.by_day ?? []) as unknown[]).map(value => {
  const day = record(value);
  return {
   date: usageDate(day.date),
   requests: count(day.requests),
   tool_calls: nullable(day.tool_calls ?? null),
   sub_agent_calls: nullable(day.sub_agent_calls ?? null),
   ...usageLatencyDay(day),
  };
 });
 const by_model = usageRows(x.by_model, 'model');
 const by_tool = usageRows(x.by_tool, 'tool');
 const by_sub_agent = usageRows(x.by_sub_agent, 'sub-agent');
 const dailyEntityCounts = new Map<string, ReadonlyMap<string, number>>();
 for (const [source, rows] of [[x.by_model, by_model], [x.by_tool, by_tool], [x.by_sub_agent, by_sub_agent]] as const) {
  if (!Array.isArray(source)) continue;
  source.forEach((value, index) => {
   const days = record(value).daily_counts;
   if (days == null) return;
   const series = new Map<string, number>();
   for (const [day, measurement] of Object.entries(record(days))) {
    const amount = count(measurement);
    if (!Number.isSafeInteger(amount) || amount === 0) throw new Error('Daily entity count is invalid.');
    series.set(usageDate(day), amount);
   }
   dailyEntityCounts.set(rows[index].key, series);
  });
 }
 return{coverage:usageCoverage(x),heatmap:usageHeatmap(x.heatmap),by_user:usageRows(x.by_user,'user'),by_agent:usageRows(x.by_agent,'agent'),by_model,by_tool,by_sub_agent,range,since:x.since,totals:{...usageDiagnosticTotals(t),...usageLatencyTotals(t),requests:count(t.requests),active_users:count(t.active_users),conversations:count(t.conversations),total_tokens:count(t.total_tokens),success_rate:nullable(t.success_rate),p95_request_duration_ms:nullable(t.p95_request_duration_ms)},by_day,dailyEntityCounts,...(comparison!==undefined?{comparison}:{})};
}
const counts=new Intl.NumberFormat('en-US');
export const usageCount=(value:number)=>counts.format(value);
export function usageDuration(value:number|null){return value===null?'—':value<1000?`${Math.round(value)} ms`:`${(value/1000).toFixed(value<10000?1:0)} s`;}
