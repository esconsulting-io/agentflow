import type {CostBudget,CostHost,CostReporting} from './cost';
import {costAmount} from './cost-budget.ts';
export type CostAccountRow={key:string;id:string;name:string;cost:number|null;requests:number|null};
export function costReportingView(host:CostHost,report:CostReporting,budget:CostBudget|null){
 const notes:string[]=[],rows:CostAccountRow[]=[],seen=new Set<string>();
 const lineage=report.lineage.filter(row=>row.provider===host.target?.provider&&row.subject_type==='account');
 for(const row of lineage){
  if(typeof row.subject_id!=='string'||!row.subject_id||seen.has(row.subject_id)){notes.push('Account identities are incomplete.');continue;}
  seen.add(row.subject_id);const cost=costAmount(row.direct_cost_usd,row.direct_cost_usd_exact),requests=costAmount(row.direct_requests);
  if(cost===null||requests===null)notes.push('Account attribution is incomplete.');
  rows.push({key:row.subject_id,id:row.subject_id,name:typeof row.display_name==='string'&&row.display_name?row.display_name:row.subject_id,cost,requests});
 }
 const totalRow=report.rollups.find(row=>row.rollup_schema==='total'),total=totalRow?costAmount(totalRow.cost_usd,totalRow.cost_usd_exact):null;
 const selected=lineage.find(row=>row.subject_id===host.target?.subject_id);
 let metrics:Array<{label:string;value:number|null}>=[];
 if(host.target?.subject_type==='hq_pool'){
  const direct=selected?costAmount(selected.direct_cost_usd,selected.direct_cost_usd_exact):null,descendant=selected?costAmount(selected.descendant_cost_usd,selected.descendant_cost_usd_exact):null;
  metrics=[{label:'HQ direct',value:direct},{label:'Descendants',value:descendant},{label:'Inclusive total',value:direct===null||descendant===null?null:direct+descendant}];
  if(direct===null||descendant===null)notes.push('Selected HQ attribution unavailable');
 }else if(host.target?.subject_type==='account'){
  const attributed=selected?costAmount(selected.direct_cost_usd,selected.direct_cost_usd_exact):null,cap=costAmount(budget?.primary_budget.effective_cap_usd,budget?.primary_budget.effective_cap_usd_exact),month=costAmount(budget?.primary_budget.recorded_monthly_cost_usd,budget?.primary_budget.recorded_monthly_cost_usd_exact);
  metrics=[{label:'Account spend',value:attributed},{label:'Effective cap',value:cap},{label:'Unspent cap (before reservations)',value:cap===null||month===null?null:Math.max(cap-month,0)}];
  if(attributed===null)notes.push('Selected account attribution unavailable');
  if(cap===null||month===null)notes.push('Resolved funding amount unavailable');
 }else{
  const account=rows.length&&rows.length===lineage.length&&rows.every(row=>row.cost!==null)?rows.reduce((sum,row)=>sum+row.cost!,0):null;
  const residual=account===null||total===null||account>total?null:total-account;
  metrics=[{label:'Account spend',value:account},{label:'Unscoped tenant spend',value:residual},{label:'Portfolio total',value:total}];
  if(account===null)notes.push('Account attribution unavailable');
  if(total===null)notes.push('Portfolio total unavailable');
  if(residual===null)notes.push('Unscoped tenant spend unavailable');
  if(account!==null&&total!==null&&account>total)notes.push('Account attribution exceeds the reported total; these projections are incomplete.');
 }
 return {rows,metrics,notes:[...new Set(notes)],incomplete:notes.length>0};
}
