import {ref} from 'vue';
import type {CostHost,CostUserBudget,CostUserConfirmation} from './cost';
import type {CostUserRow} from './cost-breakdown';
import {createCostRead} from './cost-requests.ts';
import {createCostMutation} from './cost-mutations.ts';
export function canEditCostUser(host:CostHost,row:CostUserRow|null|undefined,saved?:CostUserBudget|null){
 return host.enabled&&host.state==='ready'&&host.canManageTenant===true&&host.canManageBudget!==false&&!(host.presentation==='scoped'&&host.pooledBudgets)&&host.capabilities.includes('setUserCap')&&Boolean(row?.userId?.trim())&&row?.editable===true&&saved?.explicit_cap_known!==false&&(!saved||!Object.hasOwn(saved,'can_update')||saved.can_update===true);
}
export function createCostUserOperation(){return {current:createCostRead<CostUserBudget>(),mutation:createCostMutation<CostUserConfirmation>(),message:ref<string|null>(null),intended:null as number|null};}
export type CostUserOperation=ReturnType<typeof createCostUserOperation>;
