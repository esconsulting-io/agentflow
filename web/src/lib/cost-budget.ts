import type {CostBudget,CostHost,CostPolicy,CostReporting,CostSubject} from './cost';
export const costCapError='Enter at least $0.01 or leave the field empty.';
export function parseCostCap(text:string):{ok:true;value:number|null}|{ok:false;message:string}{
 if(!text.trim())return {ok:true,value:null};const value=Number(text.trim());
 return Number.isFinite(value)&&value>=.01?{ok:true,value}:{ok:false,message:costCapError};
}
export function scopedCostOverride(host:CostHost){return host.presentation==='scoped'&&host.target!=null&&host.target.subject_type!=='tenant';}
export function sameCostSubject(a:CostSubject|null|undefined,b:CostSubject|null|undefined){return Boolean(a&&b&&a.provider===b.provider&&a.subject_type===b.subject_type&&a.subject_id===b.subject_id);}
export function canEditCostCap(host:CostHost,budget:CostBudget|null,policy:CostPolicy|null){
 if(!host.enabled||host.state!=='ready'||host.canManageTenant!==true||host.canManageBudget===false||!budget)return false;
 if(!scopedCostOverride(host)&&budget.explicit_cap_known===false)return false;
 if(host.presentation==='package')return host.capabilities.includes('setTenantCap');
 if(!host.target||!sameCostSubject(host.target,budget.primary_budget?.subject))return false;
 return scopedCostOverride(host)?Boolean(policy)&&host.capabilities.includes('setScopedCap'):host.capabilities.includes('setTenantCap');
}
export function costExactMoney(value:number|null|undefined,exact?:string|null){
 const amount=costAmount(value,exact);if(amount===null)return '—';
 if(amount!==0&&Math.abs(amount)<.01)return `${exact?.trim()||String(amount)} USD`;
 return new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',maximumFractionDigits:2}).format(amount);
}
export function costAmount(value:unknown,exact?:unknown):number|null {
 if(typeof exact==='string'&&exact.trim()&&Number.isFinite(Number(exact)))return Number(exact);
 return typeof value==='number'&&Number.isFinite(value)?value:null;
}
export function reportedCostMonth(host:CostHost,budget:CostBudget|null,report:CostReporting|null){
 const primary=host.presentation==='scoped'?report?.primary_budget:budget?.primary_budget;
 const value=primary?.recorded_monthly_cost_usd,exact=primary?.recorded_monthly_cost_usd_exact;
 return {value:costAmount(value,exact),exact:typeof exact==='string'?exact:null};
}
