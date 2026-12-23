import { parseArtifactTypeDetail, parseArtifactTypeSummary } from "./responses/artifacts.ts";
import type { ArtifactTypeSummary } from "./responses/artifacts.ts";
import type {WorkspaceContext} from './workspace-scope';

export type ArtifactTypeRecord=ArtifactTypeSummary & {body?:string;availabilitySource?:import('./resource-availability.ts').AvailabilitySource};
export interface ArtifactsHost{state:'ready'|'target-selection'|'provisioning'|'verification-error';canManage:boolean|null;canCreate:boolean;canSetAvailability:boolean;tenantId:string;mainAgentId:string|null}
export interface ArtifactAvailabilityCommand{reset?:boolean;context:string;id:string;available:boolean;mode:'tenant'|'scope';binding:{resource_type:'artifact_type';resource_id:string;binding_action:'add'|'remove';binding_document:{enabled:boolean};provider_id:string;scope_type:string;scope_id:string|null;path:unknown[]}}
export interface ArtifactAvailabilityConfirmation{command:ArtifactAvailabilityCommand;label:string;targetLabel:string;current:ArtifactTypeRecord}
export class ArtifactWriteError extends Error{readonly definite:boolean;constructor(definite:boolean){super('Could not complete the artifact operation.');this.definite=definite;}}
export interface ArtifactIntakeState{label:string;description:string;error:string;busy?:boolean;change(field:'label'|'description',value:string):void;submit():void}
export interface ArtifactsCompanionView{mode?:'detail'|'create';intake?:ArtifactIntakeState;type:ArtifactTypeRecord|null;title:string;state:'loading'|'ready'|'error'}
export const artifactsPath='/configuration/artifacts';
export const artifactLabel=(type:ArtifactTypeRecord)=>type.label?.trim()||type.name;
export function artifactSource(type:ArtifactTypeRecord):'System'|'User'{return type.source==='system'?'System':'User';}
export const artifactDisplayMode=(type:ArtifactTypeRecord)=>type.display_mode?type.display_mode.charAt(0).toUpperCase()+type.display_mode.slice(1):'—';
export function artifactsContextKey(context:WorkspaceContext){return JSON.stringify([context.provider.provider_id,context.path?.path??[]]);}
export function parseArtifactTypes(value:unknown):ArtifactTypeRecord[]{if(!Array.isArray(value))throw new Error('Invalid artifact catalog.');const types=value.map(row=>row&&typeof row==='object'&&'body'in row?parseArtifactTypeDetail(row):parseArtifactTypeSummary(row));if(new Set(types.map(t=>t.id)).size!==types.length)throw new Error('Duplicate artifact type identity.');return types;}
export function parseArtifactsHost(value:unknown):ArtifactsHost{if(!value||typeof value!=='object')throw new Error('Invalid artifact workspace.');const host=value as ArtifactsHost;if(!['ready','target-selection','provisioning','verification-error'].includes(host.state)||(host.canManage!==null&&typeof host.canManage!=='boolean')||typeof host.tenantId!=='string'||typeof host.canCreate!=='boolean'||typeof host.canSetAvailability!=='boolean')throw new Error('Invalid artifact workspace.');return host;}
