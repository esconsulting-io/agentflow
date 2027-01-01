import {type CanvasEmbed,prepareCanvasFigures,prepareSavedDatasetArtifact,type SavedDatasetContent} from '@es-agentflow/acorn-ui-elements';
import {combinedChart,metrics} from './chat-visual-artifact.js';
import type { IconSource } from '@es-agentflow/acorn-ui-core';
import { checkStreamFrameSize } from './chat-wire/stream-size.js';
import {
 ConversationRecovery, IncompleteStreamError, StreamProtocolError,
 type AgentSummary, type ArtifactTypeSummary, type BaseAgentRequest, type PlanStepOp,
 type BackgroundSubAgentTaskProjection as BackgroundSubAgentTask,
 postEffectiveConfigApiV1AdminScopesEffectiveConfigPost,
 listConversationArtifactsApiV1ConversationsConversationIdArtifactsGet,
 callAgentFromArtifactApiV1ArtifactsArtifactIdCallAgentPost,
 recordArtifactActionApiV1ArtifactsArtifactIdActionPost,
 createKnowledgeBaseFromDraftApiV1KnowledgeBasesFromDraftPost, createGuardrailFromDraftApiV1GuardrailsFromDraftPost, createAgentFromDraftApiV1AgentsFromDraftPost, createArtifactTypeFromDraftApiV1ArtifactTypesFromDraftPost,
 getArtifactApiV1ArtifactsArtifactIdGet,
 updateArtifactContentApiV1ArtifactsArtifactIdContentPatch,
 updateArtifactStateApiV1ArtifactsArtifactIdStatePatch,
 listPodcastVoicesRouteApiV1ArtifactsPodcastEpisodeVoicesGet,
 previewPodcastVoiceRouteApiV1ArtifactsPodcastEpisodeVoicesVoiceIdPreviewGet,
 regeneratePodcastEpisodeAudioFromArtifactApiV1ArtifactsArtifactIdPodcastEpisodeRegeneratePost,
 listAgentsApiV1AgentsGet,
 listAvailableModelsApiV1ModelsGet,
 listAgentMentionTypesApiV1AgentsAgentIdMentionTypesGet,
 searchAgentMentionTypeOptionsApiV1AgentsAgentIdMentionTypesMentionTypeIdSearchGet,
 listArtifactTypesApiV1ArtifactTypesGet,
 getConversationGoalOverviewApiV1ConversationsConversationIdGoalGet,
 getConversationInfoViewApiV1ConversationsConversationIdInfoGet,
 updateConversationPartFeedbackApiV1ConversationsConversationIdPartsPartIdFeedbackPatch,
 selectCompareVariantApiV1ConversationsConversationIdCompareSelectPost,
 llmRecommendApiV1LlmRecommendPost,
 respondToApprovalApiV1ApprovalsApprovalIdRespondPost,
 respondToQuestionApiV1QuestionsQuestionIdRespondPost,
 listConversationMarkersApiV1ConversationsConversationIdMarkersGet,
 dismissConversationAttentionApiV1ConversationsConversationIdAttentionDismissPost,
 resolveConversationMarkerApiV1ConversationsConversationIdMarkersMarkerIdResolvePost,
 listBackgroundSubAgentTasksApiV1BatchesSubAgentTasksGet,
 type AttachmentResponse, type AttachmentDetailMetadata, getUniversalAttachmentPolicyApiV1AttachmentsPolicyGet,
 uploadAttachmentApiV1AgentsAgentIdAttachmentsPost, uploadUniversalAttachmentApiV1AttachmentsPost,
 getAttachmentDetailsApiV1AgentsAgentIdAttachmentsFileIdGet,getUniversalAttachmentDetailsApiV1AttachmentsFileIdGet,
 downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet,
 createClient, getSettingsApiV1SettingsGet, updateConversationApiV1ConversationsConversationIdPatch,
 deleteConversationApiV1ConversationsConversationIdDelete, deleteConversationMessagesFromPartApiV1ConversationsConversationIdPartsPartIdDelete,
 type RunCancellationResponse, cancelConversationRunApiV1RunsRunIdCancelPost,
 createConversationApiV1ConversationsPost,getConversationApiV1ConversationsConversationIdGet,
 getConversationTimelineApiV1ConversationsConversationIdTimelineGet, listAllConversationsApiV1ConversationsGet, listConversationRunsApiV1ConversationsConversationIdRunsGet,
 streamConversationUpdatesApiV1ConversationsConversationIdStreamGet,
 streamChatWithAgentApiV1AgentsAgentIdChatPost,
 streamConversationChangesApiV1ConversationsConversationIdChangesStreamGet,
 cancelBackgroundTaskApiV1CancelBackgroundTaskTaskIdPost,
} from '@es-agentflow/sdk';
import {reasoningChoice,reasoningFromChoice} from "./agents/reasoning.js";
import {normalizeChatStreamFrame} from './chat-wire/stream-state.js';
import {sessionContextBody, validateContextRefs, validateResponseVariants, validateRunStringList} from './chat-wire/turn-input.js';
import {parseMessage,parseConversationRun,type ConversationInfo,type ConversationMarker,type Message,type ModelInfo} from './chat-wire/conversation-data.js';
import {parseArtifact,parseConversationGoalOverview,parseModelInfo,parseConversationDiagnostics,parseConversationMarker,parseConversationMarkerListResponse,parseConversationCreateResponse,parseConversationInfo,parseConversationMetadata,parseConversationListResponse,parseConversationRunPage,parseConversationTimeline,REASONING_EFFORTS,type ConversationRun,type ReasoningConfig} from './chat-wire/conversation-data.js';
import { stampReportChartImages } from '@es-agentflow/acorn-ui-elements';
import type { PlanOperation, TablerIconName } from '@es-agentflow/acorn-ui-elements';
import type { ChatMediaAdapter } from './chat-native-artifact.js';
import {parseEvent,type Event as ChatEvent} from './chat-wire/chat-events.js';
import {isTenantAdminScope,tokenGrants} from './agents/grant.js';
import type {ChatInfoAccess} from './chat-conversation-info.js';
import {scopeSelectionHeaders} from './scoped-sdk.js';
import {validateContext,type WorkspaceContext} from './workspace-scope.js';
import {chatResponseId,pendingComparisonId,ChatSessionChangedError,ChatSendRejectedError,ChatTurnInFlightError,type EmailAttachmentEdit,type ChatAgentChoice,type ChatMentionChoice,type ChatMentionTarget,type ChatEntry,type ChatMessageAttachment,type ChatTurnItem,type ChatRepository,type ChatSnapshot,type ChatSummary,type ChatArtifact,type ChatArtifactRef,type SavedChatReply} from './live-chat.js';
import {chatArtifactDefaultTitle,liveChatPresentation,projectChatTurnContent} from './chat-artifact-presentation.js';
import {projectQuestionSetDraft,questionSetLinkKey,questionSetPrompt,questionSetRequest} from './chat-question-set.js';
import {EvaluationQuestionSetError} from './evaluations/contracts.js';
import {chatRefinementPhase,type ChatRefinementPhase} from './chat-work-status.js';
import { chatDefaultAgentId, chatObject, chatShowsReasoning, scopedChatDefaultAgentId } from './chat-configuration.js';
import {interactionEvent,retireInteraction} from './chat-interactions.js';
import {artifactFailure,planProgress,artifactRecord,artifactText,isChatDatasetKind,isInlineChatMedia,nativeChatArtifactTypes,podcastAsset,positiveInteger,readArtifactPlan,savedArtifactFile} from './chat-artifact-data.js';
import {listChatSavedCsv} from './sdk-chat-saved-csv.js';
import {readChatReference,resolveChatMentions} from './sdk-chat-references.js';
import {chatArtifactDownload,chatPodcastAsset} from './sdk-chat-artifact-reads.js';
import {checkpointFromTimeline,currentGoalCheckpoint,isChatCheckpoint} from './chat-checkpoints.js';
import {activeAttentionMarkers,chatAttentionKind,type ChatAttentionKind} from './chat-attention.js';
import {delegationExchange} from './chat-background-work.js';
import type {SessionAuthorityCache} from './session-authority-cache.js';

const json=(value:unknown)=>typeof value==='string'?value:JSON.stringify(value??null,null,2);
const promptChipIcons = {
 'label': 'tag',
 'label-3': 'tag',
 flag: 'flag',
 star_outline: 'star',
 person: 'user',
 group: 'users',
 contacts: 'address-book',
 event: 'calendar',
 calendar: 'calendar',
 clipboard_document_check: 'list-check',
 clock: 'clock',
 email: 'mail',
 bolt: 'bolt',
 filter: 'filter',
 'keyword-tag': 'tag',
 database: 'database',
 dashboard: 'dashboard',
 insights: 'bulb',
 kpi: 'chart-bar',
 book: 'book',
 chat: 'message',
} as const satisfies Record<string, TablerIconName>;
const record=(value:unknown):Record<string,unknown>=>value&&typeof value==='object'&&!Array.isArray(value)?value as Record<string,unknown>:{};
function planOperation(operation:PlanOperation):PlanStepOp {
 switch(operation.type){
  case 'add-step':return{operation:'add_step' as const,stepContent:operation.content};
  case 'update-step':return{operation:'update_step' as const,stepId:operation.stepId,stepContent:operation.content};
  case 'remove-step':return{operation:'remove_step' as const,stepId:operation.stepId};
  case 'move-step':return{operation:'move_step' as const,stepId:operation.stepId,newIndex:operation.index};
  case 'set-status': {const status=operation.status==='in-progress'?'in_progress':operation.status;if(status!=='pending'&&status!=='in_progress'&&status!=='completed')throw Error('Invalid plan step status.');return{operation:'set_status',stepId:operation.stepId,status};}
 }
}

const phaseMetadata=(value:Record<string,unknown>)=>value.trace_phase===true||[value.role,value.call_type,value.executable_type].includes('phase');
const hiddenMetadata=(value:Record<string,unknown>,display:Record<string,unknown>={})=>phaseMetadata(value)||value.show_in_timeline===false||record(value.display_config).show_in_timeline===false||display.show_in_timeline===false;
const entryStatus=(value:unknown):ChatEntry['status']=>['failed','error','failed_partial'].includes(String(value))?'failed':['cancelled','cancelled_partial'].includes(String(value))?'cancelled':['pending','running','in_progress','executing','queued','streaming'].includes(String(value))?'pending':'completed';
const string=(value:unknown)=>typeof value==='string'&&value?value:undefined;
const interrupted='The response could not be completed.';
function chatFailure(error:unknown){
 const failure=record(error);
 return failure.error_type==='DatabaseBusyError'
  ?{error:'Please try again in a moment.',canRetry:failure.retryable!==false}
  :{error:interrupted};
}

function catalogModelId(id:string) { return id as NonNullable<BaseAgentRequest['model']>; }
function supportsReasoningVisibility(model:ModelInfo):boolean{
 if(model.provider!=='openrouter')return false;
 const reasoning=model.capabilities.reasoning;
 if(!reasoning)return Boolean(model.supported_reasoning_efforts?.length);
 if(reasoning.state!=='supported'&&reasoning.state!=='mandatory')return false;
 const effortSupport=reasoning.effort_support;
 if(effortSupport!=='none'&&effortSupport!=='allowlist'&&effortSupport!=='all')return false;
 return reasoning.supports_enabled===true||reasoning.supports_disabled===true||reasoning.supports_max_tokens===true||
  effortSupport==='all'||(effortSupport==='allowlist'&&Array.isArray(reasoning.supported_efforts)&&
   reasoning.supported_efforts.some(effort=>typeof effort==='string'&&effort!=='none'));
}
function backgroundState(metadata:Record<string,unknown>,input:unknown,previous?:ChatEntry) {
 if(metadata.non_blocking!==true&&record(input).blocking!==false&&!previous?.background)return;
 return metadata.execution_status==='queued'||metadata.execution_status==null&&previous?.background==='queued'?'queued' as const:'running' as const;
}

function callStatus(content:Record<string,unknown>,metadata:Record<string,unknown>,failed=false):ChatEntry['status']{
 const statuses=[content.status,metadata.execution_status].map(entryStatus);
 if(content.cancelled===true||statuses.includes('cancelled')||metadata.terminal_outcome==='user_stopped')return 'cancelled';
 if(failed||content.success===false||metadata.success===false||statuses.includes('failed')||metadata.terminal_outcome==='execution_timeout')return 'failed';
 return entryStatus(content.status??metadata.execution_status);
}

function toolProgressOutcome(content:Record<string,unknown>,metadata:Record<string,unknown>):ChatEntry['status']|undefined{
 if(content.phase==='failed'||content.phase==='error')return callStatus(content,metadata,true);
 if(content.phase==='cancelled')return 'cancelled';
 if(content.phase==='completed')return callStatus(content,metadata);
}

function callResult(content:unknown):unknown{
 const payload=record(content);
 if(Object.hasOwn(payload,'result'))return payload.result;
 if(Array.isArray(content)){
  const first=record(content[0]);
  return content.length===1&&Object.hasOwn(first,'result')?first.result:content;
 }
 if(typeof content==='string'||typeof content==='number'||typeof content==='boolean')return content;
 const fields=Object.keys(payload);
 if(fields.length&&!['role','success','cancelled','duration','error_type','error_message'].some(field=>Object.hasOwn(payload,field)))return content;
}

function callKind(event:Record<string,unknown>,metadata:Record<string,unknown>,content:Record<string,unknown>):'agent'|'tool'|undefined{
 const role=[event.call_type,content.role,metadata.role].find(value=>typeof value==='string'&&value);
 if(['sub_agent','sub-agent','subagent','agent'].includes(String(role)))return 'agent';
 if(['tool','sub_tool'].includes(String(role)))return 'tool';
}

function agentIdentity(event:Record<string,unknown>,metadata:Record<string,unknown>){
 const agentId=string(metadata.agent_id);
 const agentKey=string(event.call_name);
 const agentIcon=string(record(event.display_config).icon)??string(metadata.icon);
 return {...(agentId&&{agentId}),...(agentKey&&{agentKey}),...(agentIcon&&{agentIcon})};
}

function callTitle(event:Record<string,unknown>,metadata:Record<string,unknown>):string|undefined{
 return string(record(event.display_config).title)??string(record(metadata.display_config).title)??string(metadata.display_name)??string(event.call_name);
}

function startExpanded(event:Record<string,unknown>,metadata:Record<string,unknown>):boolean{
 return record(event.display_config).start_expanded===true||record(metadata.display_config).start_expanded===true;
}

function isCallProgress(metadata:Record<string,unknown>,content:Record<string,unknown>):boolean{
 return metadata.content_type==='progress'||metadata.content_type==='tool_progress'||content.type==='tool_progress';
}

type TimelineChatEntry=ChatEntry&{progressSeq?:number};

function retainAgentProgress(entry:TimelineChatEntry,previous:TimelineChatEntry|undefined):TimelineChatEntry{
 if(!previous?.progress)return entry;
 if(!entry.progress||previous.progressSeq!==undefined&&entry.progressSeq!==undefined&&previous.progressSeq>entry.progressSeq){
  return {...entry,progress:previous.progress,progressSeq:previous.progressSeq};
 }
 return entry;
}

function retainInteraction(entry:TimelineChatEntry,previous:TimelineChatEntry):TimelineChatEntry{
 const saved=entry.interaction,live=previous.interaction;
 if(saved?.state!=='open'||!live)return entry;
 if(live.state!=='open')return {...entry,interaction:live,status:previous.status};
 if(saved.type==='approval'&&live.type==='approval'&&saved.review?.parameters===undefined&&live.review?.parameters!==undefined){
  return {...entry,interaction:{...saved,review:live.review}};
 }
 if(saved.type==='approval'&&live.type==='approval'&&saved.parameters===undefined&&live.parameters!==undefined){
  return {...entry,interaction:{...saved,parameters:live.parameters}};
 }
 return entry;
}

function appendText(timeline:ChatTurnItem[],text:string){
 if(!text)return;
 const previous=timeline.at(-1);
 if(previous?.kind==='text')previous.text+=text;
 else timeline.push({kind:'text',text});
}

function appendReasoning(timeline:ChatTurnItem[],text:string,metadata:Record<string,unknown>,sequence:unknown){
 if(!text)return;
 const item=string(metadata.reasoning_item_id);
 const index=typeof metadata.reasoning_summary_index==='number'?metadata.reasoning_summary_index:null;
 const source=item||index!==null?JSON.stringify([item,index]):undefined;
 const previous=timeline.at(-1);
 if(previous?.kind==='reasoning'&&(!source||!previous.source||previous.source===source)){
  previous.text+=text;
  previous.source??=source;
 }else {
  const id=typeof sequence==='number'?'seq:'+sequence:'position:'+timeline.length;
  timeline.push({kind:'reasoning',id,text,source});
 }
}

function visibleReasoning(event:Record<string,unknown>,metadata:Record<string,unknown>,root:boolean){
 const display=record(event.display_config);
 const childTimelineVisible=root||metadata.show_in_timeline!==false;
 return event.call_type!=='phase'&&!phaseMetadata(metadata)&&record(metadata.display_config).show_in_timeline!==false&&
  display.show_in_timeline!==false&&childTimelineVisible;
}

function finishAgentTimeline(timeline:ChatTurnItem[],result:string){
 const streamed=timeline.flatMap(item=>item.kind==='text'?[item.text]:[]).join('');
 if(result.startsWith(streamed))appendText(timeline,result.slice(streamed.length));
 else {
  const visible=liveChatPresentation(streamed);
  const final=liveChatPresentation(result);
  if(visible.anchors.length&&final.text.startsWith(visible.text)){
   appendText(timeline,final.text.slice(visible.text.length));
   return;
  }
  for(let index=timeline.length-1;index>=0;index--)if(timeline[index]!.kind==='text')timeline.splice(index,1);
  appendText(timeline,result);
 }
}

function appendFinalText(timeline:ChatTurnItem[],text:string){
 const streamed=timeline.flatMap(item=>item.kind==='text'?[item.text]:[]).join('');
 if(!streamed.trim())appendText(timeline,text);
 else if(text.startsWith(streamed))appendText(timeline,text.slice(streamed.length));
 else {
  const visible=liveChatPresentation(streamed).text;
  const final=liveChatPresentation(text).text;
  if(final.startsWith(visible))appendText(timeline,final.slice(visible.length));
 }
}

