import {costPartitionApi} from './cost-partition-api.ts';
import type {CostFixtureBase} from './cost-api.ts';
export function costReportingApi(base:CostFixtureBase='XT'){
 const api=costPartitionApi(base),read=api.read.bind(api);
 api.records.reporting.rollups[0].cost_usd=base==='XH'?110:base==='XP'?60:base==='XI'?30:210.5;
 api.records.reporting.rollups[0].cost_usd_exact=String(api.records.reporting.rollups[0].cost_usd);
 api.read=(view,url)=>{
  const result=read(view,url);
  if(view==='reporting'&&result){const report=result as typeof api.records.reporting;report.before='2026-04-15T12:00:00.000Z';report.since=new Date(Date.parse(report.before)-Number(url.searchParams.get('days')??30)*86400000).toISOString();}
  if(view==='summary'&&url.searchParams.get('range')==='all'&&result){const summary=result as typeof api.records.summary;summary.totals.cost_usd=400;summary.totals.cost_usd_exact='400';}
  return result;
 };
 return api;
}
