import type { WorkspaceContext } from './workspace-scope';

export type ToolsHostState = 'ready' | 'target-selection' | 'checking-tenant' | 'provisioning' | 'verification-error';
export interface ToolsPermissions { manage: boolean; approval: boolean; execute: boolean }
export interface ToolsHost {
  state: ToolsHostState;
  permissions: ToolsPermissions;
  mainAgentId: string | null;
  operationsUrl?: string;
  agents?: { id: string; name: string }[];
  mcpCatalog?: {list:boolean;install:boolean};
  configurationScope?: 'tenant'|'override';
  identity?: {tenantKey:string;principalId:string;authEpoch?:number};
  integrations?:{list:boolean;create:boolean;update:boolean;configure:boolean;test:boolean;retrieve?:boolean;remove?:boolean};
  authoring?:{send:boolean;read:boolean;updateContent:boolean;updateState:boolean;validate:boolean;register:boolean};
}

export function toolsContextKey(context?: WorkspaceContext): string {
  return JSON.stringify(['demo', context?.provider.provider_id ?? '', ...(context?.path?.path ?? []).map(ref => [ref.provider, ref.scope_type, ref.scope_id])]);
}

export function toolsResourceKey(context:{key:string;host:ToolsHost}):string{
 return context.host.identity?JSON.stringify(['tools',context.host.identity.tenantKey,context.host.identity.principalId]):context.key;
}
export function toolsTenantKey(context:{key:string;host:ToolsHost}):string{
 return context.host.identity?JSON.stringify(['tools-tenant',context.host.identity.tenantKey]):context.key;
}

export function parseToolsHost(value: unknown): ToolsHost {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid Tools workspace.');
  const host = value as Record<string, unknown>;
  const permissions = host.permissions as Record<string, unknown> | undefined;
  if (!['ready', 'target-selection', 'checking-tenant', 'provisioning', 'verification-error'].includes(String(host.state)) ||
      !permissions || ['manage', 'approval', 'execute'].some(key => typeof permissions[key] !== 'boolean') ||
      !(host.mainAgentId === null || typeof host.mainAgentId === 'string' && host.mainAgentId.trim())) {
    throw new Error('Invalid Tools workspace.');
  }
  if (host.operationsUrl !== undefined && host.operationsUrl !== '/demo/tools/manage.json') throw new Error('Invalid Tools operation boundary.');
  if(host.configurationScope!==undefined&&!['tenant','override'].includes(String(host.configurationScope)))throw new Error('Invalid Tools configuration scope.');
  const integrations=host.integrations as ToolsHost['integrations'];
  const authoring=host.authoring as ToolsHost['authoring'];
  if(authoring!==undefined&&(!authoring||['send','read','updateContent','updateState','validate','register'].some(key=>typeof authoring[key as keyof typeof authoring]!=='boolean')))throw new Error('Invalid authoring capabilities.');
  if(integrations!==undefined&&(!integrations||['list','create','update','configure','test'].some(key=>typeof integrations[key as keyof typeof integrations]!=='boolean')||[integrations.retrieve,integrations.remove].some(value=>value!==undefined&&typeof value!=='boolean')))throw new Error('Invalid integration capabilities.');
  const identity=host.identity as ToolsHost['identity'];
  if(identity!==undefined&&(!identity||typeof identity.tenantKey!=='string'||!identity.tenantKey.trim()||typeof identity.principalId!=='string'||!identity.principalId.trim()))throw new Error('Invalid Tools authorization identity.');
  const catalog=host.mcpCatalog as ToolsHost['mcpCatalog'];
  if(catalog!==undefined&&(!catalog||typeof catalog.list!=='boolean'||typeof catalog.install!=='boolean'))throw new Error('Invalid MCP catalog capabilities.');
  const agents: ToolsHost['agents'] = host.agents === undefined ? undefined : Array.isArray(host.agents) ? host.agents.map(agent => {
    if (!agent || typeof agent !== 'object' || typeof agent.id !== 'string' || !agent.id.trim() || typeof agent.name !== 'string' || !agent.name.trim()) throw new Error('Invalid Tools agent directory.');
    return { id: agent.id as string, name: agent.name as string };
  }) : undefined;
  if (host.agents !== undefined && (!agents || new Set(agents.map(agent => agent.id)).size !== agents.length)) throw new Error('Invalid Tools agent directory.');
  return { state: host.state as ToolsHostState, mainAgentId: host.mainAgentId as string | null,
    ...(host.operationsUrl ? { operationsUrl: String(host.operationsUrl) } : {}),
    ...(agents ? { agents } : {}),
    ...(catalog?{mcpCatalog:{list:catalog.list,install:catalog.install}}:{}),
    ...(host.configurationScope?{configurationScope:host.configurationScope as 'tenant'|'override'}:{}),
    ...(identity?{identity:{tenantKey:identity.tenantKey,principalId:identity.principalId}}:{}),
    ...(integrations?{integrations:{list:integrations.list,create:integrations.create,update:integrations.update,configure:integrations.configure,test:integrations.test,...(integrations.retrieve===undefined?{}:{retrieve:integrations.retrieve}),...(integrations.remove===undefined?{}:{remove:integrations.remove})}}:{}),
    ...(authoring?{authoring:{send:authoring.send,read:authoring.read,updateContent:authoring.updateContent,updateState:authoring.updateState,validate:authoring.validate,register:authoring.register}}:{}),
    permissions: { manage: permissions.manage as boolean, approval: permissions.approval as boolean, execute: permissions.execute as boolean } };
}
