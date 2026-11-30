import type { paths } from './generated.js';
import type { Sdk, Spa } from './consumer-snapshot.js';

type Create = paths['/api/v1/skills']['post']['requestBody']['content']['application/json'];
type Update = paths['/api/v1/skills/{skill_id}']['patch']['requestBody']['content']['application/json'];
type Detail = paths['/api/v1/skills/{skill_id}']['get']['responses'][200]['content']['application/json'];
type Created = paths['/api/v1/skills']['post']['responses'][201]['content']['application/json'];
type Updated = paths['/api/v1/skills/{skill_id}']['patch']['responses'][200]['content']['application/json'];

// Compile actual public request types against server-accepted bodies, and server
// responses against the fields the SPA reads. These functions never dispatch I/O.
export function requests(sdkCreate: Sdk.SkillCreateOptions, sdkUpdate: Sdk.SkillUpdateOptions,
  spaCreate: Spa.SkillCreatePayload, spaUpdate: Spa.SkillUpdatePayload): [Create, Update, Create, Update] {
  return [sdkCreate, sdkUpdate, spaCreate, spaUpdate];
}
export function responses(detail: Detail, created: Created, updated: Updated): Spa.SkillDetail[] {
  return [detail, created, updated];
}

type ToolCreate = paths['/api/v1/tools']['post']['requestBody']['content']['application/json'];
type ToolUpdate = paths['/api/v1/tools/{tool_id}']['patch']['requestBody']['content']['application/json'];
type ArtifactCreate = paths['/api/v1/artifact-types']['post']['requestBody']['content']['application/json'];
type ArtifactUpdate = paths['/api/v1/artifact-types/{artifact_type_id}']['patch']['requestBody']['content']['application/json'];
type PromptUpdate = paths['/api/v1/prompt-blocks/{prompt_block_id}']['patch']['requestBody']['content']['application/json'];
type CompositionUpdate = paths['/api/v1/agents/{agent_id}/prompt-blocks']['put']['requestBody']['content']['application/json'];
type CompositionDetail = paths['/api/v1/agents/{agent_id}/prompt-blocks']['get']['responses'][200]['content']['application/json'];
type CompositionUpdated = paths['/api/v1/agents/{agent_id}/prompt-blocks']['put']['responses'][200]['content']['application/json'];

export function catalogRequests(
  sdkTool: Sdk.ToolCreateOptions, sdkToolUpdate: Sdk.ToolUpdateOptions,
  sdkArtifact: Sdk.ArtifactTypeCreateOptions, sdkArtifactUpdate: Sdk.ArtifactTypeUpdateOptions,
  sdkPromptUpdate: Sdk.PromptBlockUpdateOptions, spaTool: Spa.ToolCreatePayload,
  spaToolUpdate: Spa.ToolUpdatePayload, spaArtifactUpdate: Spa.ArtifactTypeUpdatePayload,
  spaPromptUpdate: Spa.PromptBlockPatch, spaComposition: Spa.AgentPromptBlocksUpdateRequest,
): [ToolCreate, ToolUpdate, ArtifactCreate, ArtifactUpdate, PromptUpdate,
  ToolCreate, ToolUpdate, ArtifactUpdate, PromptUpdate, CompositionUpdate] {
  return [sdkTool, sdkToolUpdate, sdkArtifact, sdkArtifactUpdate, sdkPromptUpdate,
    spaTool, spaToolUpdate, spaArtifactUpdate, spaPromptUpdate, spaComposition];
}
export function compositionResponses(get: CompositionDetail, put: CompositionUpdated): Spa.AgentPromptBlocksResponse[] {
  return [get, put];
}


type ApprovalBody = paths['/api/v1/approvals/{approval_id}/respond']['post']['requestBody']['content']['application/json'];
type BulkBody = paths['/api/v1/approvals/bulk-respond']['post']['requestBody']['content']['application/json'];
type ApprovalReceipt = paths['/api/v1/approvals/{approval_id}/respond']['post']['responses'][200]['content']['application/json'];
type CancellationReceipt = paths['/api/v1/approvals/{approval_id}']['delete']['responses'][200]['content']['application/json'];
export function approvalRequests(sdk: Sdk.ApprovalResponseBody, bulk: Sdk.BulkApprovalBody, spa: Spa.ApprovalResponseRequest):
  [ApprovalBody, BulkBody, ApprovalBody] { return [sdk, bulk, spa]; }
export function approvalResponses(decision: ApprovalReceipt, cancelled: CancellationReceipt):
  [Spa.ApprovalDecisionReceipt, Spa.ApprovalCancellationReceipt] { return [decision, cancelled]; }


// The SDK parses timestamps and derives terminal state. Its identity and status
// fields come directly from these required wire fields.
type Run = paths['/api/v1/runs/{run_id}']['get']['responses'][200]['content']['application/json'];
type CancelledRun = paths['/api/v1/runs/{run_id}/cancel']['post']['responses'][200]['content']['application/json'];
export function runIdentity(run: Run): Pick<Sdk.ConversationRun, 'id' | 'conversation_id' | 'status'> {
  return run;
}
export function cancellationOutcome(run: CancelledRun):
  Pick<Sdk.RunCancellationResult, 'run_id' | 'status' | 'success' | 'fully_cancelled' | 'system_event_written' | 'retryable'> {
  return run;
}

type Retry = paths['/api/v1/conversations/{conversation_id}/turns/{message_id}/retry']['post']['requestBody']['content']['application/json'];
export function retryRequests(sdk: Sdk.FailedTurnRetryBody, spa: Spa.FailedTurnRetryBody): [Retry, Retry] {
  return [sdk, spa];
}
