import {ref,shallowRef} from 'vue';
import type {CostBudgetConfirmation,CostHost,CostUserConfirmation} from './cost';
import type {CostTemplate} from './cost-template';
import type {CostPartitionConfirmation,CostPartitionFields} from './cost-partition';
import {createCostMutation} from './cost-mutations.ts';
import {createCostUserOperation,type CostUserOperation} from './cost-user-budget.ts';
const sessions=new WeakMap<object,string>();let sessionSequence=0;
export function costSessionKey(session:object){let key=sessions.get(session);if(!key){key=`cost-session-${++sessionSequence}`;sessions.set(session,key);}return key;}
export function costAuthorityKey(host:CostHost){return JSON.stringify([host.tenantId,host.authEpoch,host.target?[host.target.provider,host.target.subject_type,host.target.subject_id]:null,host.presentation]);}
export function createCostOwnerOperations(){
 const userOperations=new Map<string,CostUserOperation>();
 return {capMutation:createCostMutation<CostBudgetConfirmation>(),capMessage:ref<string|null>(null),capIntent:shallowRef<{value:number|null;baseline:number|null}|null>(null),templateMutation:createCostMutation<CostTemplate>(),templateMessage:ref<string|null>(null),templateIntent:ref<string|null>(null),partitionMutation:createCostMutation<CostPartitionConfirmation>(),partitionMessage:ref<string|null>(null),partitionIntent:shallowRef<CostPartitionFields|null>(null),userOperations,revision:ref(0),acceptedSummaryRevision:ref(-1),userOperationFor(id:string){let operation=userOperations.get(id);if(!operation){operation=createCostUserOperation();userOperations.set(id,operation);}return operation;}};
}
export type CostOwnerOperations=ReturnType<typeof createCostOwnerOperations>;
const owners=new Map<string,CostOwnerOperations>();
const sessionOwners=new Map<string,Set<string>>();
export function costOwnerOperations(key:string,sessionKey?:string){let owner=owners.get(key);if(!owner){owner=createCostOwnerOperations();owners.set(key,owner);}if(sessionKey){let keys=sessionOwners.get(sessionKey);if(!keys){keys=new Set();sessionOwners.set(sessionKey,keys);}keys.add(key);}return owner;}
export function retireCostSessionOperations(sessionKey:string){const keys=sessionOwners.get(sessionKey);if(keys)for(const key of keys)owners.delete(key);sessionOwners.delete(sessionKey);}
export function clearSettledCostFeedback(owner:CostOwnerOperations){
 for(const [mutation,message]of [[owner.capMutation,owner.capMessage],[owner.templateMutation,owner.templateMessage],[owner.partitionMutation,owner.partitionMessage]]as const){if(['confirmed','reconciled','rejected'].includes(mutation.phase.value)){mutation.reset();message.value=null;}}
 for(const operation of owner.userOperations.values())if(['confirmed','reconciled','rejected'].includes(operation.mutation.phase.value)){operation.mutation.reset();operation.message.value=null;}
}
