import {toolsResourceKey} from './tools-workspace.ts';
import type {ToolsOperationContext} from './tools-repository.ts';
import type {ToolSettings} from './tool-settings.ts';
import {shallowReactive} from 'vue';
export interface ToolWriteOutcome{contextKey:string;id:string;moduleName?:string;stage:'metadata'|'approval'|'availability'|'rename'|'delete';expected?:Partial<Pick<ToolSettings,'description'|'group'|'tags'|'enabled'|'requiresApproval'>>;minimumRevision?:number}
const tools=shallowReactive(new Map<string,ToolWriteOutcome>()),modules=shallowReactive(new Map<string,{contextKey:string;sha256:string;agentId:string}>()),runs=shallowReactive(new Set<string>());
const key=(context:ToolsOperationContext,kind:string,id:string)=>JSON.stringify([toolsResourceKey(context),kind,id]);
export function pendingToolWrite(context:ToolsOperationContext,id:string,moduleName?:string){return tools.get(key(context,'tool',id))??(moduleName?[...tools.entries()].find(([identity,item])=>JSON.parse(identity)[0]===toolsResourceKey(context)&&item.moduleName===moduleName)?.[1]:undefined);}
export function beginToolWrite(context:ToolsOperationContext,value:Omit<ToolWriteOutcome,'contextKey'>){tools.set(key(context,'tool',value.id),{...value,contextKey:context.key});}
export function finishToolWrite(context:ToolsOperationContext,id:string){tools.delete(key(context,'tool',id));}
export function verifyToolWrite(context:ToolsOperationContext,record:ToolSettings){const pending=pendingToolWrite(context,record.id);if(!pending?.expected||pending.minimumRevision!==undefined&&record.revision<pending.minimumRevision)return !pending;const matches=Object.entries(pending.expected).every(([field,value])=>JSON.stringify(record[field as keyof ToolSettings])===JSON.stringify(value));if(matches)finishToolWrite(context,record.id);return matches;}
export const pendingModuleWrite=(context:ToolsOperationContext,name:string)=>modules.get(key(context,'module',name));
export function beginModuleWrite(context:ToolsOperationContext,name:string,sha256:string,agentId:string){modules.set(key(context,'module',name),{contextKey:context.key,sha256,agentId});}
export function finishModuleWrite(context:ToolsOperationContext,name:string){modules.delete(key(context,'module',name));}
export const pendingToolRun=(context:ToolsOperationContext,agentId:string,name:string)=>runs.has(key(context,'run',JSON.stringify([agentId,name])));
export function beginToolRun(context:ToolsOperationContext,agentId:string,name:string){runs.add(key(context,'run',JSON.stringify([agentId,name])));}
export function finishToolRun(context:ToolsOperationContext,agentId:string,name:string){runs.delete(key(context,'run',JSON.stringify([agentId,name])));}
