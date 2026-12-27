import type {WorkspaceContext} from './workspace-scope';

export interface ArtifactAuthoringIntent {
 readonly id:string;
 readonly contextKey:string;
 readonly context:WorkspaceContext;
 readonly tenantId:string;
 readonly preferredAgentId:string|null;
 readonly origin:string;
 readonly seed:{readonly label:string;readonly description:string};
 readonly prompt:string;
}
export interface ArtifactRendererLiteral {readonly kind:'a2mdx';readonly definition:string;readonly example:string;}
export interface ArtifactDraftOccurrence {
 updatedAt?:string|null;
 readonly artifactId:string;
 readonly conversationId:string;
 readonly attemptId:string;
 readonly occurrenceId:string;
 readonly revision:string;
 readonly draft:ArtifactRendererLiteral|null;
 readonly content:Readonly<Record<string,unknown>>;
 readonly savedType:{readonly id:string;readonly name:string}|null;
 readonly discarded?:boolean;
 readonly finalized:boolean;
 readonly canEdit:boolean;
 readonly canSave:boolean;
}
export type ArtifactDraftSaveOutcome =
 | {readonly status:'saved';readonly occurrence:ArtifactDraftOccurrence}
 | {readonly status:'rejected'|'conflict'|'unknown';readonly message:string};
export type ArtifactDraftFinalizeOutcome =
 | {readonly status:'saved';readonly type:{readonly id:string;readonly name:string};readonly occurrence:ArtifactDraftOccurrence}
 | {readonly status:'rejected'|'unknown';readonly message:string};
export type ArtifactDraftAssignOutcome={readonly status:'assigned'}|{readonly status:'rejected'|'unknown';readonly message:string};
export interface ArtifactAuthoringRequest {readonly cancelled:boolean;readonly signal?:AbortSignal;}
export type ArtifactAuthoringUpdate=
 | {readonly kind:'conversation';readonly conversationId:string}
 | {readonly kind:'text';readonly text:string;readonly complete:boolean}
 | {readonly kind:'occurrence';readonly occurrence:ArtifactDraftOccurrence};
export interface ArtifactAuthoringHost {
 send(intent:ArtifactAuthoringIntent,conversationId:string|null,message:{readonly id:string;readonly text:string},publish:(update:ArtifactAuthoringUpdate)=>void,request:ArtifactAuthoringRequest):Promise<{readonly conversationId:string}>;
 read(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,request:ArtifactAuthoringRequest):Promise<ArtifactDraftOccurrence>;
 save(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,draft:ArtifactRendererLiteral,request:ArtifactAuthoringRequest):Promise<ArtifactDraftSaveOutcome>;
 discard(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,request:ArtifactAuthoringRequest):Promise<ArtifactDraftOccurrence>;
 finalize(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,request:ArtifactAuthoringRequest):Promise<ArtifactDraftFinalizeOutcome>;
 assign(intent:ArtifactAuthoringIntent,type:{readonly id:string;readonly name:string},request:ArtifactAuthoringRequest):Promise<ArtifactDraftAssignOutcome>;
 record(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence,type:{readonly id:string;readonly name:string},request:ArtifactAuthoringRequest):Promise<void>;
 returnToArtifacts(intent:ArtifactAuthoringIntent,request:ArtifactAuthoringRequest):Promise<void>;
}
export interface ArtifactAuthoringBridge {
 launch(intent:ArtifactAuthoringIntent,host:ArtifactAuthoringHost):Promise<void>;
}
