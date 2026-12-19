import { parseBudgetPolicyTemplate } from "./responses/usage.ts";
import type { BudgetPolicyTemplate } from "./responses/usage.ts";
import type { BudgetPolicyTemplateUpdateRequest as BudgetPolicyTemplateUpdate } from '@es-agentflow/sdk';
import type {CostHost} from './cost';
export type CostTemplate=BudgetPolicyTemplate;
export type CostTemplateUpdate=BudgetPolicyTemplateUpdate;
const accountDefaultSuffix='-independent-account';
export const accountDefaultPolicyId=(providerId:string)=>providerId+accountDefaultSuffix;
export function parseCostTemplate(value:unknown):CostTemplate {
 const template=parseBudgetPolicyTemplate(value);
 if(!template.policy_id.endsWith(accountDefaultSuffix)||!Number.isFinite(Number(template.document.monthly_cap_usd)))throw new Error('Invalid account default template.');
 return template;
}
export function hasCostAccountDefault(host:CostHost){return host.presentation==='scoped'&&host.pooledBudgets&&host.target?.subject_type==='tenant';}
export function canEditCostTemplate(host:CostHost){return hasCostAccountDefault(host)&&host.enabled&&host.state==='ready'&&host.canManageTenant===true&&host.canManageBudget!==false&&host.capabilities.includes('setTemplate');}
export function costTemplateUpdate(template:CostTemplate,text:string):CostTemplateUpdate {
 return {expected_lock_version:template.lock_version,document:{...structuredClone(template.document),monthly_cap_usd:text.trim()}};
}