function mergeChatArtifacts(markers: readonly ChatArtifactRef[], details: readonly ChatArtifactRef[] = []) {
 const refs = new Map(markers.map(ref => [ref.id, ref]));
 for (const detail of details) {
  const candidate = refs.get(detail.id);
  const marker = candidate?.type === detail.type ? candidate : undefined;
  const state = marker?.state ?? detail.state;
  refs.set(detail.id, {
   ...detail, state, failureReason:marker?.failureReason ?? detail.failureReason, ...(marker?.displayMode && {displayMode:marker.displayMode}), ...(marker?.hasRenderablePayload && {hasRenderablePayload:true}),
   title: marker && detail.title === chatArtifactDefaultTitle(detail.type) ? marker.title : detail.title,
  });
 }
 return [...refs.values()];
}

function artifactResult(
 id: string, type: string, payload: Record<string, unknown>, conversationId: string, seq: number | null,
 previous?: ChatArtifactRef,
): ChatArtifactRef | undefined {
 const content = payload.content;
 if (!content || typeof content !== 'object' || Array.isArray(content)) return undefined;
 const state = record(payload.state);
 const failureReason = artifactFailure(state.stream_status);
 const hasStatus = Object.hasOwn(state, 'status_label');
 const keepProgress = !hasStatus || seq!==null&&(previous?.progressSeq??-1)>seq;
 return {
  displayMode: state.display_mode === 'inline' || state.display_mode === 'panel' ? state.display_mode : previous?.displayMode,
  id, type, failureReason,
  state: failureReason ? 'error' : state.stream_status === 'complete' ? 'ready' : 'partial',
  ...(type==='draft_plan' && {planProgress:planProgress(readArtifactPlan(content).steps)}),
  title: artifactText(record(payload.preview).title) ?? artifactText(record(content).title) ??
   artifactText(payload.title) ?? previous?.title ?? chatArtifactDefaultTitle(type),
  statusLabel: hasStatus ? artifactText(state.status_label) : previous?.statusLabel,
  progressLabel: keepProgress ? previous?.progressLabel ?? artifactText(payload.status) : undefined,
  progressSeq: keepProgress ? previous?.progressSeq : undefined,
  resultSeq: seq??undefined,
  update: { conversationId, seq, content, artifactState: { ...previous?.update?.artifactState, ...state } },
 };
}

type ArtifactStreamEvent = Extract<ChatEvent, { type: 'artifact_progress' | 'artifact_result_delta' }>;

function artifactStreamRef(event: ArtifactStreamEvent, conversationId: string, candidate?: ChatArtifactRef) {
 const { artifact_id: id, artifact_type: type } = event;
 if (!id || !type) return undefined;
 const previous = candidate?.id === id && candidate.type === type ? candidate : undefined;
 if (event.type === 'artifact_result_delta') {
  if (event.conversation_id !== conversationId ||
   previous?.resultSeq!==undefined&&(event.seq===null||event.seq<=previous.resultSeq)) return undefined;
  return artifactResult(id, type, event.content, conversationId, event.seq, previous);
 }
 if(event.conversation_id!==null&&event.conversation_id!==conversationId)return undefined;
 const lastSeq=Math.max(previous?.resultSeq??-1,previous?.progressSeq??-1);
 if(lastSeq>=0&&(event.seq===null||event.seq<=lastSeq))return undefined;
 return {
  ...previous, id, type, state: 'partial' as const,
  title: previous?.title ?? artifactText(event.content.title) ?? chatArtifactDefaultTitle(type),
  progressLabel: artifactText(event.content.status) ?? previous?.progressLabel,
  progressSeq: event.seq??undefined,
 };
}

function placeChatArtifacts(entry: ChatEntry, rawTimeline?: readonly ChatTurnItem[], source = entry.text) {
 const streaming = entry.status === 'pending';
 const response = liveChatPresentation(source, streaming);
 const projected = rawTimeline || response.anchors.length ? projectChatTurnContent(rawTimeline ?? [], response, streaming, source) : undefined;
 const body = projected?.timeline;
 const ordered = body && (entry.kind === 'assistant' || rawTimeline?.length || body.some(item => item.kind === 'artifact'));
 const artifacts = mergeChatArtifacts(projected?.artifacts ?? response.artifacts, entry.artifacts);
 return {
  text: response.text, ...(ordered && { timeline: body }), ...(artifacts.length && { artifacts }),
 };
}
function savedReply(value:ConversationInfo,runs:readonly ConversationRun[]=[]):SavedChatReply {
 const run=runs.length===1?runs[0]:undefined;
 const waiting=runs.length?runs.every(item=>item.status==='waiting_for_user'):value.latest_run_status==='waiting_for_user';
 const foreground=value.has_active_foreground_generation;
 const phase=waiting?'waiting':foreground===false?undefined:'working';
 return {phase,runId:run?.id,rootCallId:run?.root_call_id??undefined};
}
const retiredSessions=new WeakSet<object>();
function attachmentReceipt(file: AttachmentResponse | AttachmentDetailMetadata) {
  const raw = record(file);
  const id = file.file_id ?? raw.id;
  const name = file.original_name ?? raw.filename;
  const size = file.file_size ?? raw.size;
  if (typeof id !== 'string' || !id.trim() || typeof name !== 'string' || !name.trim() ||
      raw.id != null && raw.id !== id || raw.filename != null && raw.filename !== name ||
      typeof size !== 'number' || !Number.isSafeInteger(size) || size < 0) {
    throw new Error('Attachment identity is unavailable.');
  }
  return {id,name,size,status:file.processing_status??'ready',reason:file.processing_error??undefined};
}
function messageAttachments(value: unknown): ChatMessageAttachment[] {
 const files=new Map<string,ChatMessageAttachment>();
 if(!Array.isArray(value))return [];
 for(const item of value){
  const raw=record(item);
  const name=string(raw.original_name);
  const type=string(raw.content_type)??string(raw.file_type);
  const file=name?.trim()&&savedArtifactFile('saved_file',{file_id:raw.file_id,name,content_type:type?.includes('/')?type:undefined});
  if(file&&!files.has(file.id)){
   const size=raw.file_size;
   files.set(file.id,{id:file.id,name:file.name,mimeType:file.mime,sizeBytes:typeof size==='number'&&Number.isSafeInteger(size)&&size>=0?size:undefined});
  }
 }
 return [...files.values()];
}

function sharedChatActor(headers: Headers): string | null {
 const parts=headers.get('authorization')?.split(' ')[1]?.split('.');
 if(parts?.length!==3||!parts[1])return null;
 try {
  const base=parts[1].replaceAll('-','+').replaceAll('_','/');
  const bytes=Uint8Array.from(atob(base.padEnd(Math.ceil(base.length/4)*4,'=')),character=>character.charCodeAt(0));
  const {iss,sub,org_id}=record(JSON.parse(new TextDecoder().decode(bytes)));
  return typeof iss==='string'&&iss.trim()&&typeof sub==='string'&&sub.trim()?JSON.stringify([iss,sub,typeof org_id==='string'?org_id:null]):null;
 } catch { return null; }
}

class ExecutionPendingError extends Error {constructor(){super('The submitted response outcome is not yet confirmed.');}}
class ConversationTransportError extends Error {
 constructor(cause:unknown){super("Conversation transport failed.", {cause});}
}

class ConversationHttpError extends Error {
 readonly status_code: number;
 readonly body: unknown;
 readonly response: Response;
 readonly retryable?: boolean;
 readonly retry_after_seconds?: number;
 constructor(response: Response, body: unknown) {
  super('Conversation request failed.');
  this.response = response;
  this.status_code = response.status;
  const envelope = record(body), detail = record(envelope.detail);
  const retryable = detail.retryable ?? envelope.retryable;
  const delay = detail.retry_after_seconds ?? envelope.retry_after_seconds;
  if (typeof retryable === 'boolean') this.retryable = retryable;
  if (typeof delay === 'number' && Number.isFinite(delay) && delay >= 0) this.retry_after_seconds = delay;
  this.body = body;
 }
}

export function retireSdkChatSession(session:object){retiredSessions.add(session);}

export function chatHistory(messages:Message[],conversationId?:string):ChatEntry[]{
 if(conversationId&&messages.some(message=>message.conversation_id&&message.conversation_id!==conversationId))throw Error('Message conversation changed.');
 const hiddenCalls=new Set<string>(),children=new Map<string,Set<string>>();
 const metadata=(message:Message)=>({...message.extra_metadata,...message.display_metadata});
 const privatePart=(message:Message)=>['reasoning','system'].includes(message.role)||message.part_type?.includes('reasoning');
 for(const message of messages){if(message.call_id&&message.parent_call_id){const nested=children.get(message.parent_call_id)??new Set<string>();nested.add(message.call_id);children.set(message.parent_call_id,nested);}if(message.call_id&&!privatePart(message)&&(message.part_type==='phase'||hiddenMetadata(metadata(message)))&&(message.part_type==='phase'||phaseMetadata(metadata(message))||message.role==='tool'||message.parent_call_id&&message.parent_call_id!==message.call_id))hiddenCalls.add(message.call_id);}
 const queue=[...hiddenCalls];for(let index=0;index<queue.length;index++)for(const child of children.get(queue[index]!)??[])if(!hiddenCalls.has(child)){hiddenCalls.add(child);queue.push(child);}
 return messages.filter(message=>!privatePart(message)&&message.part_type!=='phase'&&!hiddenMetadata(metadata(message))&&!hiddenCalls.has(message.call_id??'')).map(message=>{
  const kind:ChatEntry['kind']=message.role==='user'?'user':message.role==='tool'||message.part_type==='tool_call'?'tool':message.parent_call_id&&message.parent_call_id!==message.call_id?'agent':'assistant';
  const streaming=entryStatus(message.status)==='pending';
  const projection=kind==='assistant'||kind==='agent'?liveChatPresentation(message.content,streaming):{text:message.content,artifacts:[],anchors:[],hidden:[]};
  const artifacts=new Map<string,ChatArtifactRef>(projection.artifacts.map(ref=>[ref.id,ref]));
  for(const ref of message.artifact_refs??[]){
   if(!ref.artifact_id||!ref.artifact_type)continue;
   const previous=artifacts.get(ref.artifact_id);
   const statusLabel=string(ref.status_label)??string(ref.display_config.status_label)??previous?.statusLabel;
   const stream=ref.display_config.stream_status;
   const failureReason=artifactFailure(stream)??previous?.failureReason;
   const progress=record(ref.display_config.plan_progress);
   const {completed,total}=progress;
   const title=ref.title==='Artifact' ? undefined : ref.title;
   artifacts.set(ref.artifact_id,{...previous,id:ref.artifact_id,type:ref.artifact_type,title:title||previous?.title||chatArtifactDefaultTitle(ref.artifact_type),
    ...Boolean(ref.display_config.action_state) && {actionState:record(ref.display_config.action_state)},
    ...(typeof completed==='number'&&typeof total==='number'&&total>0&&{planProgress:{completed,total}}),
    failureReason,state:failureReason?'error':stream==='in_progress'||stream==='executing'?'partial':previous?.state??(streaming?'partial':'ready'),
    ...(statusLabel&&{statusLabel})});
  }
  if(conversationId)for(const partial of message.display_metadata.artifact_partials??[]){
   const {artifact_id:id,artifact_type:type}=partial;
   if(!id||!type)continue;
   const previous=artifacts.get(id);
   const envelope:Record<string,unknown>={...partial,...record(partial.delta),content:partial.content};
   const seq=typeof envelope.seq==='number'?envelope.seq:null;
   const ref=artifactResult(id,type,envelope,conversationId,seq,previous?.type===type?previous:undefined);
   if(ref)artifacts.set(id,{...ref,state:streaming || ref.state==='error' ? ref.state : 'ready'});
  }
  const status=kind==='tool'?callStatus({status:message.status},metadata(message)):entryStatus(message.status);
  return{id:message.id,kind,text:projection.text||((kind==='tool'||kind==='agent')&&message.output_data!=null?json(message.output_data):''),status,name:message.tool_name??(kind==='agent'?'Called agent':undefined),parentId:message.parent_call_id??undefined,...(message.call_id?{callId:message.call_id}:{}),...(message.input_data!=null?{input:json(message.input_data)}:{}),...(artifacts.size?{artifacts:mergeChatArtifacts(projection.artifacts,[...artifacts.values()])}:{}),...(projection.anchors.length?{timeline:projectChatTurnContent([],projection,streaming).timeline}:{})};
 });
}

function configurationKind(message: Record<string, unknown>) {
 const metadata=record(message.metadata);
 if(!isChatCheckpoint(message)||metadata.trigger_type!=='chat_configuration_changed')return;
 const kind=metadata.chat_change_kind;
 if(kind==='root_agent'||kind==='model')return kind;
}

function rootAgentChange(message: Record<string, unknown>) {
 if(configurationKind(message)!=='root_agent')return;
 const metadata=record(message.metadata);
 const from=string(metadata.chat_change_from_id),to=string(metadata.chat_change_to_id);
 if(!from||!to)return;
 return {
  from:{id:from,name:string(metadata.chat_change_from)},
  to:{id:to,name:string(metadata.chat_change_to)},
 };
}

function chatReasoning(value: string|undefined): ReasoningConfig {
 const effort=REASONING_EFFORTS.find(candidate=>candidate===value);
 if(effort==='none')return {mode:'disabled'};
 return effort?{mode:'effort',effort}:{mode:'omitted'};
}

