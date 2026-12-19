import type{UsageMetrics}from'./usage';
import { createReportDateFormatter } from './report-formatting.ts';
export const usageArrays=['by_day','by_model','by_tool','by_sub_agent','by_user','by_agent','heatmap']as const;
export type UsageCoverage=Record<typeof usageArrays[number],boolean>;
export function usageCoverage(value:Record<string,unknown>):UsageCoverage{for(const key of ['by_model','by_tool','by_user','by_agent'])if(!Array.isArray(value[key]))throw new Error('A required Usage breakdown is invalid.');return Object.fromEntries(usageArrays.map(key=>[key,Array.isArray(value[key])]))as UsageCoverage;}
export function usageDate(value:unknown):string{if(typeof value!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(value)||!Number.isFinite(Date.parse(value+'T00:00:00Z'))||new Date(value+'T00:00:00Z').toISOString().slice(0,10)!==value)throw new Error('Usage daily date is invalid.');return value;}
export function usageDateLabels(days: ReadonlyArray<{ date: string }>): string[] {
  const years = new Set(days.map(day => day.date.slice(0, 4)));
  const formatter = createReportDateFormatter('en-US', { timeZone: 'UTC', includeYear: years.size > 1 });
  return days.map(day => formatter.format(Date.parse(day.date)));
}
const inspectionDateFormatter = createReportDateFormatter('en-US', { timeZone: 'UTC', includeYear: true });
export function usageInspectionDate(date: string): string {
  return inspectionDateFormatter.format(Date.parse(date));
}
export function usageHasActivity(m:UsageMetrics):boolean{return m.totals.requests>0||m.totals.active_users>0||m.totals.conversations>0||m.totals.total_tokens>0||(m.totals.tool_calls??0)>0||(m.totals.sub_agent_calls??0)>0||(m.totals.assistant_messages??0)>0;}
