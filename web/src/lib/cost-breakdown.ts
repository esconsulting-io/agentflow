import type { UsageByUser, UsageEnforcementDiagnostic } from "./responses/usage.ts";
import type {CostEnforcement,CostPresentation,CostSummary} from './cost';
import { withModelLabels } from './model-display.ts';
import { modelChartColors, otherModelColor } from './model-chart-colors.ts';
export type CostChartRow={id:string;label:string;cost:number;color?:string;provider?:string;model?:string};
export type CostUserRow={key:string;userId:string|null;user:string;principal:string;cost:number;requests:number;month:number|null;cap:number|null;remaining:number|null;percent:number|null;explicitCap:number|null;editable:boolean;diagnostic:UsageEnforcementDiagnostic|null};

export function costModelRows(summary:CostSummary,presentation:CostPresentation):CostChartRow[]{
 const grouped=new Map<string,{id:string;provider:string;model:string;cost:number}>();
 for(const {provider,model,cost_usd} of summary.by_model){
  const id=JSON.stringify([provider,model]),previous=grouped.get(id);
  grouped.set(id,{id,provider,model,cost:(previous?.cost??0)+cost_usd});
 }
 const ranked=[...grouped.values()].filter(row=>row.cost>0).sort((a,b)=>b.cost-a.cost),limit=presentation==='package'?5:4;
 const leaders=ranked.slice(0,limit);
 const colors=modelChartColors(leaders);
 const top=withModelLabels(leaders).map(row=>({...row,color:colors.get(row.id)}));
 const other=ranked.slice(limit).reduce((sum,row)=>sum+row.cost,0);
 return [...top,...(other>0?[{id:'other',label:'Other',cost:other,color:otherModelColor}]:[])];
}
export function costAgentRows(summary:CostSummary,presentation:CostPresentation):CostChartRow[]{
 const rows=summary.by_agent.map((row,index)=>({id:JSON.stringify([row.agent_id,index]),label:row.agent_name?.trim()||row.agent_id?.trim()||'Agent',cost:row.cost_usd}));
 return presentation==='scoped'?rows.filter(row=>row.cost>0).sort((a,b)=>b.cost-a.cost):rows;
}
function userRow(usage:UsageByUser|undefined,diagnostic:UsageEnforcementDiagnostic|undefined,key:string):CostUserRow{
 const userId=usage?.user_id?.trim()||diagnostic?.principal_id?.trim()||null;
 const month=diagnostic?.settled_usd??usage?.recorded_monthly_cost_usd??null;
 const cap=diagnostic?.cap_usd??usage?.user_cap_usd??null;
 return {key,userId,user:userId??'Unattributed',principal:diagnostic?.principal_kind??usage?.principal_type??'unknown',cost:usage?.cost_usd??0,requests:usage?.requests??0,month,cap,remaining:cap!==null&&month!==null?cap-month:usage?.user_cap_remaining_usd??null,percent:usage?.user_cap_percent_used??null,explicitCap:typeof usage?.monthly_budget_usd==='number'?usage.monthly_budget_usd:null,editable:diagnostic?diagnostic.can_update===true:usage?.budget_editable===true,diagnostic:diagnostic??null};
}
export function costUserRows(summary:Pick<CostSummary,'by_user'>,enforcement:CostEnforcement|null,presentation:CostPresentation):CostUserRow[]{
 if(presentation==='scoped')return summary.by_user.map((usage,index)=>{
  const row=userRow(usage,undefined,JSON.stringify([usage.user_id,usage.principal_type,index]));
  return {...row,month:usage.recorded_monthly_cost_usd,cap:usage.user_cap_usd,remaining:usage.user_cap_remaining_usd,percent:usage.user_cap_percent_used};
 });
 const usageById=new Map<string,UsageByUser>(),diagnosticById=new Map<string,UsageEnforcementDiagnostic>();
 const nullUsage:UsageByUser[]=[],nullDiagnostics=new Map<string,UsageEnforcementDiagnostic>();
 for(const row of summary.by_user){const id=row.user_id?.trim();if(id)usageById.set(id,row);else nullUsage.push(row);}
 for(const row of enforcement?.principals??[]){const id=row.principal_id?.trim();if(id)diagnosticById.set(id,row);else nullDiagnostics.set(row.principal_kind,row);}
 const rows=[...new Set([...usageById.keys(),...diagnosticById.keys()])].map(id=>userRow(usageById.get(id),diagnosticById.get(id),JSON.stringify(['user',id])));
 const matched=new Set<string>();
 for(const [index,usage]of nullUsage.entries()){matched.add(usage.principal_type);rows.push(userRow(usage,nullDiagnostics.get(usage.principal_type),JSON.stringify(['unattributed',usage.principal_type,index])));}
 for(const [kind,diagnostic]of nullDiagnostics)if(!matched.has(kind))rows.push(userRow(undefined,diagnostic,JSON.stringify(['unattributed',kind])));
 return rows.sort((a,b)=>b.cost-a.cost||(b.month??-Infinity)-(a.month??-Infinity));
}
export function sortedCostRows<T>(rows:readonly T[],sort:{columnId:string;direction:'asc'|'desc'}|null,value:(row:T,column:string)=>unknown):T[]{
 if(!sort)return [...rows];const direction=sort.direction==='asc'?1:-1;
 return [...rows].sort((a,b)=>{const left=value(a,sort.columnId),right=value(b,sort.columnId);if(left==null)return right==null?0:1;if(right==null)return-1;return direction*(typeof left==='number'&&typeof right==='number'?left-right:String(left).localeCompare(String(right)));});
}