export function projectSavedConversationTimeline(
 messages:readonly Record<string,unknown>[],
 conversationId:string,
 showReasoning:boolean,
 run?:{message_id:string|null;root_call_id:string|null;status:string;done:boolean},
):TimelineChatEntry[]{
 if(messages.some(message=>message.conversation_id&&message.conversation_id!==conversationId))throw Error('Message conversation changed.');
 const normalized=messages.flatMap(message=>{
  if(isChatCheckpoint(message))return [];
  if(!Array.isArray(message.unifiedEvents)||message.role!=='assistant')return [parseMessage(message)];
  const metadata=record(message.metadata);
  const callId=string(metadata.root_call_id)??string(message.call_id);
  const rootEnd=message.unifiedEvents.map(record).find(event=>event.call_id===callId&&['end','error'].includes(String(event.type)));
  const ownsRun=run&&(run.root_call_id?run.root_call_id===callId
   :run.message_id!==null&&run.message_id===message.request_user_part_id);
  const terminalContent=record(rootEnd?.content);
  const cancelled=ownsRun&&run.status==='cancelled'||callStatus(terminalContent,record(rootEnd?.metadata))==='cancelled'
   ||record(terminalContent.result).cancelled===true||[metadata.status,message.status].some(value=>entryStatus(value)==='cancelled');
  const status=cancelled?'cancelled':metadata.is_error||rootEnd?.type==='error'?'failed'
   :ownsRun&&!run.done?'pending':string(metadata.status)??string(message.status)??'completed';
  return [parseMessage({...message,call_id:callId,status,display_metadata:{...metadata,...record(message.display_metadata)}})];
 });
 const savedMessages=new Map(normalized.map(message=>[message.id,message]));
 const changes=new Map(messages.flatMap(message=>{
  const change=rootAgentChange(message);
  return change?[[message.id,change] as const]:[];
 }));
 let agent=changes.values().next().value?.from;
 let previousUserId:string|undefined;
 const entries=new Map(chatHistory(normalized,conversationId).map(entry=>[entry.id,entry]));
 const eventsById=new Set<string>();
 let lastChange:Record<string,unknown>|undefined;
 let continuation=false;
 return messages.flatMap((message):TimelineChatEntry[]=>{
  if(isChatCheckpoint(message)){
   const checkpoint=checkpointFromTimeline(message,conversationId);
   if(!checkpoint||eventsById.has(checkpoint.id))return [];
   eventsById.add(checkpoint.id);
   const change=changes.get(checkpoint.id);
   if(change){
    agent=change.to;
    lastChange=undefined;
   }
   if(configurationKind(message)==='model'){
    const metadata=record(message.metadata);

    const prior=lastChange;
    if(continuation&&prior&&['chat_change_from_id','chat_change_to_id','chat_change_reasoning_effort_from','chat_change_reasoning_effort_to']
      .every(key=>typeof metadata[key]==='string'&&metadata[key]===prior[key]))return [];
    lastChange=metadata;
    continuation=false;
   }
   return [checkpoint];
  }
  let entry=typeof message.id==='string'?entries.get(message.id):undefined;
  if(!entry)return [];
  if(entry.kind==='user')previousUserId=entry.id;
  const originatingUser=savedMessages.get(string(message.request_user_part_id)??previousUserId??'');
  const generatedSet=entry.kind==='assistant'&&originatingUser?.role==='user'&&questionSetRequest(originatingUser.content??'');
  if(entry.kind==='user'||entry.kind==='assistant'){
   const timestamp=savedMessages.get(entry.id)?.timestamp;
   const feedback=message.feedback==='thumbs_up'||message.feedback==='thumbs_down'?message.feedback:null;
   const retry=record(message.retry_context);
   const attachments=Array.isArray(retry.attachment_ids)?retry.attachment_ids
    :Array.isArray(message.attachments)?message.attachments.map(item=>record(item).file_id):[];
   const files=entry.kind==='user'?messageAttachments(message.attachments):[];
   const mentions=Array.isArray(retry.context_refs)?retry.context_refs.flatMap(item=>{
    const {ref_system,ref_type,ref_id,label}=record(item);
    return typeof ref_system==='string'&&typeof ref_type==='string'&&typeof ref_id==='string'
     ?[{ref_system,ref_type,ref_id,label:typeof label==='string'?label:ref_id}]:[];
   }):[];
   entry={...entry,...(files.length?{attachments:files}:{}),savedMessage:{
    timestamp:timestamp&&Number.isFinite(timestamp.getTime())?timestamp.toISOString():undefined,
    requestUserId:string(message.request_user_part_id),
    triggerSeedPartId:string(record(message.metadata).trigger_seed_part_id),
    feedback,
    feedbackAvailable:message.feedback_enabled!==false,
    replayText:typeof retry.message==='string'?retry.message:undefined,
    replayModel:string(retry.model),
    attachmentIds:[...new Set(attachments.filter((id):id is string=>typeof id==='string'&&Boolean(id)))],
    knowledgeBases:Array.isArray(retry.knowledge_bases)?retry.knowledge_bases.filter((id):id is string=>typeof id==='string'&&Boolean(id)):undefined,
    mentions,
   }};
  }
  if(entry.kind==='assistant'){
   const metadata=record(message?.metadata);
   const model=string(metadata.requested_model)??string(metadata.model);
   const groupId=string(metadata.compare_group_id), index=metadata.variant_index;
   const agentId=string(metadata.agent_id)??agent?.id;
   entry={...entry,callId:string(metadata.root_call_id)??entry.callId,
    ...(agentId&&{agentId}),...(agent&&agent.id===agentId&&{name:agent.name??entry.name}),
    ...(groupId&&typeof index==='number'&&Number.isInteger(index)&&index>=0?{
     comparison:{groupId,index,temperature:typeof metadata.temperature==='number'?metadata.temperature:undefined},
    }:{}),
    ...(model?{model:{id:model,reasoningEffort:metadata.reasoning?reasoningChoice(metadata.reasoning):string(metadata.reasoning_effort)}}:{})};
  }
  if(entry.kind==='assistant'&&!entry.comparison){
   continuation=Boolean(entry.savedMessage?.triggerSeedPartId);
   if(!continuation&&lastChange&&entry.model&&(entry.model.id!==lastChange.chat_change_to_id||
     (entry.model.reasoningEffort||'default')!==lastChange.chat_change_reasoning_effort_to))lastChange=undefined;
  }
  const events=message.unifiedEvents;
  if(entry.kind!=='assistant'||!entry.callId||!Array.isArray(events)||!events.length)return [generatedSet?projectQuestionSetDraft(entry):entry];
  const timeline:ChatTurnItem[]=[],calls=new Map<string,TimelineChatEntry>(),interactions=new Map<string,ChatEntry>(),hidden=new Set<string>();
  const agentTimelines=new Map<string,ChatTurnItem[]>(),hiddenAgentAliases=new Map<string,string>();
  const artifactUpdates=new Map<string,ChatArtifactRef>();
  const savedArtifactTitles=new Set(savedMessages.get(entry.id)?.artifact_refs?.filter(ref=>ref.title).map(ref=>ref.artifact_id));
  const withArtifactDetails=(turn:TimelineChatEntry):TimelineChatEntry=>{
   if(!turn.artifacts?.length||!artifactUpdates.size)return turn;
   return {...turn,artifacts:turn.artifacts.map(ref=>{
    const observed=artifactUpdates.get(ref.id);
    if(!observed||observed.type!==ref.type)return ref;
    const useResult=Boolean(observed.update)&&(ref.resultSeq===undefined||(observed.resultSeq??-1)>=ref.resultSeq);
    const newerResult=ref.resultSeq!==undefined&&(observed.resultSeq??-1)>ref.resultSeq;
    const useProgress=useResult||(observed.progressSeq??-1)>Math.max(ref.resultSeq??-1,ref.progressSeq??-1);
    const useTitle=useResult&&observed.title!==chatArtifactDefaultTitle(ref.type)&&
     (turn.status==='pending'||newerResult||!savedArtifactTitles.has(ref.id));
    const hasLabel=useResult&&Object.hasOwn(observed.update?.artifactState??{},'status_label');
    return {...ref,
     ...(useTitle&&{title:observed.title}),
     ...(hasLabel&&(turn.status==='pending'||newerResult||observed.statusLabel===undefined||ref.statusLabel===undefined)&&{statusLabel:observed.statusLabel}),
     ...(useProgress&&{progressLabel:observed.progressLabel,progressSeq:observed.progressSeq}),
     ...(useResult&&{resultSeq:observed.resultSeq,update:turn.status==='pending'?observed.update:undefined}),
    };
   })};
  };
  let refinement:ChatRefinementPhase|undefined;
  for(const raw of events){
   const event=record(raw),metadata=record(event.metadata),content=record(event.content);
   const callId=string(event.call_id),parentId=string(event.parent_call_id);
   if(typeof event.type==='string'&&/^(approval|question)_/.test(event.type)){
    if(event.root_call_id&&event.root_call_id!==entry.callId)continue;
    const prompt=interactionEvent(parseEvent(event),entry.id,id=>interactions.get(id),callId?calls.get(callId)?.input:undefined);
    if(prompt){if(!interactions.has(prompt.id))timeline.push({kind:'interaction',id:prompt.id});interactions.set(prompt.id,prompt);}
    continue;
   }
   if(isChatCheckpoint(event)){
    const checkpoint=checkpointFromTimeline(event,conversationId);
    if(checkpoint&&callId===entry.callId&&!hiddenMetadata(metadata,record(event.display_config))&&!eventsById.has(checkpoint.id)){
     eventsById.add(checkpoint.id);
     timeline.push({kind:'checkpoint',entry:checkpoint});
    }
    continue;
   }
   if(!callId)continue;
   if(callId===entry.callId&&event.type==='start')entry={...agentIdentity(event,metadata),...entry};
   if(metadata.content_type==='reasoning'||event.content_type==='reasoning'){
    const root=callId===entry.callId;
    const thought=root?timeline:agentTimelines.get(callId);
    if(showReasoning&&thought&&event.type==='delta'&&typeof event.content==='string'&&
      !hidden.has(callId)&&(!parentId||!hidden.has(parentId))&&visibleReasoning(event,metadata,root)){
     appendReasoning(thought,event.content,metadata,event.seq);
    }
    continue;
   }
   const hiddenEvent=hiddenMetadata(metadata,record(event.display_config))||event.call_type==='phase';
   const deltaType=event.type==='delta'?(content.type??metadata.content_type):event.type;
   if(deltaType==='artifact_progress'||deltaType==='artifact_result_delta'){
    if(!hiddenEvent&&!hidden.has(callId)&&(!parentId||!hidden.has(parentId))){
     const parsed=parseEvent(event);
     if((parsed.type==='artifact_progress'||parsed.type==='artifact_result_delta')&&parsed.artifact_id){
      const ref=artifactStreamRef(parsed,conversationId,artifactUpdates.get(parsed.artifact_id));
      if(ref)artifactUpdates.set(ref.id,ref);
     }
    }
    continue;
   }
   const exchangeOwner=calls.get(hiddenAgentAliases.get(callId)??callId);
   if(!hiddenEvent&&exchangeOwner?.kind==='agent'){
    const body=agentTimelines.get(exchangeOwner.id)!;
    const exchange=delegationExchange(event,metadata,exchangeOwner,body.length);
    if(exchange){body.push(exchange);continue;}
   }
   if(callId===entry.callId){
    if(event.type==='refinement')refinement=chatRefinementPhase(content);
    if(event.type==='delta'&&typeof event.content==='string'&&!hiddenEvent){
     refinement=undefined;
     appendText(timeline,event.content);
    }
    continue;
   }
   const previous=calls.get(callId);
   const progress=isCallProgress(metadata,content);
   const progressSeq=progress&&typeof event.seq==='number'?event.seq:previous?.progressSeq;
   const phase=event.call_type==='phase'||phaseMetadata(metadata);
   if(hiddenEvent||parentId&&hidden.has(parentId)){
    const owner=parentId&&calls.get(parentId);
    if(!phase&&event.type==='start'&&owner&&owner.kind==='agent'&&callKind(event,metadata,content)==='agent'&&callTitle(event,metadata)===owner.name){
     hiddenAgentAliases.set(callId,owner.id);
    }
    if(!phase&&progress&&previous?.kind==='agent'&&previous.status==='pending')calls.set(callId,{...previous,progress:content,progressSeq});
    if(!previous)hidden.add(callId);
    continue;
   }
   if(hidden.has(callId)||!parentId)continue;
   const kind=callKind(event,metadata,content)??previous?.kind??(progress?'tool':undefined);
   if(!kind||!['start','end','error','delta'].includes(String(event.type)))continue;
   if(!previous)(parentId===entry.callId?timeline:agentTimelines.get(parentId))?.push({kind:'call',callId});
   const terminal=event.type==='end'||event.type==='error';
   const progressOutcome=kind==='tool'&&progress?toolProgressOutcome(content,metadata):undefined;
   const status=terminal||metadata.execution_status!=null
    ? callStatus(content,metadata,event.type==='error')
    :progressOutcome??previous?.status??'pending';
   const name=previous?.name??callTitle(event,metadata)??(kind==='tool'?'Tool':'Called agent');
   const result=terminal?callResult(event.content):undefined;
   if(kind==='agent'){
    const body=agentTimelines.get(callId)??[];
    agentTimelines.set(callId,body);
    if(event.type==='delta'&&typeof event.content==='string')appendText(body,event.content);
    if(terminal&&result!=null)finishAgentTimeline(body,json(result));
   }
   calls.set(callId,{...previous,id:callId,kind,parentId,name,status,
    ...(kind==='agent'?{...agentIdentity(event,metadata),background:backgroundState(metadata,content.input,previous),rootCallId:entry.callId}:{}),

    input:event.type==='start'&&content.input!=null?json(content.input):previous?.input,
    text:terminal?result!=null?json(result):previous?.text??''
      :kind==='agent'&&event.type==='delta'&&typeof event.content==='string'?(previous?.text??'')+event.content:previous?.text??'',
    startExpanded:kind==='agent'?(previous?.startExpanded||startExpanded(event,metadata)):undefined,
    progress:status!=='pending'?undefined:progress?content:previous?.progress,
    progressSeq:status==='pending'?progressSeq:undefined,
    partial:terminal?undefined:event.type==='delta'&&metadata.live_output===true&&!progress?content:previous?.partial,
   });
  }
  const source=savedMessages.get(entry.id)?.content??entry.text;
  if(entry.status!=='pending'&&source&&timeline.some(item=>item.kind==='reasoning')&&
    timeline.every(item=>item.kind==='text'||item.kind==='reasoning'))finishAgentTimeline(timeline,source);
  const prompts=[...interactions.values()];
  const callEntries=[...calls.values()].map(call=>{
   return call.kind==='agent'?withArtifactDetails({...call,...placeChatArtifacts(call,agentTimelines.get(call.id))}):call;
  });
  const response=withArtifactDetails({...entry,...placeChatArtifacts(entry,timeline,source),refinement:entry.status==='pending'?refinement:undefined,...(entry.status==='failed'&&chatFailure(message.metadata))});
  return [generatedSet?projectQuestionSetDraft(response):response,...callEntries,...(entry.status==='cancelled'?prompts.map(retireInteraction):prompts)];
 });
}
export function projectExperimentTimeline(message: Record<string, unknown>, conversationId: string, showReasoning = false): ChatEntry[] {
 return projectSavedConversationTimeline([message], conversationId, showReasoning);
}

type CoreClient=ReturnType<typeof createClient>;

export interface AgentFlowConversationClient {
 endpoint: string;
 auth: {headers(): Promise<Record<string,string>>};
 transport: {extra_headers: Record<string,string>;timeout:number};
}

type AgentGraphic = Pick<AgentSummary,'icon'|'icon_display'|'icon_url'|'icon_color'>;
type ResolveAgentIcon = (graphic:AgentGraphic,signal:AbortSignal,refresh:()=>void)=>IconSource|undefined;

