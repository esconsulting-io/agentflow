import type {CostBudget,CostHost,CostPolicy} from './cost';
export type CostPartitionFields={pool_enabled:boolean;partition_mode?:never}|{partition_mode:'inherit'|'independent';pool_enabled?:never};
export type CostPartitionUpdate={expected_lock_version:number;fields:CostPartitionFields};
export type CostPartitionConfirmation={budget:CostBudget;policy:CostPolicy};
export function hasCostPartition(host:CostHost){return host.presentation==='scoped'&&host.pooledBudgets&&['hq_pool','account'].includes(host.target?.subject_type??'');}
export function isCostAccountPooled(host:CostHost,policy:CostPolicy,budget:CostBudget){
 return host.target?.subject_type==='account'&&(budget.primary_budget?.subject.provider===host.target.provider?budget.primary_budget.subject.subject_type==='hq_pool':policy.partitionMode!=='independent');
}
export function canEditCostPartition(host:CostHost,policy:CostPolicy|null,budget:CostBudget|null){return hasCostPartition(host)&&host.enabled&&host.state==='ready'&&host.canManageTenant===true&&host.canManageBudget!==false&&host.capabilities.includes('setPartition')&&Boolean(policy&&budget);}
export function costPartitionAction(host:CostHost,policy:CostPolicy,budget:CostBudget):{label:string;fields:CostPartitionFields}{
 if(host.target?.subject_type==='hq_pool')return policy.poolEnabled!==false?{label:'Disable shared pool',fields:{pool_enabled:false}}:{label:'Enable shared pool',fields:{pool_enabled:true}};
 return isCostAccountPooled(host,policy,budget)?{label:'Use own budget',fields:{partition_mode:'independent'}}:{label:'Use HQ pool',fields:{partition_mode:'inherit'}};
}
export function costPartitionMatches(policy:CostPolicy,fields:CostPartitionFields){return fields.pool_enabled!==undefined?(policy.poolEnabled!==false)===fields.pool_enabled:fields.partition_mode==='independent'?policy.partitionMode==='independent':policy.partitionMode===null;}
