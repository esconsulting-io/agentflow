import type { ArtifactDetailsUpdate } from './artifact-details';
import type {ArtifactTypeRecord,ArtifactsHost,ArtifactAvailabilityCommand,ArtifactAvailabilityConfirmation} from './artifacts';
import type {ArtifactAuthoringHost} from './artifact-authoring';
export type ArtifactDraftPersistence=Pick<ArtifactAuthoringHost,'send'|'read'|'save'|'discard'|'finalize'|'assign'>;
export interface ArtifactsRepository{
 mode?:'demo'|'live';
 authoring?:ArtifactDraftPersistence;
 subscribeHost?(listener:(host:ArtifactsHost)=>void):()=>void;
 cachedHost?(contextKey:string):ArtifactsHost|null;
 cachedTypes?(contextKey:string):ArtifactTypeRecord[]|null;
 hostAndTypes?(contextKey:string,signal:AbortSignal):Promise<{host:ArtifactsHost;types?:ArtifactTypeRecord[];listError?:unknown}>;
 warmUp?():void;
 retire?():void;
 recovery:{current:ArtifactAvailabilityConfirmation|null;verify?(change:ArtifactAvailabilityConfirmation,signal:AbortSignal):Promise<ArtifactTypeRecord>};
 host(contextKey:string,signal:AbortSignal):Promise<ArtifactsHost>;
 listTypes(contextKey:string,signal:AbortSignal):Promise<ArtifactTypeRecord[]>;
 retrieveType(contextKey:string,id:string,signal:AbortSignal):Promise<ArtifactTypeRecord>;
 updateDetails?(command: ArtifactDetailsUpdate, signal: AbortSignal): Promise<ArtifactTypeRecord>;
 setAvailability(command:ArtifactAvailabilityCommand,signal:AbortSignal):Promise<ArtifactTypeRecord>;
}