export function createSdkChatRepository(options:{responseFormat?:BaseAgentRequest['response_format'];resolveAgentIcon?:ResolveAgentIcon;client:AgentFlowConversationClient;session:object;localDevelopment?:boolean;context?:WorkspaceContext;fetch?:typeof fetch;retryHistory?:boolean;fallbackAgentId?:string;verifiedTenantRole?:'admin'|'member';canTestInAgentLab?:boolean;authorityCache?:SessionAuthorityCache}):ChatRepository{
 const localUrl=new URL(options.client.endpoint);
 const localDevelopment=options.localDevelopment===true&&localUrl.protocol==='http:'&&['localhost','127.0.0.1','[::1]'].includes(localUrl.hostname);
 const context=options.context && structuredClone({provider:options.context.provider,path:options.context.path??null});
 if(context?.path)context.path=validateContext(context.provider,context.path);
 const baseFetch=options.authorityCache?options.authorityCache.seedFetch(options.fetch??fetch):(options.fetch??fetch);
 const lifetime=new AbortController(),tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant');
 const graphics=new Map<string,AgentGraphic>();
 const agentNames=new Map<string,string|null>();
 const key=crypto.randomUUID(),agentsById=new Map<string,ChatAgentChoice>(),creating=new Map<string,string>(),pending=new Map<string,{messageId:string;queued:boolean}>();let identity:string|null=null,principal:string|null=null,retired=false;
 let chatRootIds=new Set<string>();
 let reasoningVisibilityModels=new Set<string>();
 const adminClients=new WeakSet<object>();
 const reasoningClients=new WeakMap<CoreClient,boolean>();
 const initialLoadWindowMs=5_000;
 type SettingsFlight={key:string;controller:AbortController;consumers:Set<symbol>;promise:Promise<unknown>;settled:boolean};
 let settingsFlight:SettingsFlight|null=null;
 let artifactTypesCache:Promise<Map<string,ArtifactTypeSummary>>|null=null;
 function artifactTypes(refresh=false){
  if(!refresh&&artifactTypesCache)return artifactTypesCache;

  const signal=lifetime.signal;
  const value=client(signal).then(async sdk=>{
   const {data}=await listArtifactTypesApiV1ArtifactTypesGet({client:sdk,signal,throwOnError:true,
    query:{include_unavailable:true,include_archived:true}});
   active(signal);
   return new Map(data.map(spec=>[spec.name,spec]));
  });
  artifactTypesCache=value;
  void value.catch(()=>{if(artifactTypesCache===value)artifactTypesCache=null;});
  return value;
 }
 const clearMetadataCaches=()=>{artifactTypesCache=null;graphics.clear();agentNames.clear();};
 const retire=()=>{retired=true;settingsFlight?.controller.abort();settingsFlight=null;clearMetadataCaches();lifetime.abort();};
 const pause=(signal:AbortSignal,ms=1000)=>new Promise<void>((resolve,reject)=>{const combined=AbortSignal.any([signal,lifetime.signal]);const abort=()=>{clearTimeout(timer);reject(combined.reason);};const timer=setTimeout(()=>{combined.removeEventListener('abort',abort);resolve();},ms);combined.addEventListener('abort',abort,{once:true});if(combined.aborted)abort();});
 function active(signal:AbortSignal){if(retired||retiredSessions.has(options.session)){clearMetadataCaches();throw new ChatSessionChangedError();}signal.throwIfAborted();}
 function headerSignature(fixed:Record<string,string>,extra:Record<string,string>){
  const normalize=(record:Record<string,string>)=>Object.entries(record).map(([k,v])=>[k.toLowerCase(),v] as const).sort(([a],[b])=>a.localeCompare(b));
  return JSON.stringify([normalize(fixed),normalize(extra)]);
 }
 function buildBoundClient(
  fixed:Record<string,string>,
  extra_headers:Record<string,string>,
  signal:AbortSignal,
  clientOptions:{allowCapabilityDenial?:boolean;retryHistory?:boolean;verified:boolean;isAdmin?:boolean;showReasoning?:boolean;onSettings?:(value:unknown)=>void},
 ){
  const {allowCapabilityDenial=false,retryHistory=false,verified,isAdmin=false,showReasoning=false,onSettings}=clientOptions;
  let hasFacts=verified;
  const capture:typeof fetch=async(input,init)=>{
   active(signal);
   const request={...init,signal:AbortSignal.any([signal,lifetime.signal,...(init?.signal?[init.signal]:[])])};
   const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);
   const method=(init?.method??'GET').toUpperCase();
   const path=url.pathname;
   let response:Response;
   try { response=await baseFetch(input,request); }
   catch(error) {
    active(signal);
    request.signal.throwIfAborted();
    if(method==='POST' && /\/agents?\/[^/]+\/chat$/.test(path)||method==='GET'&&path.endsWith('/stream'))throw new ConversationTransportError(error);
    throw error;
   }
   active(signal);
   if(retryHistory&&method==='GET'&&/\/api\/v1\/conversations\/[^/]+(?:\/timeline)?$/.test(path)&&
      [502,503,504].includes(response.status)&&!response.headers.has('retry-after')&&globalThis.navigator?.onLine!==false){
    const failure = new ConversationHttpError(response, await response.clone().json().catch(() => null));
    if (failure.retryable === false || failure.retry_after_seconds !== undefined) throw failure;
    await response.body?.cancel();
    active(signal);
    response=await baseFetch(input,request);
    active(signal);
   }
   if(response.status===400&&method==='GET'&&/\/api\/v1\/conversations\/[^/]+\/stream$/.test(path)){
    const recoveryHeaders=new Headers(init?.headers);
    if((url.searchParams.has('cursor')||recoveryHeaders.has('last-event-id'))&&
       record(await response.clone().json().catch(()=>null)).detail==='Invalid conversation stream cursor'){
     active(signal);
     url.searchParams.delete('cursor');
     recoveryHeaders.delete('last-event-id');
     response=await baseFetch(url,{...request,headers:recoveryHeaders});
     active(signal);
    }
   }
   const backgroundRead=method==='GET'&&(path.endsWith('/api/v1/batches/sub-agent-tasks')||
    /\/api\/v1\/conversations\/[^/]+\/changes\/stream$/.test(path));
   if(response.status===401||response.status===403&&(!hasFacts||!allowCapabilityDenial&&!backgroundRead)){retire();throw new ChatSessionChangedError();}
   if(method==='POST'&&[400,404,422,429].includes(response.status)&&(path.endsWith('/api/v1/conversations')||/\/api\/v1\/agents?\/[^/]+\/chat$/.test(path)))throw new ChatSendRejectedError();
   if(response.ok&&path.endsWith('/api/v1/settings')){const body=await response.clone().json();hasFacts=true;onSettings?.(body);}
   return response;
  };
  const unscopedHeaders=Object.fromEntries(Object.entries(extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));
  function core(scoped: boolean, streamConnection?: AbortController) {
   const headers = new Headers({...unscopedHeaders,...(scoped?scopeSelectionHeaders(context?.path??null):{})});
   for (const [name, value] of Object.entries(fixed)) headers.set(name, value);
   return createClient({
    baseUrl: options.client.endpoint, headers, throwOnError: true,
    fetch: async (input, init) => {
     const request = new Request(input, init);
     const timeoutMs = Math.ceil(options.client.transport.timeout * 1000);
     const timeout = streamConnection ? streamConnection.signal : AbortSignal.timeout(timeoutMs);
     const connectionTimer = streamConnection && setTimeout(() => streamConnection.abort(new Error('Stream connection timed out.')), timeoutMs);
     const headers = new Headers(request.headers);
     const multipart = headers.get('content-type')?.startsWith('multipart/form-data');
     const requestBody = multipart ? await request.formData() : request.body ? await request.text() : undefined;
     if (multipart) headers.delete('content-type');
     const response = await capture(request.url, {
      method: request.method, headers, signal: AbortSignal.any([request.signal, timeout]),
      body:requestBody,
     }).finally(() => clearTimeout(connectionTimer));
     if (!response.ok) throw new ConversationHttpError(response, await response.json().catch(() => null));
     if (!streamConnection || !response.body) return response;
     const reader = response.body.getReader();
     const checkSize = checkStreamFrameSize();
     const body = new ReadableStream<Uint8Array>({
      async pull(controller) {
       const idle = setTimeout(() => streamConnection.abort(new Error('Conversation stream timed out.')), 120_000);
       try {
        const chunk = await reader.read().catch(error => {
         active(signal);
         request.signal.throwIfAborted();
         throw new ConversationTransportError(error);
        });
        if (chunk.done) controller.close();
        else {
         try { checkSize(chunk.value); }
         catch (error) { await reader.cancel(error).catch(() => {}); throw error; }
         controller.enqueue(chunk.value);
        }
       } finally { clearTimeout(idle); }
      },
      cancel(reason) { streamConnection.abort(reason); return reader.cancel(reason); },
     });
     return new Response(body, {status:response.status,headers:response.headers});
    },
   });
  }
  const unscoped=core(false);
  const sdk=context?.path?core(true):unscoped;
  if(isAdmin)adminClients.add(sdk);
  reasoningClients.set(sdk,showReasoning);
  return{sdk,unscoped,core};
 }
 function readSettings(fixed:Record<string,string>,extra_headers:Record<string,string>,flightKey:string,signal:AbortSignal){
  let flight=settingsFlight&&settingsFlight.key===flightKey&&!settingsFlight.settled&&!settingsFlight.controller.signal.aborted?settingsFlight:null;
  if(!flight){
   const controller=new AbortController();
   const created:SettingsFlight={key:flightKey,controller,consumers:new Set(),promise:null!,settled:false};
   created.promise=(async()=>{
    let facts:unknown;
    const {core}=buildBoundClient(fixed,extra_headers,controller.signal,{verified:false,onSettings:value=>{facts=value;}});
    await getSettingsApiV1SettingsGet({client:core(false),signal:controller.signal});
    return facts;
   })().finally(()=>{
    created.settled=true;
    if(settingsFlight===created)settingsFlight=null;
   });
   void created.promise.catch(()=>{});
   settingsFlight=created;
   flight=created;
  }
  const current=flight,consumer=Symbol();
  current.consumers.add(consumer);
  return new Promise<unknown>((resolve,reject)=>{
   function cleanup(){
    signal.removeEventListener('abort',onAbort);
    current.consumers.delete(consumer);
    if(!current.settled&&current.consumers.size===0)current.controller.abort();
   }
   function onAbort(){cleanup();reject(signal.reason??new DOMException('Aborted','AbortError'));}
   signal.addEventListener('abort',onAbort,{once:true});
   current.promise.then(value=>{cleanup();try{active(signal);resolve(value);}catch(error){reject(error);}},reason=>{cleanup();try{active(signal);}catch(error){reject(error);return;}reject(reason);});
  });
 }
 async function verifiedClient(signal:AbortSignal,{allowCapabilityDenial=false,retryHistory=false}:{allowCapabilityDenial?:boolean;retryHistory?:boolean}={}){
  active(signal);const headers=await options.client.auth.headers();active(signal);
  const authorization=new Headers(headers).get('authorization')??'';
  if(!localDevelopment&&!/^Bearer \S+$/i.test(authorization))throw new ChatSessionChangedError();
  const extra_headers={...options.client.transport.extra_headers};
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant)throw new ChatSessionChangedError();
  const fixed={...headers};
  const signature=headerSignature(fixed,extra_headers);
  const facts=await readSettings(fixed,extra_headers,signature,signal);
  active(signal);
  const response=chatObject(facts),selectedTenant=response?.tenant_name,user=response?.user_id;
  const personalActor=typeof user==='string'&&user.trim()?user:null;
  const actor=user===null?sharedChatActor(new Headers(headers)):personalActor;
  if(typeof selectedTenant!=='string'||!selectedTenant.trim()||tenant!==null&&selectedTenant!==tenant||!actor){retire();throw new ChatSessionChangedError();}
  const current=JSON.stringify([selectedTenant,user===null?'shared':'personal',actor]);
  if(identity!==null&&identity!==current){retire();throw new ChatSessionChangedError();}
  identity=current;principal=personalActor;
  const bearer=authorization.match(/^Bearer (\S+)$/i)?.[1];
  const role=options.verifiedTenantRole;
  const isAdmin=localDevelopment||(role===undefined?isTenantAdminScope(tokenGrants(bearer)):role==='admin'&&tenant===selectedTenant);
  const showReasoning=chatShowsReasoning(response?.settings);
  const {sdk,unscoped,core}=buildBoundClient(fixed,extra_headers,signal,{allowCapabilityDenial,retryHistory,verified:true,isAdmin,showReasoning});
  return {sdk,unscoped,core,settings:response?.settings,fixed,extra_headers,signature,verifiedAt:Date.now(),isAdmin,showReasoning};
 }
 async function client(signal:AbortSignal,options?:Parameters<typeof verifiedClient>[1]) {
  return (await verifiedClient(signal,options)).sdk;
 }
 async function* recoverConversation(
  id:string,signal:AbortSignal,core:ReturnType<typeof buildBoundClient>['core'],
  cursor:string|null=null,baseDelay=500,
 ){
  const recovery = new ConversationRecovery(id);
  let attempt=0;
  for(;;){
   active(signal);
   const connection=new AbortController();
   try{
    const {stream}=await streamConversationUpdatesApiV1ConversationsConversationIdStreamGet({
     client:core(true,connection),signal:AbortSignal.any([signal,lifetime.signal,connection.signal]),
     path:{conversation_id:id},query:cursor?{cursor}:{},headers:{Accept:'text/event-stream'},
     sseMaxRetryAttempts:1,
    });
    for await(const event of stream){
     active(signal);
     const result=recovery.apply(event);
     if(!result)continue;
     if(event.event_id!==cursor)attempt=0;
     cursor=event.event_id;
     const {snapshot,complete}=result;
     yield {
      source:'conversation' as const,conversation_id:id,terminal:complete,
      state:{
       conversation:parseConversationMetadata(snapshot.conversation),
       messages:snapshot.messages.map(parseMessage),runs:snapshot.runs.map(parseConversationRun),
       markers:snapshot.markers.map(parseConversationMarker),active_run_ids:snapshot.active_run_ids,
       is_active:snapshot.is_active,
      },
     };
     if(complete)return;
    }
   }catch(error){
    if(attempt>=3||!(error instanceof ConversationTransportError ||
      error instanceof ConversationHttpError && error.retryable!==false && [408,429,500,502,503,504].includes(error.status_code)))throw error;
   }finally{connection.abort();}
   active(signal);
   if(attempt>=3)throw new StreamProtocolError('Conversation stream ended before completion.');
   await pause(signal,Math.min(30000,baseDelay*2**attempt++));
  }
 }
 async function readConversation(sdk:CoreClient,id:string,signal:AbortSignal){
  const {data}=await getConversationApiV1ConversationsConversationIdGet({client:sdk,signal,path:{conversation_id:id},throwOnError:true});
  const conversation=parseConversationInfo(parseConversationMetadata(data));
  if(!conversation.agent_id)throw Error('Saved conversation has no agent.');
  return conversation;
 }
 async function savedPage(sdk:CoreClient,signal:AbortSignal,cursor?:string|null,title?:string,attention?:ChatAttentionKind){
  const {data}=await listAllConversationsApiV1ConversationsGet({client:sdk,signal,throwOnError:true,
   query:{title_query:title,attention_status:attention,scope:'visible',origin_type:'user_chat',limit:50,cursor:cursor??undefined}});
  return parseConversationListResponse(data);
 }
 async function readTimeline(sdk:CoreClient,id:string,signal:AbortSignal){
  const {data}=await getConversationTimelineApiV1ConversationsConversationIdTimelineGet({client:sdk,
   signal,throwOnError:true,path:{conversation_id:id},query:{scope:'visible'}});
  return parseConversationTimeline(data);
 }
 function ownsConversation(value: ConversationInfo) {
  return value.access_level === 'owner' ||
   value.access_level === null && principal !== null && value.owner_user_id === principal;
 }
 function summary(value: ConversationInfo, markers: readonly ConversationMarker[] = []): ChatSummary {
  const agentId = value.agent_id ?? '', agent = agentsById.get(agentId);
  const goalId=string(value.active_goal_id)??string(value.metadata.active_goal_id)??null;
  const attention=markers.find(marker=>marker.source_type==='goal'&&marker.source_id===goalId&&marker.state==='active');
  const goalCheckpoint=currentGoalCheckpoint(goalId,value.active_goal_status??value.metadata.active_goal_status,attention?.kind,value.updated_at);
  const active=value.has_active_generation||['queued','running','waiting_for_user'].includes(string(value.latest_run_status)??'');
  return {
   id: value.id, title: value.title || 'Untitled conversation', agentId, agentName: agent?.name ?? 'Agent',
   defaultModel: agent?.defaultModel,
   canSend: ownsConversation(value) || value.access_level === 'editor',
   canSwitchAgent: value.origin_type === null || value.origin_type === 'user_chat',
   active,foreground:value.latest_run_status==='waiting_for_user'||value.has_active_foreground_generation===true?true:
    value.has_active_foreground_generation===false?false:undefined,
   savedReply:active?savedReply(value):undefined,attentionStatus:chatAttentionKind(value.attention_status),goalCheckpoint,
  };
 }
 async function ownedArtifact(sdk:CoreClient,conversationId:string,id:string,signal:AbortSignal){
  const members=(await listConversationArtifactsApiV1ConversationsConversationIdArtifactsGet({client:sdk,signal,throwOnError:true,path:{conversation_id:conversationId}})).data;
  active(signal);
  if(!members.some(item=>item.id===id))throw Error('This artifact does not belong to the conversation.');
  const value=parseArtifact((await getArtifactApiV1ArtifactsArtifactIdGet({client:sdk,signal,throwOnError:true,path:{artifact_id:id}})).data);
  active(signal);
  if(value.id!==id||value.conversation_id!==null&&value.conversation_id!==conversationId)throw Error('Artifact conversation changed.');
  return value;
 }

 async function ensureArtifactWriter(sdk:CoreClient,conversationId:string,signal:AbortSignal){
  const conversation=summary(await readConversation(sdk,conversationId,signal));
  active(signal);
  if(conversation.id!==conversationId||!conversation.canSend||conversation.active)throw Error('This artifact is not available to edit.');
 }

 async function questionSetConversation(sdk:CoreClient,conversationId:string,artifactId:string,signal:AbortSignal){
  const timeline=await readTimeline(sdk,conversationId,signal);
  active(signal);
  if(timeline.conversation.id!==conversationId)throw Error('Conversation identity changed.');
  const entries=projectSavedConversationTimeline(timeline.messages,conversationId,false);
  if(!entries.some(entry=>entry.artifacts?.some(ref=>ref.id===artifactId&&ref.questionSetDraft))){
   throw new EvaluationQuestionSetError('missing');
  }
  return timeline.conversation;
 }

 function reportImages(conversationId: string, id: string): NonNullable<ChatArtifact['reportImages']> {
  return {
   async upload(image, index, signal) {
    const sdk = await client(signal, { allowCapabilityDenial: true });
    await ensureArtifactWriter(sdk, conversationId, signal);
    const {data:upload}=await uploadUniversalAttachmentApiV1AttachmentsPost({client:sdk,signal,throwOnError:true,
     body:{file:new File([image],`report-chart-${index+1}.png`,{type:image.type}),conversation_id:conversationId,source:'chart_png'}});

    active(signal);
    return attachmentReceipt(upload).id;
   },
   async persist(charts, signal) {
    const sdk = await client(signal, { allowCapabilityDenial: true });
    await ensureArtifactWriter(sdk, conversationId, signal);
    for (let attempt = 0; ; attempt++) {
     const artifact = await ownedArtifact(sdk, conversationId, id, signal);
     const markdown = artifact.content.content;
     if (artifact.artifact_type !== 'report' || typeof markdown !== 'string' || !artifact.updated_at) {
      throw Error('The saved report is no longer available to update.');
     }
     const content = stampReportChartImages(markdown, charts);
     if (content === markdown) return;
     try {
      const saved = parseArtifact((await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({client:sdk,signal,throwOnError:true,path:{artifact_id:id},body:{content:{...artifact.content,content},expectedUpdatedAt:artifact.updated_at}})).data);
      active(signal);
      if (saved.id !== id || saved.artifact_type !== 'report' || saved.conversation_id !== conversationId ||
          typeof saved.content.content !== 'string' || stampReportChartImages(saved.content.content, charts) !== saved.content.content) {
       throw Error('Couldn’t confirm the saved chart image.');
      }
      return;
     } catch (reason) {
      if (attempt > 0 || !(reason instanceof ConversationHttpError) || reason.status_code !== 409) throw reason;
     }
    }
   },
  };
 }

 function artifactMedia(conversationId:string,id:string,type:string,onWrite?:()=>void):ChatMediaAdapter{
  async function open(request:{context:{id:string};signal:AbortSignal}){
   if(request.context.id!==id)throw Error('Artifact selection changed.');
   const sdk=await client(request.signal,{allowCapabilityDenial:true});
   const artifact=await ownedArtifact(sdk,conversationId,id,request.signal);
   if(artifact.artifact_type!==type)throw Error('Artifact type changed.');
   return{sdk,artifact};
  }
  const adapter:ChatMediaAdapter={
   async notify(request){
    const {sdk,artifact}=await open(request);
    const action=request.event==='viewed'?'viewed':'downloaded';
    if(artifact.state[action]!==true){
     const saved=(await updateArtifactStateApiV1ArtifactsArtifactIdStatePatch({client:sdk,signal:request.signal,throwOnError:true,path:{artifact_id:id},body:{state:{[action]:true,[`${action}_at`]:new Date().toISOString()}}})).data;
     active(request.signal);
     if(saved.state[action]!==true)throw Error('Media activity could not be confirmed.');
    }
    onWrite?.();
   },
  };
  if(type==='html_canvas')return {
   ...adapter,
   async prepareCanvas({context,html,signal}){
    if(context.id!==id)throw Error('Artifact selection changed.');
    const sdk=await client(signal);
    const list=async()=> (await listConversationArtifactsApiV1ConversationsConversationIdArtifactsGet({
     client:sdk,signal,throwOnError:true,path:{conversation_id:conversationId},
    })).data;
    let members:ReturnType<typeof list>|undefined;
    return prepareCanvasFigures(html,signal,async ref=>{
     const row=(await (members??=list())).find(item=>item.id===ref && item.conversation_id===conversationId);
     if(!row)throw Error('A referenced artifact is unavailable in this conversation.');
     const artifact=parseArtifact(row);
     const data=artifactRecord(artifact.content),kind=artifact.artifact_type;
     return savedFigure(ref,kind,data,async()=>{
      const download=chatArtifactDownload(ref,kind,data,(_,read)=>read(sdk,artifact));
      if(!download)throw Error('Image unavailable.');
      return download(undefined,signal);
     });
    });
   }
  };
  if(type!=='podcast_episode')return adapter;
  return{
   ...adapter,
   resolveAsset:chatPodcastAsset(id,async (signal,read)=>{
    const {sdk,artifact}=await open({context:{id},signal});
    const value=await read(sdk,artifact);
    active(signal);
    return value;
   }),
   async listVoices(request){
    const {sdk}=await open(request);
    return (await listPodcastVoicesRouteApiV1ArtifactsPodcastEpisodeVoicesGet({client:sdk,signal:request.signal,throwOnError:true,})).data.voices;
   },
   async sampleVoice(request){
    const {sdk}=await open(request);
    const blob=(await previewPodcastVoiceRouteApiV1ArtifactsPodcastEpisodeVoicesVoiceIdPreviewGet({client:sdk,signal:request.signal,throwOnError:true,path:{voice_id:request.voiceId},parseAs:'blob'})).data;
    active(request.signal);
    if(!(blob instanceof Blob))throw Error('Voice preview did not return audio.');
    return blob.slice(0,blob.size,'audio/wav');
   },
   async regeneratePodcast(request){
    const {sdk}=await open(request);
    await ensureArtifactWriter(sdk,conversationId,request.signal);
    const [voiceAId,voiceBId]=request.voices;
    if(!voiceAId||!voiceBId||request.voices.length!==2)throw Error('Select both podcast voices.');
    const result=(await regeneratePodcastEpisodeAudioFromArtifactApiV1ArtifactsArtifactIdPodcastEpisodeRegeneratePost({client:sdk,signal:request.signal,throwOnError:true,path:{artifact_id:id},body:{voiceAId,voiceBId}})).data;
    active(request.signal);
    if(!result.success)throw Error('Couldn’t regenerate the episode.');
    onWrite?.();
    const current=await ownedArtifact(sdk,conversationId,id,request.signal);
    const content=artifactRecord(current.content);
    const asset=podcastAsset(content);
    if(current.artifact_type!==type||!asset||asset.id!==result.audio_file_id){
     throw Error('Couldn’t confirm the regenerated audio. Reopen the episode.');
    }
    return{asset,voices:[artifactText(content.voice_a_id)||voiceAId,artifactText(content.voice_b_id)||voiceBId]};
   },
  };
 }
 async function findRun(sdk:CoreClient,id:string,signal:AbortSignal,matches:(run:ConversationRun)=>boolean){
  let offset=0;
  for(;;){
   const {data}=await listConversationRunsApiV1ConversationsConversationIdRunsGet({client:sdk,signal,throwOnError:true,path:{conversation_id:id},query:{limit:100,offset}});
   const page=parseConversationRunPage(data);
   active(signal);
   const run=page.runs.find(item=>item.conversation_id===id&&matches(item));
   if(run)return run;
   offset+=page.runs.length;
   if(offset>=page.total||!page.runs.length)return;
  }
 }
 const requestRun=(sdk:CoreClient,id:string,messageId:string,signal:AbortSignal)=>
  findRun(sdk,id,signal,run=>run.message_id===messageId);
 function readInfoAccess(
  sdk:CoreClient,detail:ConversationInfo,messages:readonly Record<string,unknown>[],entries:readonly ChatEntry[],
 ):ChatInfoAccess|undefined{
  if(!adminClients.has(sdk))return;
  const owner=record(detail.owner);
  const ownerPrincipal=record(detail.owner_principal);const ownerName=ownerPrincipal.principal_id===detail.owner_user_id?string(ownerPrincipal.display_name):undefined;
  const infoAccess:ChatInfoAccess={
   ownerId:detail.owner_user_id,
   ownerName:ownerName??(owner.id===detail.owner_user_id?string(owner.name):undefined),
  };
  const settled=new Set(entries.filter(entry=>entry.kind==='assistant'&&entry.status!=='pending').map(entry=>entry.id));
  for(let index=messages.length-1;index>=0;index--){
   const message=messages[index]!;
   if(message.role!=='assistant'||typeof message.id!=='string'||!settled.has(message.id))continue;
   const percentage=record(message.metadata).context_usage_percentage;
   if(typeof percentage==='number'&&Number.isFinite(percentage)){
    infoAccess.contextUtilization=percentage;
    break;
   }
  }
  return infoAccess;
 }
 async function listBackground(sdk:CoreClient,id:string,signal:AbortSignal){
  const tasks=new Map<string,BackgroundSubAgentTask>();
  let offset=0;
  try{
   for(;;){
    const page=(await listBackgroundSubAgentTasksApiV1BatchesSubAgentTasksGet({client:sdk,signal,throwOnError:true,query:{conversation_id:id,offset,limit:100}})).data;
    active(signal);
    if(!Array.isArray(page.tasks)||page.offset!==offset||!Number.isSafeInteger(page.total)||page.total<0||
       !Number.isSafeInteger(page.limit)||page.limit<=0||typeof page.has_more!=='boolean'||
       page.tasks.some(task=>!task.task_id||task.kind!=='background_sub_agent'||!task.raw_status||!task.status||task.conversation_id!==id))throw Error('Background task conversation changed.');
    for(const task of page.tasks)tasks.set(task.task_id,task);
    if(!page.has_more)return [...tasks.values()];
    if(typeof page.next_offset!=='number'||!Number.isSafeInteger(page.next_offset)||page.next_offset<=offset)throw Error('Background task pagination did not advance.');
    offset=page.next_offset;
   }
  }catch{
   active(signal);
   return null;
  }
 }
 async function snapshot(sdk:CoreClient,id:string,signal:AbortSignal):Promise<ChatSnapshot>{
  let conversation;
  let timeline;
  if(!creating.has(id)){
   const pairController=new AbortController();
   const pairSignal=AbortSignal.any([signal,pairController.signal]);
   try{
    const retrievePromise=readConversation(sdk,id,pairSignal);
    const timelinePromise=readTimeline(sdk,id,pairSignal);
    void timelinePromise.catch(()=>{});
    conversation=await retrievePromise;
    active(signal);
    const detail=conversation;
    if(detail.id!==id&&detail.origin_id!==id){pairController.abort();throw Error('Conversation identity changed.');}
    if(detail.id===id){
     timeline=await timelinePromise;
    }else{
     pairController.abort();
     timeline=await readTimeline(sdk,detail.id,signal);
    }
   }catch(error){
    pairController.abort();
    throw error;
   }finally{
    pairController.abort();
   }
  }else{
   try{conversation=await readConversation(sdk,id,signal);}catch(error){
    if(!(error instanceof ConversationHttpError)||error.status_code!==404||!creating.has(id))throw error;

    let cursor:string|null=null;const matches:ConversationInfo[]=[];
    do{const page=await savedPage(sdk,signal,cursor);active(signal);matches.push(...page.conversations.filter(item=>item.origin_id===id&&item.origin_metadata?.surface==='standalone_chat'));cursor=page.has_more?page.next_cursor:null;}while(cursor);
    if(matches.length!==1)throw error;conversation=await readConversation(sdk,matches[0]!.id,signal);
   }
   const detail=conversation;
   active(signal);if(detail.id!==id&&detail.origin_id!==id)throw Error('Conversation identity changed.');
   timeline=await readTimeline(sdk,detail.id,signal);
  }
  const detail=conversation;
  active(signal);if(timeline.conversation.id!==detail.id)throw Error('Timeline conversation changed.');
  const value=summary(timeline.conversation,timeline.markers),request=pending.get(detail.id);
  const run=request?await requestRun(sdk,detail.id,request.messageId,signal):undefined;
  if(request){
   if(!run&&(!request.queued||value.active))throw new ExecutionPendingError();
   if(run&&!run.done)value.active=true;
   else if(pending.get(detail.id)===request)pending.delete(detail.id);
  }
  const unsentText=creating.get(id);if(unsentText&&!value.active)creating.delete(id);
  const entries=projectSavedConversationTimeline(timeline.messages,detail.id,reasoningClients.get(sdk)===true,run);
  const backgroundTasks=entries.some(entry=>entry.background)?await listBackground(sdk,detail.id,signal):[];
  return{conversation:value,entries,infoAccess:readInfoAccess(sdk,detail,timeline.messages,entries),
   backgroundTasks,attentionMarkers:activeAttentionMarkers(timeline.markers,detail.id),...(unsentText&&!value.active?{unsentText}:{})};
 }
 function withStoppedCheckpoint(saved:ChatSnapshot,run:ConversationRun,partial?:ChatEntry):ChatSnapshot{
  if(run.status!=='cancelled')return saved;
  if(partial?.callId&&partial.text.trim()){
   const match=saved.entries.find(entry=>entry.kind==='assistant'&&entry.callId===partial.callId&&
    entry.savedMessage?.requestUserId===run.message_id);
   const text=liveChatPresentation(partial.text,true).text;
   if(text.trim()&&match?.status==='cancelled'&&!match.text.trim()){
    const entries=saved.entries.map(entry=>entry===match?{
     ...entry,text,timeline:[...(entry.timeline??[]),{kind:'text' as const,text}],
    }:entry);
    saved={...saved,entries};
   }
  }
  const id='user_cancel_run_'+run.id;
  const message=saved.entries.findIndex(entry=>entry.kind==='user'&&entry.id===run.message_id);
  if(message<0||saved.entries.some(entry=>entry.id===id))return saved;
  const next=saved.entries.findIndex((entry,index)=>index>message&&entry.kind==='user');
  const end=next<0?saved.entries.length:next;
  const alreadyStopped=saved.entries.slice(message+1,end).some(entry=>
   entry.checkpoint?.type==='event'&&entry.checkpoint.trigger==='user_cancellation'&&entry.text==='Response stopped.');
  if(alreadyStopped)return saved;
  const checkpoint=checkpointFromTimeline({
   id,role:'event',content:'User cancelled conversation run',timestamp:Date.now(),
   metadata:{trigger_type:'user_cancellation'},
  },saved.conversation.id)!;
  return{...saved,entries:[...saved.entries.slice(0,end),checkpoint,...saved.entries.slice(end)]};
 }
 async function cancel(sdk:CoreClient,coreClient:ReturnType<typeof createClient>,id:string,signal:AbortSignal,target:()=>Promise<ConversationRun|undefined>,local?:{
  detach:()=>void;
  partial:()=>ChatEntry|undefined;
 }){
  const deadline=Date.now()+30000;
  let run:ConversationRun|undefined;
  for(;;){
   if(!run){
    run=await target();
    if(run)local?.detach();
   }
   if(run){
    let receipt:RunCancellationResponse|undefined;
    let requestError:unknown;
    try{receipt=(await cancelConversationRunApiV1RunsRunIdCancelPost({client:coreClient,signal,path:{run_id:run.id},throwOnError:true})).data;}catch(error){requestError=error;}
    active(signal);
    const runId=run.id;
    if(receipt&&(!receipt.success||receipt.run_id!==runId||
      receipt.conversation_id!=null&&receipt.conversation_id!==id||
      receipt.message_id!=null&&receipt.message_id!==run.message_id||
      receipt.root_call_id!=null&&run.root_call_id!==null&&receipt.root_call_id!==run.root_call_id)){
     throw Error('Cancellation receipt did not match the response.');
    }
    const current=await findRun(sdk,id,signal,item=>item.id===runId);
    const conflict=requestError instanceof ConversationHttpError&&requestError.status_code===409?requestError:undefined;
    const body=record(conflict?.body);
    const retained=record(body.cancellation_receipt);
    const hasRetainedReceipt=retained.protocol==='retained_run_v1';
    const rootCallId=run.root_call_id??current?.root_call_id??null;
    const retainedMatches=retained.run_id===runId&&retained.conversation_id===id&&retained.message_id===run.message_id&&
     (rootCallId===null||retained.root_call_id===rootCallId);
    if(hasRetainedReceipt&&!retainedMatches)throw Error('Cancellation receipt did not match the response.');
    const finishedStatus=current?.done&&(current.status==='completed'||current.status==='failed')?current.status:undefined;
    const finishedConflict=finishedStatus&&(
     body.detail===`Conversation run '${runId}' is already ${finishedStatus} and cannot be cancelled`||
     body.detail===`Conversation run '${runId}' finished as ${finishedStatus}`);
    const completionWon=conflict&&finishedConflict&&
     (!hasRetainedReceipt||retained.confirmed===true&&retained.status==='STOPPED');
    if(current?.done&&(receipt?.fully_cancelled||completionWon)){
     return withStoppedCheckpoint(await snapshot(sdk,id,signal),current,local?.partial());
    }
    const handlePending=conflict&&body.detail===`Conversation run '${runId}' does not have a cancellation handle yet`;
    const retainedPending=hasRetainedReceipt&&retained.status==='STOPPING';
    if(requestError&&!handlePending&&!retainedPending)throw requestError;
    if(receipt&&!receipt.fully_cancelled&&!receipt.retryable)throw Error('Cancellation was not confirmed.');
   }
   if(Date.now()>=deadline)throw Error('Cancellation is not yet confirmed.');
   await pause(signal);active(signal);
  }
 }
 return{key,retire,canTestInAgentLab:options.canTestInAgentLab,
  agentIcon:options.resolveAgentIcon ? (id,name,icon,refresh)=>{
   if(lifetime.signal.aborted)return;
   const key=id??(name&&agentNames.get(name));
   const graphic=key?graphics.get(key):undefined;
   const source=graphic?.icon||graphic?.icon_display||graphic?.icon_url
    ?graphic:icon?{icon,icon_display:null,icon_url:null,icon_color:null}:undefined;
   if(source)return options.resolveAgentIcon?.(source,lifetime.signal,refresh);
  }:undefined,
  async artifactTypes(){

   const specs=await artifactTypes(true);
   return new Map(Array.from(specs,([name,{display_mode,auto_open,default_status,in_progress_status,state_actions}])=>
    [name,{display_mode,auto_open,default_status,in_progress_status,stateActions:Object.keys(state_actions).filter(key=>key!=='viewed'&&key!=='downloaded').reverse()}]));
  },
  queueScope:()=>!retired&&!retiredSessions.has(options.session)&&identity?JSON.stringify([options.client.endpoint,identity]):null,

  async list(signal,cursor,listOptions){
   const {sdk,unscoped,settings,fixed,extra_headers,signature,verifiedAt,isAdmin,showReasoning}=await verifiedClient(signal);
   let preferred=chatDefaultAgentId(settings);
   const [effective,agents,page]=await Promise.all([
    context?.path?postEffectiveConfigApiV1AdminScopesEffectiveConfigPost({client:unscoped,signal,body:{provider_id:context.path.provider_id,path:context.path.path},throwOnError:true}).then(({data})=>data):Promise.resolve(null),
    listAgentsApiV1AgentsGet({client:sdk,signal,throwOnError:true}).then(({data})=>data),
    listOptions?.history===false?Promise.resolve({conversations:[],has_more:false,next_cursor:null}):savedPage(sdk,signal,cursor),
   ]);
   active(signal);
   if(context?.path&&effective){
    const override=scopedChatDefaultAgentId(context,effective);
    if(override!==undefined)preferred=override;
   }
   const mainAgent = agents.find(agent => agent.name === 'MainAgent');
   agentsById.clear();
   graphics.clear();
   agentNames.clear();
   for (const agent of agents) {
    const model = agent.llm_config.model??agent.resolved_llm_config.model;
    const effort = reasoningChoice(agent.llm_config.reasoning ?? agent.resolved_llm_config?.reasoning);
    const chips = agent.prompt_chips?.length || agent.prompt_chips_source === 'agent_override'
     ? agent.prompt_chips
     : mainAgent?.prompt_chips;
    const promptChips = (chips ?? []).flatMap(({ label, prompt, icon }) => {
     const text = prompt.replaceAll('**', '');
     return label.trim() && text.trim() ? [{ label, prompt: text, icon: promptChipIcons[icon as keyof typeof promptChipIcons] ?? 'sparkles' }] : [];
    });
    const {icon,icon_display,icon_url,icon_color}=agent;
    graphics.set(agent.id,{icon,icon_display,icon_url,icon_color});
    for(const label of new Set([agent.name,agent.display_name])){
     if(label)agentNames.set(label,agentNames.has(label)?null:agent.id);
    }
    agentsById.set(agent.id, {
     id: agent.id, name: agent.display_name ?? agent.name,
     defaultModel: typeof model === 'string' ? model.trim() || undefined : undefined,
     ...(effort && { defaultReasoningEffort: effort }),
     ...(promptChips.length && { promptChips }),
    });
   }
   const eligible=agents.filter(agent=>agent.can_be_chat_root===true||agent.name==='MainAgent'&&agent.can_be_chat_root!==false);
   const choices=eligible.map(agent=>agentsById.get(agent.id)!);
   chatRootIds=new Set(choices.map(agent=>agent.id));
   const firstId=!cursor?page.conversations[0]?.id:undefined;
   let initialUsed=false;
   const loadInitial=firstId
    ? async (initialId:string,loadSignal:AbortSignal)=>{
     active(loadSignal);
     const fresh=Date.now()-verifiedAt<=initialLoadWindowMs;
     if(!initialUsed&&fresh&&initialId===firstId){
      initialUsed=true;
      const currentHeaders=await options.client.auth.headers();
      active(loadSignal);
      const currentExtra={...options.client.transport.extra_headers};
      if(new Headers(currentExtra).get('x-agentflow-tenant')!==tenant)throw new ChatSessionChangedError();
      if(headerSignature({...currentHeaders},currentExtra)===signature){
       const bound=buildBoundClient(fixed,extra_headers,loadSignal,{retryHistory:options.retryHistory,verified:true,isAdmin,showReasoning});
       return snapshot(bound.sdk,initialId,loadSignal);
      }
     }
     initialUsed=true;
     return snapshot(await client(loadSignal,{retryHistory:options.retryHistory}),initialId,loadSignal);
    }
    : undefined;
   return{conversations:page.conversations.map(value=>summary(value)),nextCursor:page.has_more?page.next_cursor:null,
    agents:choices,agent:choices.find(agent=>agent.id===preferred)??choices.find(agent=>agent.id===options.fallbackAgentId)
     ??choices.find(agent=>agent.id===eligible.find(agent=>agent.name==='MainAgent')?.id)??choices[0]??null,
    ...(loadInitial?{loadInitial}:{})};
  },
  async searchSavedPage(signal,title,attention,cursor){
   const page=await savedPage(await client(signal),signal,cursor,title||undefined,attention);
   active(signal);
   if(page.has_more&&(!page.next_cursor||page.next_cursor===cursor))throw Error('Saved conversation pagination did not advance.');
   return {conversations:page.conversations.map(item=>summary(item)),nextCursor:page.has_more?page.next_cursor:null};
  },
  async renameConversation(id,title,signal){
   const {core}=await verifiedClient(signal);
   await updateConversationApiV1ConversationsConversationIdPatch({client:core(true),signal,path:{conversation_id:id},body:{title}});
   active(signal);
  },
  async archiveConversation(id,signal){
   const {core}=await verifiedClient(signal);
   await updateConversationApiV1ConversationsConversationIdPatch({client:core(true),signal,path:{conversation_id:id},body:{is_active:false}});
   active(signal);
  },
  async deleteConversation(id,signal){
   const {core}=await verifiedClient(signal);
   await deleteConversationApiV1ConversationsConversationIdDelete({client:core(true),signal,path:{conversation_id:id}});
   active(signal);
  },
  async load(id,signal){return snapshot(await client(signal,{retryHistory:options.retryHistory}),id,signal);},
  async info(id,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   if(!adminClients.has(sdk))return null;
   try{
    const data=parseConversationDiagnostics((await getConversationInfoViewApiV1ConversationsConversationIdInfoGet({client:sdk,signal,throwOnError:true,path:{conversation_id:id}})).data);
    active(signal);
    if(data.conversation_id!==id||!/^-?\d+(?:\.\d+)?$/.test(data.total_cost_usd))throw Error('Invalid conversation diagnostics.');
    return {ownerId:data.owner_user_id,cost:data.total_cost_usd,messages:data.message_count,
     toolCalls:data.tool_call_count,artifacts:data.artifact_count,durationSeconds:data.duration_seconds};
   }catch(error){
    active(signal);
    if(error instanceof ConversationHttpError&&(error.status_code===403||error.status_code===404))return null;
    throw error;
   }
  },
  async messageFeedback(id,messageId,feedback,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const result=(await updateConversationPartFeedbackApiV1ConversationsConversationIdPartsPartIdFeedbackPatch({client:sdk,signal,throwOnError:true,path:{conversation_id:id,part_id:messageId},query:{scope:'visible'},body:{feedback}})).data;
   active(signal);
   if(result.success!==true||result.conversation_id!==id||result.part_id!==messageId||result.feedback!==feedback){
    throw Error('Couldn’t verify saved feedback.');
   }
  },
  async selectComparison(id,rootCallId,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   if(!rootCallId||rootCallId!==rootCallId.trim()||rootCallId.length>200)throw Error('Invalid comparison selection.');
   const receipt=(await selectCompareVariantApiV1ConversationsConversationIdCompareSelectPost({client:sdk,signal,throwOnError:true,path:{conversation_id:id},body:{root_call_id:rootCallId}})).data;
   active(signal);
   if(receipt.conversation_id!==id||receipt.kept_root_call_id!==rootCallId)throw Error('Couldn’t verify the selected response.');
   const saved=await snapshot(sdk,id,signal);
   if(!saved.entries.some(entry=>entry.kind==='assistant'&&entry.callId===rootCallId)||
    saved.entries.some(entry=>entry.callId&&receipt.discarded_root_call_ids.includes(entry.callId))){
    throw Error('Couldn’t verify the saved comparison.');
   }
   return saved;
  },
  async recommendComparison(agentId,prompt,candidates,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const {index}=(await llmRecommendApiV1LlmRecommendPost({client:sdk,signal,throwOnError:true,body:{agent_id:agentId,user_input:prompt,candidates:[...candidates]}})).data;
   active(signal);
   if(!Number.isInteger(index)||index<0||index>=candidates.length)throw Error('Invalid comparison recommendation.');
   return index;
  },
  async deleteFromMessage(id,messageId,signal){
   const {sdk,core}=await verifiedClient(signal,{allowCapabilityDenial:true});
   const before=await snapshot(sdk,id,signal);
   if(before.conversation.id!==id||!before.conversation.canSend||before.conversation.active||
    !before.entries.some(entry=>entry.kind==='user'&&entry.id===messageId&&entry.savedMessage)){
    throw Error('This message cannot be deleted.');
   }
   await deleteConversationMessagesFromPartApiV1ConversationsConversationIdPartsPartIdDelete({client:core(true),signal,path:{conversation_id:id,part_id:messageId}});
   const after=await snapshot(sdk,id,signal);
   if(after.entries.some(entry=>entry.id===messageId))throw Error('Couldn’t verify message deletion.');
   return after;
  },
  async *followSaved(id,signal){
   const {sdk,core}=await verifiedClient(signal,{retryHistory:options.retryHistory});
   let taskRevision:string|undefined;
   for await(const frame of recoverConversation(id,signal,core)){
    active(signal);
    if(frame.terminal)return;
    const {state}=frame;
    const waitingMessageId=pending.get(id)?.messageId;
    if(waitingMessageId){
     const receipt=state.runs.find(run=>run.conversation_id===id&&run.message_id===waitingMessageId);
     if(!receipt)continue;
     if(receipt.done)pending.delete(id);
     else if(!state.is_active)continue;
    }
    const conversation=summary(state.conversation,state.markers);
    const waiting=state.conversation.latest_run_status==='waiting_for_user';
    conversation.active=state.is_active||waiting;
    if(waiting)conversation.foreground=true;
    const activeRuns=state.runs.filter(run=>run.conversation_id===id&&!run.done&&
     (state.active_run_ids.includes(run.id)||waiting&&!state.is_active&&run.status==='waiting_for_user'));
    conversation.savedReply=conversation.active?savedReply(state.conversation,activeRuns):undefined;
    const entries=projectSavedConversationTimeline(state.messages,id,reasoningClients.get(sdk)===true,activeRuns.length===1?activeRuns[0]:undefined);
    const background=entries.filter(entry=>entry.background);
    const revision=JSON.stringify([background.map(entry=>[entry.rootCallId,entry.id,entry.status]),state.markers.map(marker=>[marker.id,marker.updated_at])]);
    const backgroundTasks=background.length&&revision!==taskRevision?await listBackground(sdk,id,signal):undefined;
    if(backgroundTasks)taskRevision=revision;
    yield {conversation,entries,infoAccess:readInfoAccess(sdk,state.conversation,state.messages,entries),
     backgroundTasks,attentionMarkers:activeAttentionMarkers(state.markers,id)};

   }
   const finalSnapshot=await snapshot(sdk,id,signal);
   if(finalSnapshot.conversation.id!==id||finalSnapshot.conversation.active)throw new ExecutionPendingError();
   yield finalSnapshot;
  },
  async listBackground(id,signal){
   return listBackground(await client(signal,{allowCapabilityDenial:true}),id,signal);
  },
  async *watchBackground(id,signal){
   const {sdk,core}=await verifiedClient(signal,{retryHistory:options.retryHistory});
   let revision:string|undefined;
   let lastFailure:unknown;
   for(let failures=0;failures<3;failures++){
    if(failures)await pause(signal);
    const connection = new AbortController();
    const streamSignal = AbortSignal.any([signal, lifetime.signal, connection.signal]);
    try{
     const {stream} = await streamConversationChangesApiV1ConversationsConversationIdChangesStreamGet({
      client:core(true,connection),path:{conversation_id:id},signal:streamSignal,
      headers:{Accept:'text/event-stream'},sseMaxRetryAttempts:1,onSseError(error){throw error;},
     });
     for await(const raw of stream){
      active(signal);
      const event = record(raw), content = record(event.content);
      if(event.type!=='conversation_changed'||typeof event.event_id!=='string'||
       content.conversation_id!==id||typeof content.revision!=='string')throw Error('Invalid background conversation update.');
      if(content.revision===revision)continue;
      const saved=await snapshot(sdk,id,signal);
      if(saved.conversation.id!==id)throw Error('Background snapshot conversation changed.');
      yield saved;
      if(saved.backgroundTasks===null)throw Error('Background task status is unavailable.');
      revision=content.revision;
      failures=0;
     }
    }catch(error){
     active(signal);
     if(error instanceof ConversationHttpError&&[401,403,404,405].includes(error.status_code??0)){
      if(error.status_code===403)await readConversation(sdk,id,signal);
      throw error;
     }
     lastFailure=error;
    }finally{connection.abort();}
   }
   throw Error('Background activity stream ended.',{cause:lastFailure});
  },
  async cancelBackground(taskId,signal){
   const {core}=await verifiedClient(signal,{allowCapabilityDenial:true});
   const {data:receipt}=await cancelBackgroundTaskApiV1CancelBackgroundTaskTaskIdPost({client:core(true),signal,path:{task_id:taskId},throwOnError:true});
   active(signal);
   if(!receipt.success||receipt.task_id!==taskId)throw Error('Background cancellation could not be confirmed.');
   if(receipt.status==='cancelled')return 'cancelled';
   if(receipt.status==='cancellation_requested')return 'requested';
   throw Error('Background cancellation outcome is unknown.');
  },
  async readAttention(id,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const markers:ConversationMarker[]=[];
   for(let offset=0;;){
    const page=parseConversationMarkerListResponse((await listConversationMarkersApiV1ConversationsConversationIdMarkersGet({client:sdk,signal,throwOnError:true,path:{conversation_id:id},query:{state:'active',offset,limit:200}})).data);
    active(signal);
    markers.push(...page.markers);
    offset+=page.markers.length;
    if(offset>=page.total)return activeAttentionMarkers(markers,id);
    if(!page.markers.length)throw Error('Conversation attention pagination did not advance.');
   }
  },
  async dismissAttention(id,{kind,markerIds},signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   if(!markerIds.length||new Set(markerIds).size!==markerIds.length)throw Error('Invalid attention markers.');
   const markers=kind==='artifact'?[parseConversationMarker((await resolveConversationMarkerApiV1ConversationsConversationIdMarkersMarkerIdResolvePost({client:sdk,signal,throwOnError:true,path:{conversation_id:id,marker_id:markerIds[0]!}})).data)]
    :(await dismissConversationAttentionApiV1ConversationsConversationIdAttentionDismissPost({client:sdk,signal,throwOnError:true,path:{conversation_id:id},body:{marker_ids:[...markerIds]}})).data.markers.map(parseConversationMarker);
   active(signal);
   const requested=new Set(markerIds);
   if(markers.length!==requested.size||markers.some(marker=>marker.conversation_id!==id||marker.state!=='resolved'||
      !marker.resolved_at||!requested.delete(marker.id)))throw Error('Couldn’t confirm the attention dismissal.');
   return markers.map(marker=>({id:marker.id,version:marker.updated_at.getTime()}));
  },
  async respondToInteraction(interaction,response,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const result=response.type==='approval'
    ?(await respondToApprovalApiV1ApprovalsApprovalIdRespondPost({client:sdk,signal,throwOnError:true,path:{approval_id:interaction.requestId},body:{status:response.decision}})).data
    :(await respondToQuestionApiV1QuestionsQuestionIdRespondPost({client:sdk,signal,throwOnError:true,path:{question_id:interaction.requestId},body:{answers:response.answers}})).data;
   active(signal);
   if(!result.success)throw Error('The interaction response could not be submitted.');
   if(response.type==='question'){
    if(!('question_id' in result)||result.question_id!==interaction.requestId||
      result.status!==(Object.keys(response.answers).length?'answered':'skipped'))throw Error('Unexpected question receipt.');
    return result.status;
   }
  },
  async models(signal) {
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const models=(await listAvailableModelsApiV1ModelsGet({client:sdk,signal,throwOnError:true,})).data.map(parseModelInfo);
   active(signal);
   reasoningVisibilityModels=new Set(models.filter(supportsReasoningVisibility).map(model=>model.id));
   return models.map(model=>({
    id:model.id,name:model.name||model.id,provider:model.provider||undefined,
    disabledReason:model.available&&model.provider_accessible!==false?undefined:model.availability_reason||model.provider_access_reason||'This model is unavailable in this workspace.',
    reasoningEfforts:model.supported_reasoning_efforts??[],
   }));
  },
  async readReference(reference,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   return readChatReference(sdk,reference,signal);
  },
  async resolveMentions(references,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   return resolveChatMentions(sdk,references,signal);
  },
  async mentions(agentId,query,signal,trigger,onProgress){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const types=(await listAgentMentionTypesApiV1AgentsAgentIdMentionTypesGet({client:sdk,signal,throwOnError:true,path:{agent_id:agentId}})).data;active(signal);
   const sources=types.filter(type=>type.available&&type.searchable&&type.source_connected&&(!trigger||type.trigger===trigger));
   const choicesBySource=sources.map(()=>[] as ChatMentionChoice[]);
   const groups=await Promise.allSettled(sources.map(async (type,index)=>{
    const matches=(await searchAgentMentionTypeOptionsApiV1AgentsAgentIdMentionTypesMentionTypeIdSearchGet({client:sdk,signal,throwOnError:true,path:{agent_id:agentId,mention_type_id:type.id},query:{q:query,limit:5}})).data;
    active(signal);
    const group=string(type.display_config.section_label)?.trim()||type.label.trim()||type.name;
    const kind=type.source==='system'&&type.id==='system:file'?'attachment'
     :type.source==='system'&&type.id==='system:knowledge_base'?'knowledge-base':'context';
    const choices=choicesBySource[index]!;
    for(const option of matches){
     if(!option.id.trim()||!option.name.trim())continue;
     const target:ChatMentionTarget=kind==='context'?{kind,reference:{
      ref_system:string(option.metadata?.ref_system)??(type.ref_config.system||'dynamic'),
      ref_type:string(option.metadata?.ref_type)??(type.ref_config.type||type.name),
      ref_id:option.id,label:option.name,
      ...(Object.keys(option.metadata??{}).length&&{metadata:option.metadata}),
     }}:{kind,id:option.id};
     choices.push({
      value:JSON.stringify([type.id,option.id]),label:option.name,
      ...(trigger&&{group,description:option.subtitle||undefined}),target:{...target,mentionType:type.name},
     });
    }
    if(choices.length&&sources.length>1)onProgress?.(choicesBySource.flat());
   }));
   active(signal);
   return {choices:choicesBySource.flat(),partial:groups.some(group=>group.status==='rejected')};
  },
  files:{
   async policy(signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    const {data:policy}=await getUniversalAttachmentPolicyApiV1AttachmentsPolicyGet({client:sdk,signal,throwOnError:true});active(signal);
    return {maxBytes:policy.max_file_size_bytes,maxCount:policy.max_file_count};
   },
   async upload(file,owner,signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    if(owner.agentId&&!owner.conversationId?.trim())throw Error('Agent attachments require a conversation.');
    const request={client:sdk,signal,throwOnError:true as const};
    const {data:result}=owner.agentId
     ?await uploadAttachmentApiV1AgentsAgentIdAttachmentsPost({...request,path:{agent_id:owner.agentId},body:{file,conversation_id:owner.conversationId!.trim()}})
     :await uploadUniversalAttachmentApiV1AttachmentsPost({...request,body:{file,conversation_id:owner.conversationId?.trim()||undefined}});
    active(signal);return attachmentReceipt(result);
   },
   async status(id,agentId,signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    const request={client:sdk,signal,throwOnError:true as const};
    const {data:result}=agentId
     ?await getAttachmentDetailsApiV1AgentsAgentIdAttachmentsFileIdGet({...request,path:{agent_id:agentId,file_id:id}})
     :await getUniversalAttachmentDetailsApiV1AttachmentsFileIdGet({...request,path:{file_id:id}});active(signal);
    const receipt=attachmentReceipt(result.metadata);
    if(receipt.id!==id)throw new Error('Attachment identity changed.');
    return receipt;
   },
   async downloadFromMessage(messageId,file,signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    const {data:blob}=await downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({client:sdk,signal,path:{file_id:file.id},query:{message_id:messageId},parseAs:'blob',throwOnError:true});
    active(signal);
    return blob.slice(0,blob.size,file.mimeType);
   },
   async listSavedCsv(conversationId,signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    const files=await listChatSavedCsv(sdk,conversationId,signal);
    active(signal);return files;
   },
   async downloadSavedCsv(conversationId,file,signal){
    const sdk=await client(signal,{allowCapabilityDenial:true});
    const [saved]=await listChatSavedCsv(sdk,conversationId,signal,file);
    active(signal);
    if(!saved)throw Error('The file is no longer available in this conversation.');
    const {data:blob}=await downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({client:sdk,signal,path:{file_id:saved.id},parseAs:'blob',throwOnError:true});
    active(signal);
    if(blob.size!==saved.sizeBytes)throw Error('The downloaded file size did not match its saved record.');
    return blob.slice(0,blob.size,'text/csv');
   },
  },
  questionSets:{
   async readLink(conversationId,artifactId,signal){
    const sdk=await client(signal),conversation=await questionSetConversation(sdk,conversationId,artifactId,signal);
    return {
     canSave:ownsConversation(conversation),
     setId:string(record(conversation.metadata)[questionSetLinkKey(artifactId)]),
    };
   },
   async saveLink(conversationId,artifactId,setId,signal){
    const sdk=await client(signal),key=questionSetLinkKey(artifactId);
    const current=await questionSetConversation(sdk,conversationId,artifactId,signal);
    if(!ownsConversation(current))throw new EvaluationQuestionSetError('access');
    const existing=string(record(current.metadata)[key]);
    if(existing===setId)return;
    if(existing)throw Error('A question set is already linked to this draft.');
    const saved=(await updateConversationApiV1ConversationsConversationIdPatch({client:sdk,signal,throwOnError:true,path:{conversation_id:conversationId},body:{metadata:{[key]:setId}}})).data;
    active(signal);
    if(saved.id!==conversationId||record(saved.metadata)[key]!==setId)throw Error('Couldn’t confirm the saved question set link.');
   },
  },
  async artifact(conversationId,id,signal,onWrite){
   const sdk=await client(signal,{allowCapabilityDenial:true}),value=await ownedArtifact(sdk,conversationId,id,signal);
   const type=value.artifact_type??'artifact';
   const spec=type==='report'||nativeChatArtifactTypes.has(type)?undefined:(await artifactTypes()).get(type);
   active(signal);
   const content=artifactRecord(value.content);
   const authoring=type==='draft_artifact_renderer'
     ? (await readConversation(sdk,conversationId,signal)).origin_metadata : undefined;
   const mdxSource=spec?.mdx_source;

   const uploaded=type==='draft_email'?new WeakMap<File,{file_id:string;name:string;size:number;type:string}>():undefined;
   const createFromDraft=type==='draft_agent'?createAgentFromDraftApiV1AgentsFromDraftPost:
    type==='draft_guardrail'?createGuardrailFromDraftApiV1GuardrailsFromDraftPost:
    type==='draft_knowledge_base'?createKnowledgeBaseFromDraftApiV1KnowledgeBasesFromDraftPost:undefined;
   const reviewDraft:ChatArtifact['reviewResourceDraft']=createFromDraft && adminClients.has(sdk) && !value.state.created && !value.state.discarded
     ? async(action,signal)=>{
      const connection=await client(signal);
      if(!adminClients.has(connection))throw Error('Draft management requires administrator access.');
      const request={client:connection,signal,throwOnError:true as const};
      if(action.kind==='create'){
       await createFromDraft({...request,body:{draft_id:id,expected_content_hash:value.content_hash}});
      }else if(action.kind==='save'){
       if(!value.updated_at)throw Error('The draft revision is missing.');
       await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({...request,path:{artifact_id:id},
        body:{content:{...content,definition:action.definition},expectedUpdatedAt:value.updated_at}});
      }else{
       const current=await ownedArtifact(connection,conversationId,id,signal);
       if(current.content_hash!==value.content_hash || current.state.created)throw Error('The draft changed.');
       await updateArtifactStateApiV1ArtifactsArtifactIdStatePatch({...request,path:{artifact_id:id},body:{state:{discarded:true,discarded_at:new Date().toISOString()}}});
      }
      active(signal);
      onWrite?.('save');
     }:undefined;
   const saveDraft=(type==='spreadsheet' || uploaded || type==='invitation_draft' || (type==='work_item_draft' && !value.state.created)) && value.updated_at && !value.state.sent && !value.state.discarded
     ? async(changes:Record<string,unknown>,signal:AbortSignal,files?:EmailAttachmentEdit,confirm?:(revision:string,content?:unknown)=>void,expectedRevision?:string)=>{
      const connection=await client(signal);
      await ensureArtifactWriter(connection,conversationId,signal);
      const next:Record<string,unknown>=uploaded || type==='work_item_draft'?{...content,...changes}:changes;
      if(files && uploaded){
       const existing=Array.isArray(content.attachments)?content.attachments:[];
       const attachments=files.keep.map(index=>{
        if(!Number.isInteger(index)||!existing[index])throw Error('Unknown email attachment.');
        return existing[index];
       });
       if(files.add.length){
        const request={client:connection,signal,throwOnError:true as const};
        const {data:policy}=await getUniversalAttachmentPolicyApiV1AttachmentsPolicyGet(request);
        if(attachments.length+files.add.length>policy.max_file_count)throw new RangeError(`Attach up to ${policy.max_file_count} files.`);
        if(files.add.some(file=>file.size>policy.max_file_size_bytes))throw new RangeError('An attachment exceeds the file size limit.');
        for(const file of files.add){
         let saved=uploaded.get(file);
         if(!saved){
          const {data}=await uploadUniversalAttachmentApiV1AttachmentsPost({...request,body:{file,conversation_id:conversationId}});
          const receipt=attachmentReceipt(data);
          saved={file_id:receipt.id,name:receipt.name,size:receipt.size,type:file.type};
          uploaded.set(file,saved);
         }
         attachments.push(saved);
        }
       }
       next.attachments=attachments;
      }
      const accepted=parseArtifact((await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({
       client:connection,signal,throwOnError:true,path:{artifact_id:id},
       body:{content:next,expectedUpdatedAt:expectedRevision??value.updated_at},
      })).data);
      active(signal);
      if(accepted.id!==id||accepted.artifact_type!==type||accepted.conversation_id!==conversationId)throw Error('Could not confirm the saved draft.');
      if(accepted.updated_at)confirm?.(accepted.updated_at,accepted.content);
      onWrite?.('save');
     }:undefined;
   return{
    id:value.id,type,title:[artifactRecord(authoring?.custom_artifact_authoring).label,value.preview?.title,content.title,type==='saved_file'?content.name:undefined,spec?.label === type ? undefined : spec?.label].map(artifactText).find(title=>title?.trim()&&title!=='Artifact')??chatArtifactDefaultTitle(type),
    content:value.content,artifactState:value.state,
    workbookRevision:type==='spreadsheet'?value.updated_at??undefined:undefined,
    saveWorkbook:type==='spreadsheet'&&saveDraft?(changes,abort,confirm,revision)=>saveDraft(changes,abort,undefined,confirm,revision):undefined,
    saveWorkItemDraft:type==='work_item_draft'?saveDraft:undefined,
    resolveFigure:type==='deck'?async(ref,signal)=>{
     const snapshot=artifactRecord(artifactRecord(content.snapshots)[ref]);
     const kind=artifactText(snapshot.type);
     if(!kind)throw Error('Missing slide figure.');
     const data=artifactRecord(snapshot.content);
     return savedFigure(ref,kind,data,async()=>{
      if(kind==='generated_image' && ref===data.image_file_id){
       const response=await downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({
        client:await client(signal,{allowCapabilityDenial:true}),signal,path:{file_id:ref},query:{artifact_id:id},parseAs:'blob',throwOnError:true,
       });
       return response.data;
      }
      const download=chatArtifactDownload(ref,kind,data,async (abort,read)=>{
       const connection=await client(abort);
       return read(connection,await ownedArtifact(connection,conversationId,ref,abort));
      });
      if(!download)throw Error('Image unavailable.');
      return download(undefined,signal);
     });
    }:undefined,
    saveInvitationDraft:type==='invitation_draft'?saveDraft:undefined,
    saveEmailDraft:uploaded?saveDraft:undefined,
    reviewRendererDraft:authoring?.surface==='artifacts_settings' && adminClients.has(sdk) && !value.state.saved && !value.state.discarded
     ? async(action,signal)=>{
      const connection=await client(signal);
      if(!adminClients.has(connection))throw Error('Artifact management requires administrator access.');
      const request={client:connection,signal,throwOnError:true as const};
      if(action.kind==='save'){
       if(!value.updated_at)throw Error('The draft revision is missing.');
       await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({...request,path:{artifact_id:id},
        body:{content:action.content,expectedUpdatedAt:value.updated_at}});
      }else{
       const current=await ownedArtifact(connection,conversationId,id,signal);
       if(current.content_hash!==value.content_hash||current.state.saved||current.state.discarded)throw Error('The draft changed.');
       if(action.kind==='create')await createArtifactTypeFromDraftApiV1ArtifactTypesFromDraftPost({...request,body:{draft_id:id}});
       else await updateArtifactStateApiV1ArtifactsArtifactIdStatePatch({...request,path:{artifact_id:id},body:{state:{discarded:true}}});
      }
      active(signal);
      onWrite?.('save');
     }:undefined,
    reviewAgentDraft:type==='draft_agent'?reviewDraft:undefined,
    reviewResourceDraft:reviewDraft,
    generating:['in_progress','executing','queued','running'].includes(String(value.state.stream_status??value.state.status??'')),
    loadFile:mdxSource || type==='message_history' || type==='email_thread' || type==='draft_email' ? async(fileId,signal)=>{
     const {data}=await downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({
      client:await client(signal,{allowCapabilityDenial:true}),signal,path:{file_id:fileId},query:{artifact_id:id},parseAs:'blob',throwOnError:true,
     });
     return data;
    }:undefined,
    saveValue:mdxSource && value.updated_at ? async(key,next,cardId)=>{
     if(!Object.hasOwn(content,key))throw Error('Unknown saved field.');
     const rows=content[key];
     const updated=cardId && Array.isArray(rows)?rows.map(row=>record(row).id===cardId?{...record(row),column:next}:row):next;
     await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({client:sdk,throwOnError:true,path:{artifact_id:id},
      body:{content:{...content,[key]:updated},expectedUpdatedAt:value.updated_at}});
     onWrite?.('save');
    }:undefined,
    submitForm:mdxSource && value.updated_at ? async(formId,values,eventId,callAgent)=>{
     const bytes=new TextEncoder().encode(mdxSource);
     const digest=await crypto.subtle.digest('SHA-256',bytes);
     const definitionHash=Array.from(new Uint8Array(digest),byte=>byte.toString(16).padStart(2,'0')).join('');
     const response=callAgent?await callAgentFromArtifactApiV1ArtifactsArtifactIdCallAgentPost({
      client:sdk,throwOnError:true,path:{artifact_id:id},
      body:{componentId:formId,eventId,values,definitionHash,expectedUpdatedAt:value.updated_at!},
     }):await recordArtifactActionApiV1ArtifactsArtifactIdActionPost({
      client:sdk,throwOnError:true,path:{artifact_id:id},
      body:{actionName:'form_submitted',eventId,summary:{formId,values,definitionHash,expectedUpdatedAt:value.updated_at}},
     });
     if(!response.data.ok)throw Error('Form submission was not acknowledged.');
     onWrite?.(response.data.triggers_follow_up ? callAgent?'call':'form' : undefined);
    }:undefined,
    renderSpec:record(spec).render_spec,mdxSource:artifactText(spec?.mdx_source)??null,
    media:isInlineChatMedia(type)?artifactMedia(conversationId,id,type,onWrite):undefined,
    download:chatArtifactDownload(id,type,content,async (signal,read)=>{
     const sdk=await client(signal,{allowCapabilityDenial:true});
     const bytes=await read(sdk,await ownedArtifact(sdk,conversationId,id,signal));
     active(signal);
     return bytes;
    }),
    reportImages:type==='report'&&value.updated_at?reportImages(conversationId,id):undefined,
   };
  },
  async changePlan(conversationId,id,detail,signal){
   const sdk=await client(signal,{allowCapabilityDenial:true});
   const current=await ownedArtifact(sdk,conversationId,id,signal);
   if(current.artifact_type!=='draft_plan'||detail.id!==id)throw Error('Plan identity changed.');
   await ensureArtifactWriter(sdk,conversationId,signal);
   const version=positiveInteger(artifactRecord(current.content).version);
   if(version!==detail.version)return{status:'conflict',content:readArtifactPlan(current.content)};
   try{
    const accepted=parseArtifact((await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({client:sdk,signal,throwOnError:true,path:{artifact_id:id},body:{ops:[planOperation(detail.operation)]}})).data);
    active(signal);
    if(accepted.id!==id||accepted.artifact_type!=='draft_plan'||
       accepted.conversation_id!==null&&accepted.conversation_id!==conversationId||
       (positiveInteger(artifactRecord(accepted.content).version)??0)<=version){
     throw Error('Couldn’t confirm the saved plan.');
    }
    return{status:'accepted',content:readArtifactPlan(accepted.content)};
   }catch(reason){
    if(!(reason instanceof ConversationHttpError)||reason.status_code!==409)throw reason;
    const current=await ownedArtifact(sdk,conversationId,id,signal);
    if(current.artifact_type!=='draft_plan')throw Error('Plan identity changed.');
    return{status:'conflict',content:readArtifactPlan(current.content)};
   }
  },
  async goal(conversationId,signal){
   const sdk=await client(signal),overview=parseConversationGoalOverview((await getConversationGoalOverviewApiV1ConversationsConversationIdGoalGet({client:sdk,signal,throwOnError:true,path:{conversation_id:conversationId}})).data);
   active(signal);
   const goal=overview.goal;
   if(overview.conversation_id!==conversationId||goal?.conversation_id!==conversationId)throw Error('Goal unavailable.');
   return{objective:goal.objective,status:goal.status,summary:goal.current_summary,criteria:overview.criteria};
  },
  async cancel(id,runId,signal){
   const {sdk,core}=await verifiedClient(signal),saved=await snapshot(sdk,id,signal);
   if(saved.conversation.id!==id||!saved.conversation.canSend)throw Error('This conversation is read only.');
   const run=await findRun(sdk,id,signal,item=>item.id===runId);
   if(!run)throw Error('The active response could not be identified.');
   return cancel(sdk,core(true),id,signal,()=>findRun(sdk,id,signal,item=>item.id===runId));
  },
  async send(id,text,send,publish,control,replace){
   let targetId=id;
   try{
   const {sdk,core}=await verifiedClient(send.signal),showReasoning=reasoningClients.get(sdk)===true;let conversation;
   if(send.create){
    creating.set(id,text);
    const {data}=await createConversationApiV1ConversationsPost({client:core(true),signal:send.signal,throwOnError:true,
     body:{agent_id:send.agentId,origin_type:'user_chat',origin_id:id,origin_metadata:{surface:'standalone_chat'}}});
    conversation=parseConversationCreateResponse(data).conversation;
    if(conversation.agent_id!==send.agentId)throw new ChatSendRejectedError();
    creating.delete(id);
   }else conversation=await readConversation(sdk,id,send.signal);
   active(send.signal);
   const priorAgentId=conversation.agent_id;
   if(!priorAgentId)throw new ChatSendRejectedError();
   const saved=summary(conversation),switching=priorAgentId!==send.agentId;
   if((!send.create&&conversation.id!==id)||!saved.canSend||
      switching&&(send.create||!saved.canSwitchAgent||send.switchFromAgentId!==conversation.agent_id||!chatRootIds.has(send.agentId)))throw new ChatSendRejectedError();
   const serverId=targetId=conversation.id;
   if(send.queued&&!send.create){
    const history=await snapshot(sdk,serverId,send.signal);
    if(history.entries.some(entry=>entry.id===send.messageId&&entry.kind==='user'&&entry.savedMessage))return history;
    if(!history.conversation.canSend||history.conversation.agentId!==saved.agentId)throw new ChatSendRejectedError();
    if(history.conversation.active&&history.conversation.foreground!==false)throw new ChatTurnInFlightError(history.conversation);
   }
   if(saved.active&&saved.foreground!==false)throw new ChatTurnInFlightError(saved);
   pending.set(serverId,{messageId:send.messageId,queued:send.queued===true});
   const modelChange=send.settings?.modelChange;
   const model=modelChange?.to.id??send.settings?.model;
   const reasoning=modelChange?chatReasoning(modelChange.to.reasoningEffort):undefined;
   const configurationChanges:NonNullable<BaseAgentRequest['chat_configuration_changes']>=[];
   if(switching)configurationChanges.push({kind:'root_agent',from_id:priorAgentId,to_id:send.agentId});
   if(modelChange&&reasoning)configurationChanges.push({
    kind:'model',from_id:catalogModelId(modelChange.from.id),to_id:catalogModelId(modelChange.to.id),
    from_reasoning:chatReasoning(modelChange.from.reasoningEffort),to_reasoning:reasoning,
   });
   const variants=send.settings?.responseVariants;
   const inheritedModel=model??agentsById.get(send.agentId)?.defaultModel??'';
   const canSendReasoningVisibility=variants
    ? variants.every(variant=>reasoningVisibilityModels.has(variant.model??inheritedModel))
    : reasoningVisibilityModels.has(inheritedModel);
   const compareStream=new AbortController();
   const draftingQuestionSet=questionSetRequest(text);
   const artifactRequest=!options.responseFormat&&!draftingQuestionSet&&/\b(?:artifact|downloadable|workbook|spreadsheet|canvas)\b/i.test(text)&&
    /^\s*(?:please\s+)?(?:make|build|give|generate|prepare|produce|plot|create|design|draft|use)\b/i.test(text);
   let draft="",generation:number|undefined;
   if(variants&&options.responseFormat)throw new ChatSendRejectedError();

   const streamOptions={
    ...(options.responseFormat?{response_format:options.responseFormat,structured_preview:true}:{}),
    origin_type:'user_chat' as const,origin_metadata:conversation.origin_metadata?.surface==='artifacts_settings' ? conversation.origin_metadata : {surface:'standalone_chat'},
    ...(draftingQuestionSet?{prompt_blocks:[questionSetPrompt]}:artifactRequest?{prompt_blocks:[{
     name:'chat_artifact_delivery',message:'user' as const,scope:'turn' as const,mode:'real_time' as const,
     body:[
      'For requested artifacts use the available native artifact tools and their schemas. Keep progress concise and omit internal tool corrections.',
      'Only claim creation after success. For a generated file include the returned file reference, for example <mention type="file" id="FILE_ID" name="FILENAME" /> with actual returned values.',
      'Never invent identifiers. Do not substitute raw tool payloads, implementation code or unrelated resources. If a format is unavailable, explain the limitation.',
      'Honor explicit requests for source code. Keep drafts private. Respect required approvals and do not publish or send anything on my behalf.',
     ].join('\n'),
    }]}:{}),
    ...(canSendReasoningVisibility?{include_reasoning:showReasoning}:{}),
    ...(configurationChanges.length?{chat_configuration_changes:configurationChanges}:{}),
    ...(send.regenerateAfter?{regenerate_after_user_part_id:send.regenerateAfter}:{}),
    ...(model?{model:catalogModelId(model)}:{}),
    ...(reasoning?{reasoning}:send.settings?.reasoningEffort?{reasoning:reasoningFromChoice(send.settings.reasoningEffort)!}:{}),
    ...(send.settings?.attachmentIds?.length?{attachment_ids:[...send.settings.attachmentIds]}:{}),
    ...(send.settings?.knowledgeBases?.length?{knowledge_bases:[...send.settings.knowledgeBases]}:{}),
    ...(send.settings?.mentions?.length?{context_refs:send.settings.mentions.map(reference=>({...reference}))}:{}),
    ...(send.sessionContext?{session_context:sessionContextBody(send.sessionContext)}:{}),
    ...(variants?{response_variants:variants.map(variant=>({...variant,model:variant.model && catalogModelId(variant.model) || undefined}))}:{}),
   };
   const comparisonSignal=AbortSignal.any([send.signal,compareStream.signal]);
   validateContextRefs(streamOptions.context_refs ?? null);
   validateResponseVariants(variants ?? null);
   validateRunStringList('attachment_ids', streamOptions.attachment_ids ?? null, 50);
   validateRunStringList('knowledge_bases', streamOptions.knowledge_bases ?? null, 50);
   const body = {...streamOptions, verbose: false};
   const connection = new AbortController();
   const streamClient = core(true,connection);
   const streamSignal = AbortSignal.any([comparisonSignal,connection.signal]);
   let cursor:string|null=null, retryMs:number|null=null;
   const recover = () => recoverConversation(serverId,comparisonSignal,core,cursor,retryMs??500);
   async function* turnFrames(){
    let wireId:string|undefined,wireRetry:number|undefined;
    try {
     const events = streamChatWithAgentApiV1AgentsAgentIdChatPost({
      client:streamClient,signal:streamSignal,path:{agent_id:send.agentId},
      sseDefaultRetryDelay:0,onSseEvent(event){wireId=event.id;wireRetry=event.retry||undefined;},
      body:{...body,message:text,conversation_id:serverId,message_id:send.messageId,stream:true},
     });
     for await(const raw of events){
      const frame = normalizeChatStreamFrame(parseEvent({sse_id:wireId,sse_retry:wireRetry,...raw}));
      cursor=frame.last_event_id??frame.cursor??cursor;
      retryMs=frame.retry??retryMs;
      yield frame;
      if(!variants&&frame.needs_resync){cursor=null;break;}
      if(!variants&&frame.terminal)return;
     }
    } catch(error) {
     if(variants||comparisonSignal.aborted||!(error instanceof ConversationTransportError||error instanceof IncompleteStreamError))throw error;
    } finally {connection.abort();}
    if(!variants&&!comparisonSignal.aborted)yield* recover();
   }
   const directFrames=turnFrames();
   let stopping=false,stopped=false,terminal=false,stopTask:Promise<void>|undefined,cancelledSnapshot:ChatSnapshot|undefined;const entries=new Map<string,TimelineChatEntry>(),seen=new Set<string>(),hiddenCalls=new Set<string>();
   const agentTimelines=new Map<string,ChatTurnItem[]>(),hiddenAgentAliases=new Map<string,string>();
   function laneState(index: number) {
    return {
     id:chatResponseId(send.messageId,index),index,timeline:[] as ChatTurnItem[],calls:new Set<string>(),
     rootCallId:undefined as string|undefined,refinement:undefined as ChatRefinementPhase|undefined,
    };
   }
   const lanes=variants?variants.map((_,index)=>laneState(index)):[laneState(0)];
   const lanesById=new Map(lanes.map(lane=>[lane.id,lane]));
   const liveArtifactTurns=new Map<string,ChatEntry>();
   const pendingAgents=new Map<string,TimelineChatEntry>();
   const trackAgent=(entry:TimelineChatEntry)=>{
    if(entry.kind!=='agent')return;
    if(entry.status==='pending')pendingAgents.set(entry.id,entry);
    else pendingAgents.delete(entry.id);
   };
   const materialize=(entry:TimelineChatEntry,lane:ReturnType<typeof laneState>|undefined,timeline?:readonly ChatTurnItem[],refinement?:ChatRefinementPhase)=>{
    const projection=entry.kind==='assistant'||entry.kind==='agent'
     ?placeChatArtifacts(entry,timeline??lane?.timeline??entry.timeline??agentTimelines.get(entry.id))
     :{};
    const value:ChatEntry={...entry,...projection,...(lane?{refinement:refinement!==undefined?refinement:lane.refinement}:{})};
    if(value.timeline?.some(item=>item.kind==='artifact'))liveArtifactTurns.set(value.id,value);
    else liveArtifactTurns.delete(value.id);
    return draftingQuestionSet?projectQuestionSetDraft(value,false):value;
   };
   const buffered=new Map<string,{entry:TimelineChatEntry;lane:ReturnType<typeof laneState>|undefined;timeline?:readonly ChatTurnItem[];refinement?:ChatRefinementPhase}>();let publishTimer:ReturnType<typeof setTimeout>|undefined;
   const flush=()=>{clearTimeout(publishTimer);publishTimer=undefined;const pending=[...buffered.values()];buffered.clear();if(retired||retiredSessions.has(options.session)||send.signal.aborted||lifetime.signal.aborted)return;for(const {entry,lane,timeline,refinement} of pending)publish(materialize(entry,lane,timeline,refinement));};

   const update=(entry:TimelineChatEntry,coalesce=false)=>{active(send.signal);if(stopping)return;entry={...entry,callId:entry.callId??entries.get(entry.id)?.callId,artifacts:entry.artifacts??entries.get(entry.id)?.artifacts};
    const lane=lanesById.get(entry.id);
    if(entry.kind==='assistant'&&lane){
     entry.agentIcon??=entries.get(entry.id)?.agentIcon;entry.agentId=send.agentId;entry.name=agentsById.get(send.agentId)?.name??entry.name;
     const variant=variants?.[lane.index];
     entry.model=variant?.model?{id:variant.model}:send.settings?.turnModel;
     if(variant)entry.comparison={groupId:pendingComparisonId(send.messageId),index:lane.index,temperature:variant.temperature};
    }
    entries.set(entry.id,entry);trackAgent(entry);
    if(coalesce){
     const rawTimeline=lane?.timeline??entry.timeline??agentTimelines.get(entry.id);
     buffered.set(entry.id,{entry,lane,timeline:rawTimeline?.map(item=>item.kind==='text'?{...item}:item),refinement:lane?.refinement});
     publishTimer??=setTimeout(flush,32);
    }else{flush();publish(materialize(entry,lane));}};
   const markCall=(lane:ReturnType<typeof laneState>,callId:string,parentId:string|undefined)=>{
    if(parentId&&parentId!==lane.id){
     const body=agentTimelines.get(parentId);
     if(body&&!body.some(item=>item.kind==='call'&&item.callId===callId)){
      body.push({kind:'call',callId});
      const parent=entries.get(parentId);
      if(parent)update(parent,true);
     }
     return;
    }
    if(parentId!==lane.id||lane.calls.has(callId))return;
    lane.refinement=undefined;
    lane.calls.add(callId);
    lane.timeline.push({kind:'call',callId});
    const previous=entries.get(lane.id);
    update(previous??{id:lane.id,kind:'assistant',text:'',status:'pending',callId:lane.rootCallId},true);
   };
   const detachResponse=()=>compareStream.abort();
   control(()=>stopTask??=(async()=>{
    flush();stopping=true;
    try{
     cancelledSnapshot=await cancel(sdk,core(true),serverId,send.signal,()=>requestRun(sdk,serverId,send.messageId,send.signal),{
      detach:detachResponse,
      partial:()=>variants?undefined:entries.get(lanes[0]!.id),
     });
     stopped=true;
    }finally{detachResponse();}
   })(),saved);
   const clearDraft=()=>{
    if(!options.responseFormat||send.signal.aborted)return;
    const pending=entries.get(lanes[0].id);
    if(pending?.structuredPreview!==undefined)update({...pending,structuredPreview:undefined});
   };
   let frames:typeof directFrames | ReturnType<typeof recover>=directFrames,recovering=false;
   try{for(;;){let detached=false;for await(const frame of frames){
    active(send.signal);
    if(stopping)continue;
    if(frame.conversation_id&&frame.conversation_id!==serverId)throw Error('Stream conversation changed.');
    if(frame.source==='conversation'){
     clearDraft();
     const recovered=frame.state;
     if(!frame.terminal){
      const receipt=recovered.runs.find(run=>run.conversation_id===serverId&&run.message_id===send.messageId);
      if(receipt||recovered.messages.some(message=>message.id===send.messageId)){
       flush();
       const activeRun=receipt&&!receipt.done?receipt:undefined;
       const savedEntries=projectSavedConversationTimeline(recovered.messages,serverId,showReasoning,receipt);
       const savedAgents=new Set(savedEntries.filter(entry=>entry.kind==='agent').map(entry=>entry.id));
       const checkpointMissingAgent=activeRun&&[...pendingAgents.keys()].some(id=>!savedAgents.has(id));
       const checkpointMissingWork=lanes.some(lane=>lane.calls.size&&!savedEntries.some(entry=>entry.callId===lane.rootCallId&&entry.timeline?.some(item=>item.kind==='call')));
       const savedInteractions=new Set(savedEntries.filter(entry=>entry.interaction).map(entry=>entry.id));
       const checkpointMissingInteraction=lanes.some(lane=>lane.timeline.some(item=>item.kind==='interaction'&&!savedInteractions.has(item.id)));
       const checkpointMissingArtifact=(activeRun||recovered.is_active)&&[...liveArtifactTurns.values()].some(turn=>{
        const savedEntry=savedEntries.find(entry=>entry.kind===turn.kind&&
         (entry.id===turn.id||turn.kind==='assistant'&&turn.callId&&entry.callId===turn.callId));
        const savedAnchors=new Set(savedEntry?.timeline?.flatMap(item=>item.kind==='artifact'?[item.id]:[]));
        return turn.artifacts?.some(ref=>{
         if(!turn.timeline?.some(item=>item.kind==='artifact'&&item.id===ref.id))return false;
         const saved=savedEntry?.artifacts?.find(item=>item.id===ref.id&&item.type===ref.type);
         return !savedAnchors.has(ref.id)||!saved||ref.state!=='partial'&&saved.state==='partial';
        });
       });
       if(!checkpointMissingAgent&&!checkpointMissingInteraction&&!checkpointMissingWork&&!checkpointMissingArtifact){
        const authoritative={
         conversation:{...summary(recovered.conversation,recovered.markers),active:recovered.is_active||Boolean(activeRun)},
         infoAccess:readInfoAccess(sdk,recovered.conversation,recovered.messages,savedEntries),
         attentionMarkers:activeAttentionMarkers(recovered.markers,serverId),
         entries:savedEntries.map(entry=>{
          const live=entries.get(entry.id);
          if(entry.interaction&&live?.interaction){
           const merged=retainInteraction(entry,live);
           entries.set(entry.id,merged);
           return merged;
          }
          if(entry.kind!=='agent'||!pendingAgents.has(entry.id))return entry;
          const merged=activeRun&&entry.status==='pending'?retainAgentProgress(entry,pendingAgents.get(entry.id)):entry;
          trackAgent(merged);
          return merged;
         }),
        };
        if(replace&&!stopping)replace(authoritative);else for(const entry of authoritative.entries)update(entry);
       }
      }
     }
    }else{
     if(frame.run_id||frame.call_id||frame.type==='stream_accepted')send.onAccepted?.();
     if(seen.has(frame.dedupe_key))continue;
     seen.add(frame.dedupe_key);
     const event=frame.event as ChatEvent,metadata=record(event.raw.metadata);
     const variantIndex=metadata.variant_index;
     const lane=variants?(typeof variantIndex==='number'?lanes[variantIndex]:undefined):lanes[0];
     if(!lane){
      if(frame.terminal){detached=frame.terminal_reason==='detached'&&!stopping&&!recovering;terminal=!detached;break;}
      continue;
     }
     const responseId=lane.id,timeline=lane.timeline;
     const root=event.parent_call_id===null&&(event.root_call_id===null||event.root_call_id===event.call_id),callId=event.call_id||responseId;
     if(root&&event.call_id)lane.rootCallId=event.call_id;
     else lane.rootCallId??=event.root_call_id??undefined;
     const parentId=event.parent_call_id&&(event.parent_call_id===event.root_call_id||event.parent_call_id===lane.rootCallId)?responseId:event.parent_call_id??entries.get(callId)?.parentId;

     const preview=record(event.raw.content);
     if(options.responseFormat&&root&&event.raw.type==='delta'&&preview.type==='structured_preview'){
      const {generation:next,fragment}=preview;
      if(typeof next!=='number'||!Number.isSafeInteger(next)||typeof fragment!=='string')throw new StreamProtocolError('Invalid structured preview');
      if(generation!==next){draft='';generation=next;}
      draft+=fragment;
      update({...entries.get(responseId),id:responseId,kind:'assistant',status:'pending',text:'',
       callId:lane.rootCallId,structuredPreview:draft},true);
      continue;
     }
     const previousCall=entries.get(callId);
     const prompt=interactionEvent(event,responseId,id=>entries.get(id),previousCall?.input);
     if(prompt){
      if(!entries.has(prompt.id)){
       lane.refinement=undefined;
       timeline.push({kind:'interaction',id:prompt.id});
       update(entries.get(responseId)??{id:responseId,kind:'assistant',text:'',status:'pending',callId:lane.rootCallId},true);
      }
      update(prompt);
      continue;
     }
     const hiddenCall=hiddenCalls.has(callId)||Boolean(event.parent_call_id&&hiddenCalls.has(event.parent_call_id));
     if(event.type==='reasoning_delta'||event.type==='text_delta'&&event.raw.content_type==='reasoning'){
      if(showReasoning&&!hiddenCall&&visibleReasoning(event.raw,metadata,root)){
       if(root){
        appendReasoning(timeline,event.text,metadata,event.seq);
        update(entries.get(responseId)??{id:responseId,kind:'assistant',text:'',status:'pending',callId:lane.rootCallId},true);
       }else if(previousCall?.kind==='agent'){
        const body=agentTimelines.get(callId)??[];
        appendReasoning(body,event.text,metadata,event.seq);
        agentTimelines.set(callId,body);
        update(previousCall,true);
       }
      }
      continue;
     }
     const phase=phaseMetadata(metadata)||event.raw.call_type==='phase';
     const hiddenEvent=phase||hiddenMetadata(metadata,record(event.raw.display_config));
     const hidden=hiddenEvent||hiddenCall;
     if(phase||hidden&&!root&&!previousCall)hiddenCalls.add(callId);
     const suppliedKind=callKind(event.raw,metadata,record(event.raw.content));
     const callName=callTitle(event.raw,metadata);
     const parent=parentId&&entries.get(parentId);
     if(hiddenEvent&&!phase&&event.raw.type==='start'&&suppliedKind==='agent'&&parent&&parent.kind==='agent'&&parent.name===callName){
      hiddenAgentAliases.set(callId,parent.id);
     }
     const exchangeOwner=entries.get(hiddenAgentAliases.get(callId)??callId);
     if(!hiddenEvent&&exchangeOwner?.kind==='agent'){
      const body=agentTimelines.get(exchangeOwner.id)??[];
      const exchange=delegationExchange(event.raw,metadata,exchangeOwner,body.length);
      if(exchange){
       body.push(exchange);
       agentTimelines.set(exchangeOwner.id,body);
       update(exchangeOwner,true);
       continue;
      }
     }
     const rawCallEnd=!root&&event.type==='raw'&&event.raw.type==='end'?previousCall?.kind:undefined;
     if(root&&!phase&&event.type==='tool_progress'&&(event.content.phase==='compacting'||event.content.phase==='resuming')){
      const previous=entries.get(responseId)??{id:responseId,kind:'assistant',text:'',status:'pending',callId:lane.rootCallId};
      update({...previous,progress:event.content.phase==='compacting'?event.content:undefined});
      continue;
     }
     if(hidden&&!phase&&previousCall?.kind==='agent'&&previousCall.status==='pending'&&event.type==='tool_progress'){
      update({...previousCall,progress:event.content,progressSeq:event.seq??undefined},true);
     }
     if(root&&event.type==='refinement'&&!phase){
      lane.refinement=chatRefinementPhase(event.content);
      const previous=entries.get(responseId);
      update(previous??{id:responseId,kind:'assistant',text:'',status:'pending',callId:lane.rootCallId});
     }
     if(!hidden){
     if(event.type==='artifact_progress'||event.type==='artifact_result_delta'){
      const agent=previousCall?.kind==='agent'?previousCall:parentId?entries.get(parentId):undefined;
      const owner=agent?.kind==='agent'?agent:entries.get(responseId);
      const before=owner?.artifacts?.find(ref=>ref.id===event.artifact_id&&ref.type===event.artifact_type);
      const ref=artifactStreamRef(event,serverId,before);
      if(!ref)continue;
      update({...owner,id:owner?.id??responseId,kind:owner?.kind??'assistant',text:owner?.text??'',status:owner?.status??'pending',
       artifacts:[...(owner?.artifacts??[]).filter(item=>item.id!==ref.id),ref]},true);
     }
     else if(event.type==='text_delta'&&typeof event.text==='string'){
      if(root){lane.refinement=undefined;appendText(timeline,event.text);}
      else {
       const body=agentTimelines.get(callId)??[];
       appendText(body,event.text);
       agentTimelines.set(callId,body);
      }
      const entryId=root?responseId:callId,previous=entries.get(entryId);update({...previous,id:entryId,kind:root?'assistant':'agent',name:previous?.name??(root?agentsById.get(send.agentId)?.name:'Called agent'),structuredPreview:undefined,text:(previous?.text??'')+event.text,status:'pending',callId:event.call_id??undefined,parentId},true);
     }else if(event.type==='tool_call_started'||event.type==='tool_call_completed'||rawCallEnd==='tool'||!root&&event.type==='raw'&&event.raw.type==='end'&&suppliedKind==='tool'){
      markCall(lane,callId,parentId);
      const started=event.type==='tool_call_started';
      const content=record(event.raw.content);
      const result=callResult(event.raw.content);
      const input=started?event.arguments:undefined;
      const name='name' in event?string(event.name):undefined;
      update({id:callId,kind:'tool',name:previousCall?.name??name??callName??'Tool',text:result!=null?json(result):'',input:input!=null?json(input):previousCall?.input,status:started?'pending':callStatus(content,metadata),parentId});
     }else if(event.type==='tool_progress'||event.type==='tool_result_delta'){
      markCall(lane,callId,parentId);
      const kind=suppliedKind??previousCall?.kind??'tool';
      const progressOutcome=kind==='tool'&&event.type==='tool_progress'?toolProgressOutcome(event.content,metadata):undefined;
      const status=progressOutcome??previousCall?.status??'pending';
      const name=kind==='agent'?callName??previousCall?.name??event.name??'Called agent':previousCall?.name??event.name??'Tool';
      update({...previousCall,id:callId,kind,name,text:previousCall?.text??'',status,parentId,startExpanded:kind==='agent'?(previousCall?.startExpanded||startExpanded(event.raw,metadata)):undefined,...(event.type==='tool_progress'?{progress:event.content,progressSeq:event.seq??undefined}:{partial:event.content})},true);
     }else if(event.type==='agent_started'&&root)update({...agentIdentity(event.raw,metadata),id:responseId,kind:'assistant',name:agentsById.get(send.agentId)?.name,text:entries.get(responseId)?.text??'',status:'pending',callId:event.call_id??undefined});
     else if(event.type==='subagent_started'||event.type==='agent_started'||!root&&event.type==='raw'&&event.raw.type==='start'&&suppliedKind==='agent'){
      markCall(lane,callId,parentId);
      if(!agentTimelines.has(callId))agentTimelines.set(callId,[]);
      const input='input' in event?event.input:record(event.raw.content).input;
      const name='subagent' in event?string(event.subagent):'agent' in event?string(event.agent):undefined;
      update({...previousCall,...agentIdentity(event.raw,metadata),id:callId,kind:'agent',name:callName??name??previousCall?.name??'Called agent',input:input!=null?json(input):previousCall?.input,text:previousCall?.text??'',status:'pending',parentId,rootCallId:lane.rootCallId,background:backgroundState(metadata,input,previousCall),startExpanded:previousCall?.startExpanded||startExpanded(event.raw,metadata)});
     }
     else if(event.type==='subagent_completed'||rawCallEnd==='agent'||!root&&event.type==='raw'&&event.raw.type==='end'&&suppliedKind==='agent'){
      markCall(lane,callId,parentId);
      const content=record(event.raw.content);
      const result=event.type==='subagent_completed'?event.result:content.result;
      const status=callStatus(content,metadata);
      const body=agentTimelines.get(callId);
      if(body&&result!=null)finishAgentTimeline(body,json(result));
      update({...previousCall,...agentIdentity(event.raw,metadata),id:callId,kind:'agent',name:previousCall?.name??callName??(event.type==='subagent_completed'?event.subagent:'Called agent'),text:result==null?previousCall?.text??'':json(result),status,parentId,progress:undefined,partial:undefined});
     }
     else if(event.type==='final_response'){
      const entryId=root?responseId:callId,previous=entries.get(entryId),text=typeof event.text==='string'?event.text:previous?.text??'';
      if(root){
       if(timeline.every(item=>item.kind==='text'||item.kind==='reasoning'))finishAgentTimeline(timeline,text);
       else appendFinalText(timeline,text);
      }
      else {
       markCall(lane,callId,parentId);
       const body=agentTimelines.get(callId);
       if(body)finishAgentTimeline(body,text);
      }
      update({...previous,id:entryId,kind:root?'assistant':'agent',name:previous?.name??(typeof event.agent==='string'?event.agent:agentsById.get(send.agentId)?.name),text,status:'completed',callId:event.call_id??undefined,parentId,progress:undefined,partial:undefined});
     }
     else if(event.type==='error'){
      const entryId=root?responseId:callId,previous=entries.get(entryId);
      const result=root?undefined:callResult(event.raw.content);
      if(!root)markCall(lane,callId,parentId);
      update({...previous,id:entryId,kind:previous?.kind??(root?'assistant':suppliedKind??'tool'),text:result!=null?json(result):previous?.text??'',status:root?'failed':callStatus(record(event.raw.content),metadata,true),callId:root?lane.rootCallId:previous?.callId,parentId,...chatFailure(event.raw.content)});
     }
     }
    }
    if(frame.terminal&&(!variants||frame.source==='conversation')){if(frame.source!=='conversation'&&frame.terminal_reason==='detached'&&!stopping&&!recovering){detached=true;recovering=true;}else terminal=true;break;}
   }if(!detached)break;recovering=true;flush();frames=recover();}}catch(error){

    if(!stopping&&!variants&&!send.signal.aborted&&(
     error instanceof ConversationTransportError||error instanceof IncompleteStreamError||
     error instanceof ConversationHttpError&&[500,502,503,504].includes(error.status_code)
    )){
     const receipt=await requestRun(sdk,serverId,send.messageId,send.signal);
     if(receipt?.conversation_id===serverId&&receipt.message_id===send.messageId&&receipt.done){
      return await snapshot(sdk,serverId,send.signal);
     }
    }
    if(!stopping&&(!variants||error instanceof ConversationHttpError))throw error;
   }finally{
    clearDraft();
    flush();
   }
   if(stopTask)await stopTask;
   if(stopping&&!stopped||!terminal&&!stopped&&!variants)throw Error('Response outcome is unknown.');
   return cancelledSnapshot??snapshot(sdk,serverId,send.signal);
   }catch(error){
    if(error instanceof ConversationHttpError&&error.status_code===409){
     const body=record(error.body),detail=record(body.detail);
     if(['turn_in_flight','duplicate_in_flight'].includes(String(detail.error_code??detail.code??body.error_code??body.code??body.error??body.detail))){
      if(pending.get(targetId)?.messageId===send.messageId)pending.delete(targetId);
      throw new ChatTurnInFlightError();
     }
    }
    if(error instanceof ChatSendRejectedError){creating.delete(id);if(pending.get(targetId)?.messageId===send.messageId)pending.delete(targetId);}
    throw error;
   }
  },
 };
}

async function savedFigure(ref:string, kind:string, data:Record<string,unknown>, readImage:()=>Promise<Blob>):Promise<CanvasEmbed>{
     const title=artifactText(data.title)??'';
     if(kind==='generated_image')return {kind:'image',title:title||'Generated image',file:await readImage()};
     if(kind==='kpi_card')return {kind:'kpis',title,data:metrics(data,title)};
     const dataset=kind==='chart' && typeof data.kind==='string' ? data.kind+'_chart' : kind;
     if(dataset && (kind==='chart'||kind==='table'||kind==='metric')){
      const view=dataset==='combo_chart'?combinedChart(ref,data,title)
       :isChatDatasetKind(dataset)?prepareSavedDatasetArtifact(ref,dataset,data as SavedDatasetContent):undefined;
      if(view?.state==='ready'&&view.presentation)return {...view.presentation,title};
     }
     throw Error('This artifact cannot be displayed as a figure.');
}
