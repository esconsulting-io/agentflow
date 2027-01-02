import type { IconSource } from '@es-agentflow/acorn-ui-core';
import {chatMessageQueue,maxQueuedChatMessages,queuedChatOrder,type QueuedChatMessage} from './chat-message-queue.js';
import type {BackgroundSubAgentTaskProjection as BackgroundSubAgentTask} from '@es-agentflow/sdk';
import {createChatInfoReader,type ChatDiagnostics,type ChatInfoAccess} from './chat-conversation-info.js';
import {createChatStatusPicker,directWorkTransitionsMs,type ChatRefinementPhase,type ChatStatusPicker} from './chat-work-status.js';
import type {CanvasEmbed,SlackHistoryLoadHandler,SlackHistorySendHandler,ContentGroupPresentation,GenericArtifactValue,ChatWorkspacePromptChip,ConversationReference,PlanChangeDetail,PlanChangeHandler,PlanChangeResult,QuestionFormAnswer,QuestionFormQuestion,ReportChartReceipt,ReportFormat} from '@es-agentflow/acorn-ui-elements';
import type {ChatApprovalReview} from './chat-approval-review.js';
import type {ChatMediaAdapter} from './chat-native-artifact.js';
import {inlineTrend} from './chat-visual-artifact.js';
import type {InlineTrend} from '@es-agentflow/acorn-ui-elements';
import {artifactFailure,artifactRecord,planProgress,readArtifactPlan} from './chat-artifact-data.js';
import {chatArtifactDefaultTitle} from './chat-artifact-presentation.js';
import type { ChatCheckpoint } from './chat-checkpoints.js';
import {artifactLabel,artifactReadError,readFailure,retryRead} from './read-recovery.js';
import {attentionKind,type ChatAttentionKind,type ChatAttentionMarker,type ChatAttentionReceipt} from './chat-attention.js';
import {backgroundActivity,backgroundReadError,backgroundTaskFor,type ChatBackgroundStop} from './chat-background-work.js';
import {questionSetArtifactType,type QuestionSetChatLink} from './chat-question-set.js';
import type {SetInput} from './evaluations/contracts.js';

export type { ConversationReference };
export type ReadConversationReference = (reference: ConversationReference, signal: AbortSignal) => Promise<{ title: string; content: string }>;

export interface ChatArtifactRef {
 displayMode?: 'inline'|'panel';
 actionState?:Record<string,unknown>;
 failureReason?:'cancelled'|'failed';
 planProgress?:{completed:number;total:number};
 id:string;type:string;title:string;state:'partial'|'ready'|'error';statusLabel?:string;progressLabel?:string;
 hasRenderablePayload?:boolean;resultSeq?:number;progressSeq?:number;
 questionSetDraft?:SetInput;
 update?:{conversationId:string;content:unknown;seq:number|null;artifactState?:Record<string,unknown>};
}

function retainArtifactMetadata(saved:ChatArtifactRef, previous:ChatArtifactRef, active:boolean):ChatArtifactRef{
 const currentResult=previous.resultSeq??previous.update?.seq??-1;
 const savedResult=saved.resultSeq??saved.update?.seq??-1;
 const defaultTitle=chatArtifactDefaultTitle(saved.type);
 const markerOnly=saved.title===defaultTitle&&saved.statusLabel===undefined;
 const keepResult=currentResult>savedResult&&(active||savedResult>=0||Boolean(saved.update)||markerOnly);
 const result=keepResult?{
  ...saved,title:previous.title,statusLabel:previous.statusLabel,resultSeq:previous.resultSeq,update:previous.update,
 }:savedResult<0&&currentResult>=0?{
  ...saved,title:saved.title===defaultTitle?previous.title:saved.title,
  statusLabel:saved.statusLabel??previous.statusLabel,
 }:saved;
 const savedProgressFloor=Object.hasOwn(saved.update?.artifactState??{},'status_label')
  ?Math.max(saved.progressSeq??-1,savedResult):saved.progressSeq??-1;
 const keepProgress=active&&(previous.progressSeq??-1)>savedProgressFloor;
 const state=active&&saved.state==='partial'&&previous.state!=='partial'&&
  Math.max(savedResult,saved.progressSeq??-1)<=Math.max(currentResult,previous.progressSeq??-1)?previous.state:saved.state;
 return {...result,title:result.title===defaultTitle?previous.title:result.title,state,...(keepProgress&&{progressLabel:previous.progressLabel,progressSeq:previous.progressSeq})};
}
export interface EmailAttachmentEdit {
 readonly keep: readonly number[];
 readonly add: readonly File[];
}
export interface ChatArtifact {
 id:string;type:string;title:string;content:unknown;generating:boolean;renderSpec?:unknown;mdxSource?:string|null;
 workbookRevision?:string;
 saveWorkbook?:(changes:{title:string;sheets:Record<string,unknown>[];edit?:object},signal:AbortSignal,accepted?:(revision:string,content?:unknown)=>void,expectedRevision?:string)=>Promise<void>;
 saveWorkItemDraft?:(changes:{subject:string;details:string;dueDate:string;assignees:string;relatedRecord:string;priority:string},signal:AbortSignal)=>Promise<void>;
 resolveFigure?:(ref:string,signal:AbortSignal)=>Promise<CanvasEmbed>;
 saveInvitationDraft?:(changes:{title:string;recipients:string;agenda:string;date:string;endDate:string;start:string;end:string;timeZone:string},signal:AbortSignal)=>Promise<void>;
 loadMessageThread?:SlackHistoryLoadHandler;
 sendMessageReply?:SlackHistorySendHandler;
 replyToEmail?:(messageId:string)=>void;
 archiveEmailThread?:()=>void;
 saveEmailDraft?:(changes:Partial<Record<'to'|'cc'|'bcc'|'subject'|'body',string>>,signal:AbortSignal,files?:EmailAttachmentEdit)=>Promise<void>;
 reviewRendererDraft?:(action:{kind:'create'|'discard'}|{kind:'save';content:Record<string,unknown>},signal:AbortSignal)=>Promise<void>;
 reviewResourceDraft?:ChatArtifact["reviewAgentDraft"];
 reviewAgentDraft?:(action:{kind:'create'|'discard'}|{kind:'save';definition:Record<string,unknown>},signal:AbortSignal)=>Promise<void>;
 submitForm?:GenericArtifactValue['submitForm'];
 loadFile?:GenericArtifactValue['loadFile'];
 saveValue?:GenericArtifactValue['saveValue'];
 artifactState?:Record<string,unknown>;media?:ChatMediaAdapter;
 download?:(format:ReportFormat|'xlsx'|undefined, signal:AbortSignal)=>Promise<Blob>;
 reportImages?:{
  upload:(image:Blob, index:number, signal:AbortSignal)=>Promise<string>;
  persist:(charts:readonly ReportChartReceipt[], signal:AbortSignal)=>Promise<void>;
 };
}
export interface ChatArtifactSelection {
 ref:ChatArtifactRef;status:'loading'|'ready'|'error';value:ChatArtifact|null;streamSeq?:number;
 failure?:{message:string;retryable:boolean;retrying?:boolean};
 changePlan?:PlanChangeHandler;release?:()=>void;
}
export type ChatAnswers = Record<string,QuestionFormAnswer>;
export type ChatInteraction =
 | {type:'approval';requestId:string;toolCallId?:string;tool:string;description?:string;parameters?:string;review?:ChatApprovalReview;state:'open'|'approved'|'denied'|'expired'|'cancelled'|'bypassed'|'unavailable'}
 | {type:'question';requestId:string;toolCallId?:string;questions:readonly QuestionFormQuestion[];state:'open'|'answered'|'skipped'|'unavailable';answers?:ChatAnswers};
export type ChatInteractionResponse = {type:'approval';decision:'approved'|'denied'}|{type:'question';answers:ChatAnswers};
export type ChatInteractionSubmission = 'sending'|'submitted'|'unconfirmed'|'error';
export interface ChatLayout { readonly start: number; readonly presentation: ContentGroupPresentation }
export type ChatTurnItem = {kind:'text';text:string}|{kind:'artifact';id:string;layout?:ChatLayout}|{kind:'reasoning';id:string;text:string;source?:string}|{kind:'call';callId:string}|{kind:'interaction';id:string}|{kind:'checkpoint';entry:ChatEntry}|{kind:'exchange';id:string;direction:'sent'|'received';author:string;text:string;awaitingReply:boolean};
export type ChatMessageFeedback = 'thumbs_up' | 'thumbs_down' | null;
export interface ChatMessageAttachment {
 id:string; name:string; mimeType?:string; sizeBytes?:number; localFile?:Blob;
}
export interface ChatSavedCsv {
 id:string; name:string; sizeBytes:number;
}
export interface SavedChatMessage {

 triggerSeedPartId?: string;
 timestamp?: string;
 requestUserId?: string;
 feedback?: ChatMessageFeedback;
 feedbackAvailable?: boolean;
 replayText?: string;
 replayModel?: string;
 attachmentIds?: readonly string[];
 knowledgeBases?: readonly string[];
 mentions?: readonly ChatMentionReference[];
}
export interface ChatEntry {
 structuredPreview?:string;
 canRetry?:boolean;
 id:string; kind:'user'|'assistant'|'tool'|'agent'|'notice'|'interaction'; text:string;
 status:'pending'|'completed'|'cancelled'|'failed'; name?:string; agentId?:string; agentIcon?:string; agentKey?:string; callId?:string; parentId?:string; input?:string; error?:string;artifacts?:ChatArtifactRef[];progress?:Record<string,unknown>;partial?:Record<string,unknown>;
 timeline?:readonly ChatTurnItem[]; viewId?:string; refinement?:ChatRefinementPhase; startExpanded?:boolean; interaction?:ChatInteraction;
 model?:ChatTurnModel; checkpoint?:ChatCheckpoint;
 savedMessage?: SavedChatMessage;
 attachments?: readonly ChatMessageAttachment[];
 comparison?: { groupId: string; index: number; temperature?: number; recommended?: boolean };
 background?:'queued'|'running'; rootCallId?:string;
}
export interface SavedChatReply {phase?:'working'|'waiting';runId?:string;rootCallId?:string;}
export interface ChatSummary {id:string;title:string;agentId:string;agentName:string;defaultModel?:string;canSend:boolean;canSwitchAgent?:boolean;active:boolean;foreground?:boolean;savedReply?:SavedChatReply;attentionStatus?:ChatAttentionKind|null;goalCheckpoint?:ChatEntry;}
export interface ChatSnapshot {conversation:ChatSummary;entries:ChatEntry[];unsentText?:string;infoAccess?:ChatInfoAccess;attentionMarkers?:readonly ChatAttentionMarker[];backgroundTasks?:readonly BackgroundSubAgentTask[]|null;}
export type ChatAttentionDismiss = {kind:'artifact'|'banner';markerIds:readonly string[]};
export interface ChatGoalDetails {objective:string;status:string;summary:string|null;criteria:readonly {id:string;title:string;status:string}[];}
export interface ChatAgentChoice {id:string;name:string;defaultModel?:string;defaultReasoningEffort?:string;promptChips?:readonly ChatWorkspacePromptChip[];}
export interface ChatPage {conversations:ChatSummary[];nextCursor:string|null;agent:ChatAgentChoice|null;agents?:readonly ChatAgentChoice[];loadInitial?:(id:string,signal:AbortSignal)=>Promise<ChatSnapshot>;}
export interface ChatMentionReference {ref_system:string;ref_type:string;ref_id:string;label:string;metadata?:Record<string,unknown>;}
export type ChatMentionTarget = { mentionType?: string } & (
 | {kind:'attachment';id:string}
 | {kind:'knowledge-base';id:string}
 | {kind:'context';reference:ChatMentionReference});
export interface ChatMentionChoice {
 value:string;label:string;description?:string;group?:string;target:ChatMentionTarget;
}
export interface ChatMentionSearch {choices:readonly ChatMentionChoice[];partial?:boolean;}

export function previousTurnModel(entries: readonly ChatEntry[]): ChatTurnModel | undefined {
 for(let i=entries.length-1;i>=0;i--){
  const entry=entries[i];
  if(entry?.kind==='assistant'&&entry.model&&!entry.savedMessage?.triggerSeedPartId&&!entry.comparison)return entry.model;
 }
 return undefined;
}

export interface ChatTurnModel {id:string;reasoningEffort?:string;}
export interface ChatModelChange {from:ChatTurnModel;to:ChatTurnModel;text:string;provider?:string;}
export type ChatComparisonVariants = readonly [
 {model?: string; temperature: number}, {model?: string; temperature: number},
];
export function chatResponseId(messageId: string, index = 0) {
 return messageId+':response'+(index ? ':'+index : '');
}
export const pendingComparisonId = (messageId: string) => messageId+':comparison';
export interface ChatTurnSettings {
 model?:string; reasoningEffort?:string; turnModel?:ChatTurnModel; modelChange?:ChatModelChange;
 attachmentIds?:readonly string[]; mentions?:readonly ChatMentionReference[]; knowledgeBases?:readonly string[];
 attachments?:readonly ChatMessageAttachment[];
 responseVariants?:ChatComparisonVariants;
}

export type ChatSessionContext = Readonly<Record<string, unknown>>;

export interface LiveChatSurfaceDefaults {

 sessionContext?: () => ChatSessionContext | undefined;

 defaultAgentId?: () => string | undefined;
}
export interface ChatSendOptions {messageId:string;agentId:string;create:boolean;queued?:boolean;switchFromAgentId?:string;regenerateAfter?:string;signal:AbortSignal;onAccepted?:()=>void;settings?:ChatTurnSettings;sessionContext?:ChatSessionContext;}
type ChatSubmissionStarted = (messageId: string) => void | (() => void);
export interface ChatModelChoice {id:string;name:string;provider?:string;disabledReason?:string;reasoningEfforts:readonly string[];}
export interface ChatFileReceipt {id:string;name:string;size:number;status:'ready'|'processing'|'unavailable';reason?:string;}
export interface ChatFilePolicy {maxBytes:number;maxCount:number;}
export interface ChatLoadError {

 message:string;
 retryable:boolean;
}
interface ArtifactPlacement {
 default_status?:string;
 in_progress_status?:string;
 stateActions?:readonly string[];
 display_mode:'panel'|'inline';
 auto_open:'never'|'on_start'|'on_progress'|'on_output'|'on_complete';
}
type ArtifactTypes = ReadonlyMap<string, ArtifactPlacement>;

function shouldOpenPanel(policy:ArtifactPlacement|undefined,ref:ChatArtifactRef){
 if(ref.displayMode||policy?.display_mode!=='panel'||policy.auto_open==='never'||ref.state==='error')return false;
 if(ref.state==='ready')return true;
 switch(policy.auto_open){
  case 'on_start':return true;
  case 'on_progress':return ref.progressSeq!==undefined;
  case 'on_output':return Boolean(ref.update);
  case 'on_complete':return false;
 }
}

export interface ChatRepository {
 agentIcon?(agentId:string|undefined,name:string|undefined,icon:string|undefined,refresh:()=>void):IconSource|undefined;
 artifactTypes?():Promise<ArtifactTypes>;
 queueScope?:()=>string|null;
 key:string;
 canTestInAgentLab?:boolean;
 list(signal:AbortSignal,cursor?:string|null,options?:{history?:boolean}):Promise<ChatPage>;
 searchSavedPage?(signal:AbortSignal,title:string,attention?:ChatAttentionKind,cursor?:string|null):Promise<Pick<ChatPage,'conversations'|'nextCursor'>>;
 listSavedConversations?(signal:AbortSignal):Promise<readonly ChatSummary[]>;
 load(id:string,signal:AbortSignal):Promise<ChatSnapshot>;

 describeLoadError?(error:unknown):ChatLoadError|undefined;
 info?(id:string,signal:AbortSignal):Promise<ChatDiagnostics|null>;
 followSaved?(id:string,signal:AbortSignal):AsyncIterable<ChatSnapshot>;
 watchBackground?(id:string,signal:AbortSignal):AsyncIterable<ChatSnapshot>;
 listBackground?(id:string,signal:AbortSignal):Promise<readonly BackgroundSubAgentTask[]|null>;
 cancelBackground?(taskId:string,signal:AbortSignal):Promise<'requested'|'cancelled'>;
 goal?(conversationId:string,signal:AbortSignal):Promise<ChatGoalDetails>;
 readAttention?(id:string,signal:AbortSignal):Promise<readonly ChatAttentionMarker[]>;
 dismissAttention?(id:string,action:ChatAttentionDismiss,signal:AbortSignal):Promise<readonly ChatAttentionReceipt[]>;
 artifact?(conversationId:string,id:string,signal:AbortSignal,onWrite?:(action?:'save'|'call'|'form')=>void):Promise<ChatArtifact>;
 questionSets?:{
  readLink(conversationId:string,artifactId:string,signal:AbortSignal):Promise<QuestionSetChatLink>;
  saveLink(conversationId:string,artifactId:string,setId:string,signal:AbortSignal):Promise<void>;
 };
 changePlan?(conversationId:string,id:string,detail:PlanChangeDetail,signal:AbortSignal):Promise<PlanChangeResult>;
 models?(signal:AbortSignal):Promise<readonly ChatModelChoice[]>;
 mentions?(agentId:string,query:string,signal:AbortSignal,trigger?:'/',onProgress?:(choices:readonly ChatMentionChoice[])=>void):Promise<ChatMentionSearch | readonly ChatMentionChoice[]>;
 readReference?: ReadConversationReference;
 resolveMentions?(references:readonly ConversationReference[],signal:AbortSignal):Promise<ReadonlyMap<string,string>>;
 files?:{
  policy(signal:AbortSignal):Promise<ChatFilePolicy>;
  upload(file:File,owner:{agentId?:string;conversationId?:string},signal:AbortSignal):Promise<ChatFileReceipt>;
  status(id:string,agentId:string|undefined,signal:AbortSignal):Promise<ChatFileReceipt>;
  downloadFromMessage?(messageId:string,file:ChatMessageAttachment,signal:AbortSignal):Promise<Blob>;
  listSavedCsv?(conversationId:string,signal:AbortSignal):Promise<readonly ChatSavedCsv[]>;
  downloadSavedCsv?(conversationId:string,file:ChatSavedCsv,signal:AbortSignal):Promise<Blob>;
 };
 cancel?(id:string,runId:string,signal:AbortSignal):Promise<ChatSnapshot>;
 respondToInteraction?(interaction:ChatInteraction,response:ChatInteractionResponse,signal:AbortSignal):Promise<void|'answered'|'skipped'>;
 messageFeedback?(conversationId:string,messageId:string,feedback:ChatMessageFeedback,signal:AbortSignal):Promise<void>;
 deleteFromMessage?(conversationId:string,messageId:string,signal:AbortSignal):Promise<ChatSnapshot>;
 renameConversation?(conversationId:string,title:string,signal:AbortSignal):Promise<void>;
 archiveConversation?(conversationId:string,signal:AbortSignal):Promise<void>;
 deleteConversation?(conversationId:string,signal:AbortSignal):Promise<void>;
 selectComparison?(conversationId:string,rootCallId:string,signal:AbortSignal):Promise<ChatSnapshot>;
 recommendComparison?(agentId:string,prompt:string,candidates:string[],signal:AbortSignal):Promise<number>;
 send(id:string,text:string,options:ChatSendOptions,publish:(entry:ChatEntry)=>void,control:(stop:()=>Promise<void>,conversation?:ChatSummary)=>void,replace?:(snapshot:ChatSnapshot)=>void):Promise<ChatSnapshot>;
 retire():void;
}
const sessionChangedMessage = 'The Chat session changed. Sign in again.';
export class ChatSessionChangedError extends Error {constructor(){super(sessionChangedMessage);}}
export class ChatSendRejectedError extends Error {constructor(){super('The message could not be sent. Your draft has been retained.');}}
export class ChatTurnInFlightError extends Error {
 readonly conversation?:ChatSummary;
 constructor(conversation?:ChatSummary){super('Another response is in progress.');this.conversation=conversation;}
}
export interface LiveChatConversation extends ChatSummary {

 artifactTypes?:ArtifactTypes;
 artifactRevisions?:Map<string,string>;
 inlineTrends?:Map<string,{revision?:string;value:InlineTrend}>;
 queue:QueuedChatMessage[];
 queueFeedback?:{message:string;tone?:'neutral'|'critical'};
 queueDispatchId?:string;
 interrupting?:boolean;
 backgroundTasks?:readonly BackgroundSubAgentTask[];
 backgroundStops?:Map<string,ChatBackgroundStop>;
 canStopBackground?:boolean;
 viewId:string;draft:string;entries:ChatEntry[];persisted:boolean;loading:boolean;revalidating:boolean;busy:boolean;stopping:boolean;uncertain:boolean;error:string;artifact:ChatArtifactSelection|null;
 errorRetryable?:boolean;
 infoAccess?:ChatInfoAccess;
 selectedAgent?:ChatAgentChoice;
 workStartedAt?:number;
 interactionSubmissions?:Map<string,ChatInteractionSubmission>;
 attentionMarkers?:readonly ChatAttentionMarker[];
 attentionPending?:readonly string[];
 attentionError?:'rejected'|'unconfirmed';
 messageMutation?: 'feedback' | 'delete' | 'comparison';
 pickWorkStatus:ChatStatusPicker;
}

export function chatTurnAgent(conversation:LiveChatConversation):ChatAgentChoice {
 return conversation.selectedAgent ?? {id:conversation.agentId,name:conversation.agentName,defaultModel:conversation.defaultModel};
}

export function canSelectChatAgent(conversation:LiveChatConversation):boolean {
 return canChangeChatHistory(conversation)&&(!conversation.persisted||Boolean(conversation.canSwitchAgent));
}

export function canChangeChatHistory(conversation: LiveChatConversation): boolean {
 const {canSend,active,busy,loading,revalidating,stopping,uncertain,messageMutation,interrupting}=conversation;
 return canSend&&!active&&!busy&&!loading&&!revalidating&&!stopping&&!uncertain&&!messageMutation&&!interrupting;
}

function hasOpenQuestion(entry: ChatEntry): boolean {
 return entry.interaction?.type === 'question' && entry.interaction.state === 'open';
}

// A question can be answered in another client long after its turn has finished.
function needsIdleUpdates(entry: ChatEntry): boolean {
 return !!entry.background || hasOpenQuestion(entry);
}

export function chatProcessing(conversation:LiveChatConversation):boolean {
 return conversation.busy||conversation.active&&conversation.foreground!==false;
}

export function canSubmitChatDraft(conversation:LiveChatConversation):boolean {
 const {canSend,loading,revalidating,stopping,uncertain,messageMutation,busy,persisted,interrupting}=conversation;
 return canSend&&!loading&&!revalidating&&!stopping&&!uncertain&&!messageMutation&&!interrupting&&(!busy||persisted);
}

function setConversationError(conversation:LiveChatConversation,message:string,retryable=true){
 conversation.error=message;
 conversation.errorRetryable=retryable;
}

export function responsePrompt(conversation: LiveChatConversation, response: ChatEntry) {
 const promptId=response.savedMessage?.requestUserId;
 if(!promptId)return;
 return conversation.entries.slice(0,conversation.entries.indexOf(response))
  .find(entry=>entry.kind==='user'&&entry.id===promptId&&entry.savedMessage);
}

export function createLiveChat(repository:ChatRepository,changed:()=>void,id:()=>string=()=>crypto.randomUUID(),settled:()=>Promise<unknown>=()=>Promise.resolve(),hasStagedFiles?:(conversation:LiveChatConversation)=>boolean,surface:LiveChatSurfaceDefaults={}){
 const sessions=new Map<string,LiveChatConversation>(),requests=new Set<AbortController>(),controls=new Map<LiveChatConversation,()=>Promise<void>>();
 let chatAgents:NonNullable<ChatPage['agents']>=[];
 const stops=new Map<LiveChatConversation,{promise:Promise<void>;resolve:()=>void}>();
 const turns=new WeakMap<LiveChatConversation,Promise<void>>();
 const queueDrains=new WeakMap<LiveChatConversation,{replayId?:string}>();
 const queueConflictChecks=new WeakMap<LiveChatConversation,{id:string;count:number}>();
 const queueLifetime=new AbortController();
 const unsavedQueue=new WeakMap<LiveChatConversation,Set<string>>();
 const queueFeedbackTimers=new Map<LiveChatConversation,ReturnType<typeof setTimeout>>();
 const sendRequests=new Map<LiveChatConversation,AbortController>();
 const savedStopRequests=new Set<AbortController>();
 const artifactLoading=new WeakSet<ChatArtifactSelection>(),artifactRefreshAgain=new WeakSet<ChatArtifactSelection>();
 const loadedHistory=new WeakSet<LiveChatConversation>();
 const resolvedAttention=new WeakMap<LiveChatConversation,Map<string,number>>();
 const attentionReadOrder=new WeakMap<LiveChatConversation,number>();
 let reading:{conversation:LiveChatConversation;controller:AbortController}|undefined;
 let following:AbortController|undefined;
 let alive=true,listRequest:AbortController|undefined,leaveAction:(()=>void)|undefined;
 const loadedHistoryCursors = new Set<string>();
 const state:{status:'loading'|'ready'|'error';error:string;conversations:ChatSummary[];activeId:string|null;nextCursor:string|null;loadingMore:boolean;loadMoreFailed:boolean;agent:ChatPage['agent'];leaveOpen:boolean}={status:'loading',error:'',conversations:[],activeId:null,nextCursor:null,loadingMore:false,loadMoreFailed:false,agent:null,leaveOpen:false};
 const search:{query:string;attention?:ChatAttentionKind;status:'ready'|'loading'|'error';saved:readonly ChatSummary[]}={query:'',status:'ready',saved:[]};
 let searchCursor:string|null=null;
 const searchCursors=new Set<string>();
 const searching=()=>Boolean(search.query.trim()||search.attention);
 let searchRequest:AbortController|undefined;
 let mutationEpoch=0;
 const conversationVersions=new WeakMap<LiveChatConversation,number>();
 const prefetchTtlMs=15_000;
 type PrefetchEntry={at:number;controller?:AbortController;promise?:Promise<ChatSnapshot>;snapshot?:ChatSnapshot};
 const prefetches=new Map<string,PrefetchEntry>();
 function clearPrefetches(){
  for(const entry of prefetches.values())entry.controller?.abort();
  prefetches.clear();
 }
 function invalidatePrefetch(key:string){
  const entry=prefetches.get(key);
  if(!entry)return;
  entry.controller?.abort();
  prefetches.delete(key);
 }
 const bumpConversation=(target:LiveChatConversation)=>conversationVersions.set(target,(conversationVersions.get(target)??0)+1);
 const notify=(target?:LiveChatConversation)=>{if(target)bumpConversation(target);else mutationEpoch++;if(alive)changed();};
 const info=createChatInfoReader(repository.info?.bind(repository),notify,sessionChanged);
 globalThis.addEventListener?.('storage',event=>{
  const value=active();
  if(!value||!queueStore(value)?.matches(event.key))return;
  restoreQueue(value);
  notify();
  void drainQueue(value);
 },{signal:queueLifetime.signal});
 function clearSearch(query=''){
  searchCursor=null;
  searchCursors.clear();
  searchRequest?.abort();
  searchRequest=undefined;
  Object.assign(search,{query,attention:undefined,status:'ready',saved:[]});
 }
 function sessionChanged(reason:unknown){if(!(reason instanceof ChatSessionChangedError))return false;clearPrefetches();info.close();stopFollowing();stopReading();clearSearch();for(const request of requests)request.abort();for(const value of sessions.values())value.artifact?.release?.();sessions.clear();state.activeId=null;state.conversations=[];state.agent=null;state.nextCursor=null;state.status='error';state.error=sessionChangedMessage;notify();return true;}
 function describeLoadFailure(reason:unknown):ChatLoadError|undefined{
  try{
   const failure=repository.describeLoadError?.(reason);
   if(!failure)return;
   const {message,retryable}=failure;
   if(typeof message!=='string'||typeof retryable!=='boolean')return;
   const copy=message.trim();
   if(copy)return {message:copy,retryable};
  }catch{

  }
 }
 async function readForSession<T>(signal:AbortSignal,read:()=>Promise<T>){
  try{return await read();}
  catch(reason){
   if(alive&&!signal.aborted)sessionChanged(reason);
   throw reason;
  }
 }
 function visibleConversations(){
  const query=search.query.trim().toLocaleLowerCase();
  const summaries=searching()?search.saved:state.conversations;
  return summaries.filter(summary=>repository.searchSavedPage||!query||summary.title.toLocaleLowerCase().includes(query)).map(summary=>{
   const markers=sessions.get(summary.id)?.attentionMarkers;
   return markers?{...summary,attentionStatus:attentionKind(markers)}:summary;
  }).filter(summary=>!search.attention||summary.attentionStatus===search.attention);
 }
 async function loadSearch(more=false){
  const page=repository.searchSavedPage?.bind(repository);
  if(more&&!searchCursor)return;
  const read=repository.listSavedConversations?.bind(repository);
  if(!alive||(!read&&!page)||!searching()||searchRequest)return;
  const token=searchRequest=new AbortController();
  if(!more)search.status='loading';
  notify();
  try{
   const result=page?await retryRead(signal=>page(signal,search.query.trim(),search.attention,more?searchCursor:null),token.signal):null;
   const saved=result?.conversations??await retryRead(read!,token.signal);
   if(alive&&searchRequest===token&&!token.signal.aborted){
    if(result?.nextCursor){
     if(searchCursors.has(result.nextCursor))throw Error('Conversation search repeated a cursor.');
     searchCursors.add(result.nextCursor);
    }
    searchCursor=result?.nextCursor??null;
    search.saved=more?[...new Map([...search.saved,...saved].map(item=>[item.id,item])).values()]:saved;
    search.status='ready';
    for(const item of saved)if(item.active)invalidatePrefetch(item.id);
   }
  }catch(reason){
   if(alive&&searchRequest===token&&!token.signal.aborted&&!sessionChanged(reason))search.status='error';
  }finally{
   if(searchRequest===token){searchRequest=undefined;notify();}
  }
 }
 function searchConversations(query:string,attention?:ChatAttentionKind){
  const wasSearching=searching();
  if(!query.trim()&&!attention){clearSearch(query);notify();return;}
  if(repository.searchSavedPage)clearSearch();
  search.query=query;
  search.attention=attention;
  if(!wasSearching||repository.searchSavedPage)return loadSearch();
  notify();
 }
 const active=()=>state.activeId?sessions.get(state.activeId)??null:null;
 const valid=(value:LiveChatConversation,token:{signal:AbortSignal})=>alive&&!token.signal.aborted&&sessions.get(value.id)===value;
 function queueStore(value:LiveChatConversation){
  const scope=repository.queueScope?.();
  return scope&&value.persisted?chatMessageQueue(scope,value.id):undefined;
 }
 function queueFeedback(value:LiveChatConversation,message:string,tone:'neutral'|'critical'='neutral',duration=1800){
  clearTimeout(queueFeedbackTimers.get(value));
  value.queueFeedback={message,tone};
  queueFeedbackTimers.set(value,setTimeout(()=>{
   queueFeedbackTimers.delete(value);
   value.queueFeedback=undefined;
   notify();
  },duration));
  notify();
 }
 function saveQueued(value:LiveChatConversation,item:QueuedChatMessage){
  const store=queueStore(value);
  if(!store)return !repository.queueScope;
  try{
   store.save(item);
   unsavedQueue.get(value)?.delete(item.id);
   return true;
  }catch{return false;}
 }
 function keepUnsavedQueueItem(value:LiveChatConversation,id:string){
  const ids=unsavedQueue.get(value)??new Set();
  ids.add(id);
  unsavedQueue.set(value,ids);
 }
 function removeQueued(value:LiveChatConversation,id:string){
  value.queue=value.queue.filter(item=>item.id!==id);
  if(queueConflictChecks.get(value)?.id===id)queueConflictChecks.delete(value);
  unsavedQueue.get(value)?.delete(id);
  try{queueStore(value)?.remove(id);}
  catch{queueFeedback(value,'Message sent. Its saved retry could not be cleared.','critical',8000);}
 }
 function restoreQueue(value:LiveChatConversation){
  const store=queueStore(value);
  if(!store||!value.canSend||!loadedHistory.has(value))return;
  try{
   const local=new Map(value.queue.map(item=>[item.id,item]));
   const admitted=new Set(value.entries.filter(entry=>entry.kind==='user'&&entry.savedMessage).map(entry=>entry.id));
   const restored=store.load().flatMap(item=>{
    if(admitted.has(item.id)){removeQueued(value,item.id);return [];}
    const existing=local.get(item.id);
    if(item.id===value.queueDispatchId||unsavedQueue.get(value)?.has(item.id))return existing?[existing]:[];
    return [{...item,settings:existing?.settings??item.settings}];
   });
   const restoredIds=new Set(restored.map(item=>item.id));
   value.queue=[...restored,...value.queue.filter(item=>!restoredIds.has(item.id)&&
    (item.id===value.queueDispatchId||unsavedQueue.get(value)?.has(item.id)))].sort(queuedChatOrder);
  }catch{return;}
 }
 function enqueue(value:LiveChatConversation,item:QueuedChatMessage,accepted?:()=>void){
  restoreQueue(value);
  if(value.queue.length>=maxQueuedChatMessages){
   queueFeedback(value,'Message queue is full','critical',3000);
   return false;
  }
  if(!saveQueued(value,item)){
   queueFeedback(value,'Could not queue message. Please try again.','critical',4000);
   return false;
  }
  value.queue.push(item);
  accepted?.();
  queueFeedback(value,'Message queued');
  return true;
 }
 function pauseQueue(value:LiveChatConversation){
  restoreQueue(value);
  let saved=true;
  for(const item of value.queue)if(!pauseQueuedItem(value,item))saved=false;
  if(!saved)queueFeedback(value,'Pending messages are paused here, but the pause could not be saved. Keep this chat open.','critical',8000);
  notify();
 }
 function pauseQueuedItem(value:LiveChatConversation,item:QueuedChatMessage){
  delete item.dispatching;
  item.paused=true;
  const saved=saveQueued(value,item);
  if(!saved)keepUnsavedQueueItem(value,item.id);
  return saved;
 }
 function restoreUnadmittedQueueItem(value:LiveChatConversation,item:QueuedChatMessage,stopRequested:boolean){
  const store=queueStore(value);
  let mayRetry=!stopRequested;
  if(store){
   try{
    const saved=store.load().find(queued=>queued.id===item.id);
    if(!saved&&!unsavedQueue.get(value)?.has(item.id)){removeQueued(value,item.id);return;}
    mayRetry=mayRetry&&saved?.dispatching===true;
   }catch{mayRetry=false;}
  }
  delete item.dispatching;
  item.paused=!mayRetry;
  if(!saveQueued(value,item))pauseQueuedItem(value,item);
 }
 function checkQueueAfterConflict(value:LiveChatConversation,id:string){
  if(chatProcessing(value)){queueConflictChecks.delete(value);return;}
  const item=value.queue.find(entry=>entry.id===id);
  if(!item||item.paused)return;
  const previous=queueConflictChecks.get(value);
  const count=previous?.id===id?previous.count+1:1;
  queueConflictChecks.set(value,{id,count});
  if(count>3){
   pauseQueuedItem(value,item);
   queueFeedback(value,'Could not confirm that the chat is ready. Use Replay to retry.','critical',8000);
   return;
  }
  setTimeout(()=>{
   if(alive&&active()===value&&value.errorRetryable!==false&&canSubmitChatDraft(value)&&!chatProcessing(value))void read(value,true);
  },1000);
 }
 function adopt(value:LiveChatConversation,summary:ChatSummary){
  const old=value.id;
  invalidatePrefetch(old);
  if(summary.id!==old)invalidatePrefetch(summary.id);
  const newlySaved=!value.persisted;
  if(old!==summary.id){sessions.delete(old);sessions.set(summary.id,value);if(state.activeId===old)state.activeId=summary.id;}
  Object.assign(value,summary,{persisted:true,foreground:summary.foreground,savedReply:summary.savedReply,goalCheckpoint:summary.goalCheckpoint});
  if(newlySaved&&value.queue.length){
   let saved=true;
   for(const item of value.queue)if(!saveQueued(value,item)){
    saved=false;
    keepUnsavedQueueItem(value,item.id);
   }
   if(!saved)queueFeedback(value,'Queued messages will not survive a reload.','critical',8000);
  }
  if(value.selectedAgent?.id===summary.agentId)value.selectedAgent=undefined;
  const index=state.conversations.findIndex(x=>x.id===old);
  if(index<0)state.conversations.unshift(summary);else state.conversations[index]=summary;
  const searchIndex=search.saved.findIndex(item=>item.id===old);
  if(searchIndex>=0){
   const saved=[...search.saved];
   saved[searchIndex]=summary;
   search.saved=saved;
  }
 }
 function acceptAttention(value:LiveChatConversation,markers:readonly ChatAttentionMarker[]){
  const resolved=resolvedAttention.get(value);
  const previous=new Map(value.attentionMarkers?.map(marker=>[marker.id,marker]));
  value.attentionMarkers=markers.flatMap(marker=>{
   if(marker.version<=(resolved?.get(marker.id)??-Infinity))return [];
   const saved=previous.get(marker.id);
   return [saved&&saved.version>marker.version?saved:marker];
  });
 }
 async function refreshAttention(value:LiveChatConversation,signal:AbortSignal){
  if(!repository.readAttention)return;
  const order=(attentionReadOrder.get(value)??0)+1;
  attentionReadOrder.set(value,order);
  const before=value.attentionMarkers;
  const markers=await retryRead(attempt=>repository.readAttention!(value.id,attempt),signal);
  if(alive&&!signal.aborted&&sessions.get(value.id)===value&&value.attentionMarkers===before&&attentionReadOrder.get(value)===order)acceptAttention(value,markers);
 }
 async function refreshAfterArtifactWrite(value:LiveChatConversation){
  if(!alive||sessions.get(value.id)!==value||!repository.readAttention)return;
  const token=new AbortController();requests.add(token);
  try{await refreshAttention(value,token.signal);}
  catch(reason){if(valid(value,token))sessionChanged(reason);}
  finally{requests.delete(token);if(valid(value,token))notify();}
 }
 function readArtifact(value:LiveChatConversation,artifactId:string,signal:AbortSignal){
  if(!repository.artifact||!valid(value,{signal}))throw Error('The artifact is no longer available.');
  const revision=value.artifactRevisions?.get(artifactId);
  return repository.artifact(value.id,artifactId,signal,action=>{
   function refreshBody(){
    if(value.artifact?.ref.id===artifactId)refreshArtifact(value);
    else {
     (value.artifactRevisions??=new Map()).set(artifactId,id());
     notify(value);
    }
   }
   if(action==='save')refreshBody();
   if((action==='form'||action==='call')&&active()===value){
    stopFollowing();
    void followSaved(value,true).then(()=>{
     if(action==='call'&&active()===value)refreshBody();
    });
   }
   void refreshAfterArtifactWrite(value);
  }).then(source=>{
   if(source.type==='sparkline'&&source.id===artifactId&&valid(value,{signal})&&revision===value.artifactRevisions?.get(artifactId)){
    const trend=inlineTrend(source);
    if(trend){
     (value.inlineTrends??=new Map()).set(artifactId,{revision,value:trend});
     notify(value);
    }
   }
   return source;
  });
 }
 async function dismissAttention(action:ChatAttentionDismiss){
  const value=active();
  const current=value?.attentionMarkers?.filter(marker=>marker.artifact&&action.markerIds.includes(marker.id))??[];
  if(!value?.canSend||value.loading||value.attentionPending||value.attentionError==='unconfirmed'||!current.length||!repository.dismissAttention)return;
  if(action.kind==='artifact'&&current.length!==1)return;
  const token=new AbortController();
  requests.add(token);
  invalidatePrefetch(value.id);
  value.attentionPending=current.map(marker=>marker.id);
  value.attentionError=undefined;
  notify();
  try{
   const receipts=await repository.dismissAttention(value.id,{...action,markerIds:value.attentionPending},token.signal);
   if(!valid(value,token))return;
   const resolved=resolvedAttention.get(value)??new Map<string,number>();
   for(const receipt of receipts)resolved.set(receipt.id,receipt.version);
   resolvedAttention.set(value,resolved);
   acceptAttention(value,value.attentionMarkers??[]);
   notify();
   await refreshAttention(value,token.signal).catch(reason=>{if(valid(value,token))sessionChanged(reason);});
  }catch(reason){
   if(!valid(value,token)||sessionChanged(reason))return;
   try{
    await refreshAttention(value,token.signal);
    if(valid(value,token)&&value.attentionMarkers?.some(marker=>current.some(requested=>requested.id===marker.id)))value.attentionError='rejected';
   }catch(readError){
    if(valid(value,token)&&!sessionChanged(readError))value.attentionError='unconfirmed';
   }
  }finally{
   requests.delete(token);
   if(valid(value,token)){value.attentionPending=undefined;notify();}
  }
 }
 async function checkAttention(){
  const value=active();
  if(!value||value.attentionPending||!repository.readAttention)return;
  const token=new AbortController();
  requests.add(token);
  value.attentionPending=[];
  notify();
  try{
   await refreshAttention(value,token.signal);
   if(valid(value,token))value.attentionError=undefined;
  }catch(reason){
   if(valid(value,token))sessionChanged(reason);
  }finally{
   requests.delete(token);
   if(valid(value,token)){value.attentionPending=undefined;notify();}
  }
 }
 async function loadArtifactTypes(value:LiveChatConversation){
  if(!repository.artifactTypes)return;
  try{
   const types=await repository.artifactTypes();
   if(alive&&sessions.get(value.id)===value&&value.artifactTypes!==types){
    value.artifactTypes=types;
    notify(value);
   }
  }catch(reason){

   sessionChanged(reason);
  }
 }
 function accept(value:LiveChatConversation,snapshot:ChatSnapshot,localTurnSettled=false){
  const wasActive=value.active;
  adopt(value,snapshot.conversation);
  value.infoAccess=snapshot.infoAccess;
  if(snapshot.attentionMarkers)acceptAttention(value,snapshot.attentionMarkers);
  if(snapshot.backgroundTasks!==undefined)value.backgroundTasks=snapshot.backgroundTasks??undefined;
  if(snapshot.unsentText&&!value.draft)value.draft=snapshot.unsentText;
  const previousById=new Map(value.entries.map(entry=>[entry.id,entry]));
  const savedIds=new Set(snapshot.entries.map(entry=>entry.id));
  const provisionalTurns=new Map(value.entries.filter(entry=>entry.kind==='assistant'&&entry.callId&&!savedIds.has(entry.id)).map(entry=>[entry.callId,entry]));
  const entries=snapshot.entries.map(entry=>{
   const sameEntry=previousById.get(entry.id);
   const provisional=!sameEntry&&entry.kind==='assistant'&&entry.callId?provisionalTurns.get(entry.callId):undefined;
   if(provisional&&entry.callId)provisionalTurns.delete(entry.callId);
   const previous=sameEntry??provisional;
   if(!previous)return entry;
   const viewId=previous.viewId??provisional?.id;
   const response=entry.kind==='assistant'?{name:entry.name??previous.name,agentId:entry.agentId??previous.agentId,model:entry.model??previous.model}:{};
   const attachments=entry.kind==='user' ? entry.attachments?.map(file=>{
    const local=previous.attachments?.find(item=>item.id===file.id&&item.name===file.name&&item.sizeBytes===file.sizeBytes)?.localFile;
    return local ? {...file,localFile:local} : file;
   }) ?? previous.attachments?.filter(file=>entry.savedMessage?.attachmentIds?.includes(file.id)) : undefined;
   const artifacts=(entry.artifacts??[]).map(ref=>{
    const live=previous.artifacts?.find(item=>item.id===ref.id&&item.type===ref.type);
    return live?retainArtifactMetadata(ref,live,snapshot.conversation.active):ref;
   });
   if(snapshot.conversation.active&&entry.status==='pending'&&previous.status==='pending'){
    for(const ref of previous.artifacts??[]){
     const streamed=ref.update?.conversationId===value.id||ref.progressSeq!==undefined||ref.progressLabel!==undefined;
     if(ref.state==='partial'&&streamed&&!artifacts.some(saved=>saved.id===ref.id))artifacts.push(ref);
    }
   }
   return {...entry,...response,...(viewId?{viewId}:{}),...(attachments?.length?{attachments}:{}),...(artifacts.length&&{artifacts})};
  });
  for(const entry of entries)if(entry.interaction&&entry.interaction.state!=='open')value.interactionSubmissions?.delete(entry.id);
  if(value.backgroundStops){
   for(const entryId of value.backgroundStops.keys()){
    const entry=entries.find(item=>item.id===entryId);
    const status=entry&&backgroundTaskFor(entry,value.backgroundTasks)?.raw_status;
    if(!entry||status==='cancelled'||status==='completed'||status==='failed')value.backgroundStops.delete(entryId);
   }
  }
  Object.assign(value,{entries,uncertain:false});
  if(!value.busy&&!value.artifactTypes&&entries.some(entry=>entry.artifacts?.length))void loadArtifactTypes(value);
  setConversationError(value,'');
  const selection=value.artifact;
  if(selection){
   const {id,type}=selection.ref;
   const saved=entries.flatMap(entry=>entry.artifacts??[]).reverse().find(ref=>ref.id===id&&ref.type===type);
   if(saved)liveArtifact(value,saved);
   else if(selection.ref.questionSetDraft){
    selection.status='error';
    selection.value=null;
   }
   else if(selection.ref.state==='partial'&&!snapshot.conversation.active)selection.ref={...selection.ref,state:'error',update:undefined};
  }
  loadedHistory.add(value);
  restoreQueue(value);
  info.accepted(value,!value.active&&(localTurnSettled||!value.busy&&wasActive));
 }
 function liveArtifact(value:LiveChatConversation,ref:ChatArtifactRef,force=false){
  const selected=value.artifact;
  if(!selected||selected.ref.id!==ref.id||selected.ref.type!==ref.type||selected.value&&selected.value.type!==ref.type)return;
  const update=ref.update;
  if(update&&(update.conversationId!==value.id||selected.ref.state==='error'&&ref.state==='partial'||
   !force&&selected.streamSeq!==undefined&&(update.seq===null||update.seq<selected.streamSeq)))return;

  if(selected.value&&!selected.value.generating){
   if(ref.state==='error'||update?.artifactState?.stream_status==='cancelled'||update?.artifactState?.stream_status==='error')return;
   if(ref.state==='partial'){
    if(update?.artifactState?.stream_status!=='complete')return;
    ref={...ref,state:'ready'};
   }
  }
  const applyPayload=update&&(force||update.seq===null||update.seq!==selected.streamSeq);
  selected.ref=ref;
  if(update?.seq!=null)selected.streamSeq=update.seq;
  if(selected.value&&applyPayload)selected.value={...selected.value,title:ref.title,content:update.content,generating:ref.state==='partial',
   ...(update.artifactState&&{artifactState:{...selected.value.artifactState,...update.artifactState}})};
  else if(selected.value){
   const title=ref.title===chatArtifactDefaultTitle(ref.type)?selected.value.title:ref.title;
   const generating=ref.state==='partial'&&selected.value.generating;
   if(title!==selected.value.title||generating!==selected.value.generating)selected.value={...selected.value,title,generating};
  }
 }
 async function loadArtifact(value:LiveChatConversation,selection:ChatArtifactSelection){
  if(!repository.artifact||!alive||value.artifact!==selection)return;if(artifactLoading.has(selection)){artifactRefreshAgain.add(selection);return;}artifactLoading.add(selection);const token=new AbortController(),before=selection.ref.update;requests.add(token);if(selection.failure){selection.failure={...selection.failure,retrying:true};notify();}
  else if(!selection.value){selection.status='loading';notify();}
  const startedPartial=selection.ref.state==='partial';
  try{const artifact=await retryRead(signal=>readArtifact(value,selection.ref.id,signal),token.signal);if(valid(value,token)&&value.artifact===selection){
   const previous=selection.value;
   if(previous&&!previous.generating&&artifact.type===previous.type&&artifact.generating){
    if(selection.failure)selection.failure.retrying=false;
    return;
   }
   if(!artifact.generating && selection.ref.update===before){
    const state=artifact.artifactState;
    for(const entry of value.entries)for(const ref of entry.artifacts??[]){
     if(ref.id!==artifact.id||ref.type!==artifact.type||ref.state!=='ready')continue;
     if(artifact.type==='draft_plan')ref.planProgress=planProgress(readArtifactPlan(artifact.content).steps);
     if(!state)continue;
     const failure=artifactFailure(state.stream_status);
     if(failure){ref.state='error';ref.failureReason=failure;}
     ref.actionState=Object.fromEntries(Object.entries(state).filter(([,flag])=>flag===true));
     if(Object.hasOwn(state,'status_label'))ref.statusLabel=typeof state.status_label==='string'?state.status_label:undefined;
    }
   }
   selection.failure=undefined;
   selection.value=previous?.type===artifact.type&&previous.media?{...artifact,media:previous.media}:artifact;
   selection.status='ready';
   if(selection.ref.state==='partial'||selection.ref.update!==before||!previous&&startedPartial)liveArtifact(value,selection.ref,true);
   if(startedPartial&&selection.ref.state!=='partial'&&selection.value.generating)selection.value={...selection.value,generating:false};
  }}
  catch(reason){
   if(valid(value,token)&&!sessionChanged(reason)&&value.artifact===selection){
    const failure=artifactReadError(reason,artifactLabel(selection.ref.type));
    const {status}=readFailure(reason);
    if(status===403||status===404||status===410){
     for(const entry of value.entries)for(const ref of entry.artifacts??[]){
      if(ref.id===selection.ref.id&&ref.state==='ready')ref.state='error';
     }
    }
    if(selection.value&&!selection.value.generating&&failure.retryable){
     selection.failure={message:'Couldn’t refresh this '+artifactLabel(selection.ref.type)+'. Showing the last version.',retryable:true};
    }else{
     selection.failure=failure;
     selection.status='error';
     selection.value=null;
    }
   }
  }
  finally{requests.delete(token);artifactLoading.delete(selection);notify();if(artifactRefreshAgain.delete(selection)&&valid(value,token)&&value.artifact===selection)void loadArtifact(value,selection);}
 }
 async function openArtifact(value:LiveChatConversation,ref:ChatArtifactRef){
  if(ref.questionSetDraft&&ref.type===questionSetArtifactType){
   value.artifact?.release?.();
   value.artifact={ref,status:'ready',value:{id:ref.id,type:ref.type,title:ref.title,content:ref.questionSetDraft,generating:false}};
   notify();
   return;
  }
  if(!repository.artifact)return;
  const selection:ChatArtifactSelection={ref,status:'loading',value:null,streamSeq:ref.update?.seq??undefined};
  if(repository.changePlan&&ref.type==='draft_plan')selection.changePlan=detail=>changePlan(value,selection,detail);
  value.artifact?.release?.();
  value.artifact=selection;
  notify();
  await loadArtifact(value,selection);
 }
 const refreshArtifact=(value:LiveChatConversation)=>{if(value.artifact&&value.artifact.ref.state!=='error'&&!value.artifact.ref.questionSetDraft)void loadArtifact(value,value.artifact);};
 async function changePlan(value:LiveChatConversation,selection:ChatArtifactSelection,detail:PlanChangeDetail):Promise<PlanChangeResult>{
  const unavailable = { status:'error',message:'This plan is no longer available to edit.' } as const;
  const selected = () => alive && active() === value && value.artifact === selection;
  if(!repository.changePlan || !selected() || !value.canSend || value.busy || value.active || selection.status!=='ready' ||
     selection.value?.type !== 'draft_plan' || detail.id !== selection.ref.id)return unavailable;
  const token=new AbortController();
  requests.add(token);
  invalidatePrefetch(value.id);
  try{
   const result=await repository.changePlan(value.id,selection.ref.id,detail,token.signal);
   if(!valid(value,token)||!selection.value||value.artifact!==selection)return unavailable;
   const current=readArtifactPlan(selection.value.content);
   if(result.status!=='error'&&result.content){
    if(result.content.version<current.version)return{status:'conflict',content:current};
    selection.value={...selection.value,content:{...artifactRecord(selection.value.content),...result.content}};
    const progress=planProgress(result.content.steps);
    for(const entry of value.entries)for(const ref of entry.artifacts??[]){
     if(ref.id===selection.ref.id)ref.planProgress=progress;
    }
    notify();
    if(result.status==='accepted')void refreshAfterArtifactWrite(value);
   }
   return result;
  }catch(reason){
   if(valid(value,token))sessionChanged(reason);
   return {status:'error',message:'Couldn’t confirm the plan change. Reopen the plan to check its saved state.'};
  }finally{requests.delete(token);}
 }
 function session(summary:ChatSummary,persisted=true){const value:LiveChatConversation={...summary,viewId:summary.id,draft:'',entries:[],queue:[],persisted,loading:persisted,revalidating:false,busy:false,stopping:false,uncertain:false,error:'',artifact:null,canStopBackground:Boolean(repository.cancelBackground),pickWorkStatus:createChatStatusPicker()};sessions.set(value.id,value);return value;}
 function stopFollowing(){
  following?.abort();
  following=undefined;
 }
 function stopReading(){
  if(!reading)return;
  const {conversation,controller}=reading;
  reading=undefined;
  controller.abort();
  conversation.loading=false;
  conversation.revalidating=false;
 }
 function select(key:string|null){
  if(state.activeId===key)return;
  info.close();
  stopFollowing();
  stopReading();
  state.activeId=key;
 }
 async function followSaved(value:LiveChatConversation,waitForReply=false){
  if(active()!==value||!value.persisted||value.busy||value.stopping||value.messageMutation||value.uncertain||value.error||following)return;
  const previousReplies=waitForReply?new Set(value.entries.filter(entry=>entry.kind==='assistant').map(entry=>entry.id)):undefined;
  const followingResponse=value.active;
  const follow=followingResponse?repository.followSaved
   :waitForReply||value.entries.some(needsIdleUpdates)?repository.watchBackground:undefined;
  if(!follow)return;
  const token=following=new AbortController(), conversationId=value.id;
  const current=()=>following===token&&active()===value&&valid(value,token);
  let endedNormally=false;
  let changeStream=false;
  let failure:ChatLoadError|undefined;

  const idle=new AbortController();
  let timer:ReturnType<typeof setTimeout>|undefined;
  const watch=()=>{
   clearTimeout(timer);
   if(followingResponse&&value.savedReply?.phase==='working')timer=setTimeout(()=>idle.abort(),120_000);
  };
  try{
   watch();
   const signal=AbortSignal.any([token.signal,idle.signal,...(waitForReply?[AbortSignal.timeout(120_000)]:[])]);
   for await(const snapshot of follow(conversationId,signal)){
    if(!current())return;
    if(snapshot.conversation.id!==conversationId)throw Error('Saved response conversation changed.');
    accept(value,snapshot);
    watch();
    if(waitForReply&&value.active){notify();continue;}
    if(value.active!==followingResponse){
     if(!value.active)refreshArtifact(value);
     changeStream=true;
     notify();
     void drainQueue(value);
     return;
    }
    if(previousReplies&&value.entries.some(entry=>entry.kind==='assistant'&&!previousReplies.has(entry.id))){
     // Complete the artifact action. Any outstanding questions need a watcher without its deadline.
     changeStream=true;
     notify();
     return;
    }
    if(!waitForReply&&!followingResponse&&!value.entries.some(needsIdleUpdates)){notify();return;}
    if(!chatProcessing(value))void drainQueue(value);
    notify();
    if(!chatProcessing(value))void drainQueue(value);
   }
   endedNormally=true;
  }catch(reason){
   if(!current()||sessionChanged(reason))return;
   if(followingResponse)failure=idle.signal.aborted?undefined:describeLoadFailure(reason);
   else{
    setConversationError(value,value.entries.some(hasOpenQuestion)?'Couldn’t check for question updates.':backgroundReadError);
    notify();
   }
  }finally{
   clearTimeout(timer);
   if(current()){
    following=undefined;
    if(changeStream)void followSaved(value);
    else if(followingResponse&&value.active&&!value.busy&&!value.stopping&&!(endedNormally&&value.savedReply?.phase==='waiting')){
     setConversationError(value,failure?.message??(idle.signal.aborted?'No recent updates. Check the saved response.':'Couldn’t follow the saved response.'),failure?.retryable);
     notify();
    }
   }
  }
 }
 async function stopBackground(entryId:string){
  const value=active();
  const entry=value?.entries.find(item=>item.kind==='agent'&&item.id===entryId);
  if(!value||!entry||!repository.cancelBackground||!backgroundActivity(value,entry)?.canCancel)return;
  const task=backgroundTaskFor(entry,value.backgroundTasks);
  if(!task||task.conversation_id!==value.id)return;
  const stops=value.backgroundStops??=new Map<string,ChatBackgroundStop>();
  const token=new AbortController();
  requests.add(token);
  invalidatePrefetch(value.id);
  stops.set(entryId,'sending');
  notify();
  try{
   const status=await repository.cancelBackground(task.task_id,token.signal);
   if(valid(value,token)&&stops.get(entryId)==='sending')stops.set(entryId,status);
  }catch(reason){
   if(valid(value,token)&&!sessionChanged(reason)&&stops.get(entryId)==='sending')stops.set(entryId,'failed');
  }finally{
   requests.delete(token);
   if(valid(value,token)){
    notify();
    if(active()===value&&!value.busy)void read(value,true);
   }
  }
 }
 async function loadSnapshot(key:string,signal:AbortSignal){
  return repository.load(key,signal);
 }
 function prefetch(key:string){
  if(!alive||state.activeId===key)return;
  const summary=state.conversations.find(x=>x.id===key)??search.saved.find(x=>x.id===key);
  if(!summary||summary.active)return;
  const existing=sessions.get(key);
  if(existing&&(!existing.persisted||existing.busy||existing.stopping||existing.messageMutation||existing.active||existing.interrupting||existing.uncertain||existing.attentionPending||existing.backgroundStops?.size||existing.entries.some(entry=>entry.background)))return;
  const cached=prefetches.get(key);
  if(cached&&(cached.promise||cached.snapshot&&Date.now()-cached.at<prefetchTtlMs))return;
  if(cached)invalidatePrefetch(key);
  if(prefetches.size>=8){
   const oldest=prefetches.keys().next().value;
   if(oldest!==undefined)invalidatePrefetch(oldest);
  }
  const controller=new AbortController();
  const promise=loadSnapshot(key,controller.signal);
  const entry:PrefetchEntry={at:Date.now(),controller,promise};
  prefetches.set(key,entry);
  promise.then(snapshot=>{
   if(prefetches.get(key)!==entry)return;
   if(!alive||controller.signal.aborted||snapshot.conversation.id!==key||snapshot.conversation.active||snapshot.entries.some(item=>item.background)){prefetches.delete(key);return;}
   entry.controller=undefined;
   entry.promise=undefined;
   entry.snapshot=snapshot;
   entry.at=Date.now();
  },reason=>{
   if(prefetches.get(key)===entry)prefetches.delete(key);
   if(alive&&!controller.signal.aborted)sessionChanged(reason);
  });
 }
 async function read(value:LiveChatConversation,background=false,loader?:(id:string,signal:AbortSignal)=>Promise<ChatSnapshot>,usePrefetch=false){
  if(value.busy||value.stopping||value.messageMutation)return;
  stopFollowing();
  stopReading();
  const cached=usePrefetch&&!loader?prefetches.get(value.id):undefined;
  if(cached){
   prefetches.delete(value.id);
   if(cached.snapshot&&Date.now()-cached.at<prefetchTtlMs&&cached.snapshot.conversation.id===value.id&&!cached.snapshot.conversation.active&&!cached.snapshot.entries.some(entry=>entry.background)){
    value.loading=false;
    value.revalidating=false;
    setConversationError(value,'');
    accept(value,cached.snapshot);
    refreshArtifact(value);
    notify();
    void followSaved(value);
    void drainQueue(value);
    return;
   }
  }else{
   invalidatePrefetch(value.id);
  }
  const token=new AbortController();
  reading={conversation:value,controller:token};
  value.loading=!background;
  value.revalidating=background;
  setConversationError(value,'');
  notify();
  let adoptedAbort:(()=>void)|undefined;
  try{
   let snapshotPromise:Promise<ChatSnapshot>;
   if(cached?.promise){
    const controller=cached.controller;
    if(controller){
     adoptedAbort=()=>controller.abort();
     token.signal.addEventListener('abort',adoptedAbort,{once:true});
    }
    snapshotPromise=cached.promise;
   }else{
    snapshotPromise=(loader??loadSnapshot)(value.id,token.signal);
   }
   const snapshot=await snapshotPromise;
   if(valid(value,token)){accept(value,snapshot);refreshArtifact(value);}
  }catch(reason){
   if(valid(value,token)&&!sessionChanged(reason)){
    const failure=describeLoadFailure(reason);
    if(valid(value,token))setConversationError(value,failure?.message??'Couldn’t load this conversation.',failure?.retryable);
   }
  }finally{
   if(adoptedAbort)token.signal.removeEventListener('abort',adoptedAbort);
   if(reading?.controller===token){
    reading=undefined;
    value.loading=false;
    value.revalidating=false;
    notify();
    void followSaved(value);
    void drainQueue(value);
   }
  }
 }
 async function open(key:string,loader?:(id:string,signal:AbortSignal)=>Promise<ChatSnapshot>){
  const summary=state.conversations.find(x=>x.id===key)??search.saved.find(x=>x.id===key),existing=sessions.get(key);
  if((!existing&&!summary)||state.activeId===key)return;
  const value=existing??session(summary!);
  select(key);
  if(value.persisted&&!value.busy&&!value.stopping&&!value.messageMutation&&(!loadedHistory.has(value)||repository.followSaved)){
   await read(value,loadedHistory.has(value),loader,true);
  }else notify();
 }
 async function openConversation(key:string){
  const existing=sessions.get(key);
  if(existing){await open(key);return;}
  const value=session({id:key,title:'Conversation',agentId:'',agentName:'Agent',canSend:false,active:false});
  select(key);
  await read(value);
 }
 async function respondToInteraction(id:string,response:ChatInteractionResponse){
  const value=active();
  const interaction=value?.entries.find(entry=>entry.id===id)?.interaction;
  if(!value?.canSend||value.loading||value.stopping||!interaction||interaction.state!=='open'||interaction.type!==response.type||!repository.respondToInteraction)return;
  const submissions=value.interactionSubmissions??=new Map();
  const previous=submissions.get(id);
  if(previous&&previous!=='error')return;
  const token=new AbortController();requests.add(token);invalidatePrefetch(value.id);submissions.set(id,'sending');notify();
  const stillOpen=()=>value.entries.some(entry=>entry.id===id&&entry.interaction?.state==='open');
  try{
   const receipt=await repository.respondToInteraction(interaction,response,token.signal);
   if(!valid(value,token)||!stillOpen())return;
   if(receipt&&response.type==='question'&&interaction.type==='question'){

    const resolved={...interaction,state:receipt,answers:receipt==='answered'?response.answers:undefined};
    value.entries=value.entries.map(entry=>entry.id===id?{...entry,status:'completed',interaction:resolved}:entry);
    submissions.delete(id);
   }else submissions.set(id,'submitted');
   if(!value.busy&&active()===value)await read(value,loadedHistory.has(value));
  }catch(reason){
   if(valid(value,token)&&!sessionChanged(reason)&&stillOpen())submissions.set(id,response.type==='approval'?'unconfirmed':'error');
  }finally{requests.delete(token);if(valid(value,token))notify();}
 }
 async function load(more=false,options?:{history?:boolean;selectFirst?:boolean}){
  const cursor=more?state.nextCursor:null;
  if(!alive||more&&(!cursor||state.loadingMore||state.status!=='ready'||searching()))return;
  if(!more)clearPrefetches();
  listRequest?.abort();const token=listRequest=new AbortController();requests.add(token);
  state.loadingMore=more;state.loadMoreFailed=false;if(!more)state.status='loading';state.error='';notify();
  try{
   const page=await (options?.history===undefined?repository.list(token.signal,cursor):repository.list(token.signal,cursor,{history:options.history}));
   if(!alive||token!==listRequest||token.signal.aborted)return;
   chatAgents=page.agents??(page.agent?[page.agent]:[]);
   const surfaceDefault=surface.defaultAgentId?.();
   state.agent=(surfaceDefault&&chatAgents.find(agent=>agent.id===surfaceDefault))||page.agent;
   if(cursor)loadedHistoryCursors.add(cursor);
   else loadedHistoryCursors.clear();
   state.nextCursor=page.nextCursor&&!loadedHistoryCursors.has(page.nextCursor)?page.nextCursor:null;
   const conversations=more?[...state.conversations]:[];
   const seen=new Set(conversations.map(item=>item.id));
   for(const item of page.conversations){
    if(seen.has(item.id))continue;
    seen.add(item.id);conversations.push(item);
   }
   state.conversations=conversations;
   state.status='ready';
   if(!more&&options?.selectFirst!==false&&!state.activeId&&page.conversations[0])await open(page.conversations[0].id,page.loadInitial);
  }
  catch(reason){
   if(alive&&token===listRequest&&!token.signal.aborted&&!sessionChanged(reason)){
    if(more)state.loadMoreFailed=true;
    else{state.status='error';state.error=options?.history===false?'Couldn’t load chat agents.':'Couldn’t load your conversations.';}
   }
  }
  finally{requests.delete(token);if(token===listRequest){state.loadingMore=false;notify();}}
 }
 function newConversation(){clearSearch();const key=id(),agent=state.agent,summary={id:key,title:'New conversation',agentId:agent?.id??'',agentName:agent?.name??'MainAgent',defaultModel:agent?.defaultModel,canSend:Boolean(agent),active:false};session(summary,false);state.conversations.unshift(summary);select(key);notify();return key;}
 async function performStop(value:LiveChatConversation,control:()=>Promise<void>){
  try{await control();}catch(reason){if(alive&&!sessionChanged(reason)){value.uncertain=true;setConversationError(value,'Stopping could not be confirmed. Check the saved response before sending again.');}}
  finally{value.stopping=false;const pending=stops.get(value);stops.delete(value);pending?.resolve();notify();}
 }
 async function stop(value=active(),pauseWaitingMessages=true):Promise<boolean>{
  if(!value)return false;
  const previous=stops.get(value);
  if(previous){await previous.promise;return !value.uncertain;}
  if(!value.busy){
   const runId=value.savedReply?.runId;
   if(value.stopping||value.loading||value.revalidating||!value.persisted||!chatProcessing(value)||!value.canSend||!runId||!repository.cancel)return false;
   stopFollowing();
   const token=new AbortController();
   requests.add(token);
   savedStopRequests.add(token);
   value.stopping=true;
   if(pauseWaitingMessages)pauseQueue(value);
   else notify();
   try{
    const snapshot=await repository.cancel(value.id,runId,token.signal);
    if(valid(value,token)){accept(value,snapshot);refreshArtifact(value);return !chatProcessing(value);}
   }catch(reason){
    if(valid(value,token)&&!sessionChanged(reason)){value.uncertain=true;setConversationError(value,'Stopping could not be confirmed. Check the saved response before sending again.');}
   }finally{
    requests.delete(token);
    savedStopRequests.delete(token);
    if(valid(value,token)){value.stopping=false;notify();void followSaved(value);void drainQueue(value);}
   }
   return false;
  }
  const turn=turns.get(value);
  let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});stops.set(value,{promise,resolve});value.stopping=true;
  if(pauseWaitingMessages)pauseQueue(value);
  else notify();
  const control=controls.get(value);if(control)void performStop(value,control);
  await promise;
  if(!pauseWaitingMessages)await turn;
  return alive&&!value.uncertain&&(pauseWaitingMessages||!chatProcessing(value));
 }
 async function drainQueue(value:LiveChatConversation,replayId?:string){
  const eligible=()=>alive&&active()===value&&value.errorRetryable!==false&&canSubmitChatDraft(value)&&!chatProcessing(value);
  if(!eligible()||!value.queue.length)return;
  const pending=queueDrains.get(value);
  if(pending){
   if(replayId&&!value.queueDispatchId)pending.replayId=replayId;
   return;
  }
  const request={replayId};
  queueDrains.set(value,request);
  let canContinue=false;
  const dispatch=async()=>{
   if(!eligible())return;
   restoreQueue(value);
   const chosen=request.replayId;
   const item=chosen?value.queue.find(entry=>entry.id===chosen):value.queue[0];
   if(!item||item.paused&&!chosen)return;
   item.paused=true;
   item.dispatching=true;
   if(!saveQueued(value,item)){
    keepUnsavedQueueItem(value,item.id);
    if(!chosen){
     queueFeedback(value,'Message saved — use Replay to retry.','critical',8000);
     return;
    }
   }
   value.queueDispatchId=item.id;
   try{
    await send(item.text,undefined,()=>removeQueued(value,item.id),item.settings,undefined,true,item);
    canContinue=!value.queue.some(entry=>entry.id===item.id);
   }finally{
    value.queueDispatchId=undefined;
    notify();
   }
  };
  try{
   const store=queueStore(value);
   if(store)await store.dispatch(queueLifetime.signal,dispatch);
   else await dispatch();
  }catch{
   if(alive&&active()===value)queueFeedback(value,'Could not send the queued message. Use Replay to retry.','critical',8000);
  }finally{
   queueDrains.delete(value);
   if(canContinue&&eligible())void drainQueue(value);
  }
 }
 async function interruptAndSend(value:LiveChatConversation,item:QueuedChatMessage,onAccepted:()=>void,onSubmitted:ChatSubmissionStarted){
  value.interrupting=true;
  notify();
  let ownsInterruption=true;
  const finishInterruption=()=>{
   if(!ownsInterruption)return;
   ownsInterruption=false;
   value.interrupting=false;
   notify();
  };
  const current=()=>alive&&active()===value;
  const warn=()=>{
   const message='Interruption could not be confirmed. Your message is still in the composer.';
   if(value.uncertain){setConversationError(value,message);notify();}
   else queueFeedback(value,message,'critical',8000);
  };
  let replacement:Promise<boolean>|undefined;
  const handoff=async()=>{
   if(!current())return;
   const stopped=!chatProcessing(value)||await stop(value,false);
   if(!current())return;
   finishInterruption();
   if(!stopped){warn();void drainQueue(value);return;}
   let admitted!:()=>void;
   const admission=new Promise<void>(resolve=>{admitted=resolve;});
   replacement=send(item.text,undefined,()=>{admitted();onAccepted();},item.settings,onSubmitted,false,item,true);
   await Promise.race([admission,replacement]);
  };
  try{
   const store=queueStore(value);
   if(store)await store.interrupt(queueLifetime.signal,handoff);
   else await handoff();
   await replacement;
  }catch{
   if(current())warn();
  }finally{
   finishInterruption();
  }
 }
 async function submit(text:string,settings:ChatTurnSettings,onAccepted:()=>void,onSubmitted:ChatSubmissionStarted,interrupt=false){
  const value=active();
  if(!alive||!value||!canSubmitChatDraft(value)||!text.trim()&&!settings.attachmentIds?.length)return;
  const item={id:id(),text,settings,agent:chatTurnAgent(value),paused:false,createdAt:Date.now()};
  if(chatProcessing(value)){
   if(interrupt){await interruptAndSend(value,item,onAccepted,onSubmitted);return;}
   enqueue(value,item,onAccepted);
   return;
  }
  await send(text,undefined,onAccepted,settings,onSubmitted,false,item);
 }
 async function send(text:string,regenerateAfter?:string,onAccepted?:()=>void,settings?:ChatTurnSettings,onSubmitted?:ChatSubmissionStarted,preserveDraft=false,prepared?:QueuedChatMessage,replacement=false){
  const selected=active();
  if(!alive||!selected||!(prepared?canSubmitChatDraft(selected)&&!chatProcessing(selected):canChangeChatHistory(selected))||
   !text.trim()&&!settings?.attachmentIds?.length)return false;
  const value=selected;
  const anchor=regenerateAfter?value.entries.findIndex(entry=>entry.id===regenerateAfter&&entry.kind==='user'):-1;
  if(regenerateAfter&&anchor<0)return false;
  stopFollowing();
  const previousEntries=regenerateAfter?value.entries:undefined;
  if(previousEntries)value.entries=previousEntries.slice(0,anchor+1);
  const agent=prepared?.agent??chatTurnAgent(value);
  const switchFromAgentId=value.persisted&&agent.id!==value.agentId?value.agentId:undefined;
  const messageId=prepared?.id??id(),token=new AbortController();requests.add(token);sendRequests.set(value,token);value.busy=true;value.workStartedAt=Date.now();setConversationError(value,'');if(!onAccepted&&!preserveDraft)value.draft='';if(value.artifact)value.artifact.streamSeq=undefined;
  let finishTurn!:()=>void;
  turns.set(value,new Promise(resolve=>{finishTurn=resolve;}));
  value.pickWorkStatus=createChatStatusPicker();
  const workTimers=directWorkTransitionsMs.map(delay=>setTimeout(()=>{if(valid(value,token))notify(value);},delay));
  const clearWorkTimers=()=>workTimers.forEach(timer=>clearTimeout(timer));
  token.signal.addEventListener('abort',clearWorkTimers,{once:true});
  const modelChange=settings?.modelChange;
  const modelEventId=modelChange?'ctx_chat_configuration_'+messageId+'_model':undefined;
  const agentEventId=switchFromAgentId&&switchFromAgentId!==agent.id?'ctx_chat_configuration_'+messageId+'_root_agent':undefined;
  const tentative = new Set([agentEventId,modelEventId]);
  if(agentEventId)value.entries.push({id:agentEventId,agentId:agent.id,kind:'notice',text:`Agent changed from ${value.agentName} to ${agent.name}.`,status:'pending',
   checkpoint:{type:'event',kind:'configuration',rootAgent:true,timestamp:Date.now()}});
  if(modelChange&&modelEventId)value.entries.push({id:modelEventId,kind:'notice',text:modelChange.text,status:'pending',
   checkpoint:{type:'event',kind:'configuration',provider:modelChange.provider,modelId:modelChange.to.id,timestamp:Date.now()}});
  if(!regenerateAfter)value.entries.push({id:messageId,kind:'user',text,status:'completed',attachments:settings?.attachments});
  const responses=settings?.responseVariants?.map((variant,index):ChatEntry=>({
   id:chatResponseId(messageId,index),kind:'assistant',text:'',status:'pending',name:agent.name,agentId:agent.id,
   model:variant.model?{id:variant.model}:settings.turnModel,timeline:[],
   comparison:{groupId:pendingComparisonId(messageId),index,temperature:variant.temperature},
  }))??[{id:chatResponseId(messageId),kind:'assistant' as const,text:'',status:'pending' as const,name:agent.name,agentId:agent.id,model:settings?.turnModel,timeline:[]}];
  value.entries.push(...responses);notify();
  const restoreDraft=onSubmitted?.(regenerateAfter??messageId);
  let acknowledged=false;
  let stoppingTurn=false;
  let inFlight=false;
  const dispatching=value.queueDispatchId===messageId;
  const queriedBackgroundCalls=new Set<string>();
  let backgroundQueriesOpen=true;
  let backgroundQuery=0;

  const existing=new Set(value.entries.flatMap(entry=>entry.artifacts?.map(ref=>ref.id)??[]));
  let placement:Promise<void>|undefined;
  let opened=Boolean(value.artifact);
  function present(ref:ChatArtifactRef){
   if(!repository.artifactTypes||existing.has(ref.id)||ref.state==='error')return;
   placement??=loadArtifactTypes(value);
   if(opened)return;
   void placement.then(()=>{
    if(opened||!valid(value,token)||active()!==value||value.artifact)return;
    if(!shouldOpenPanel(value.artifactTypes?.get(ref.type),ref))return;

    if(!value.entries.some(entry=>entry.artifacts?.includes(ref)))return;
    opened=true;
    void openArtifact(value,ref);
   });
  }
  const publishEntry=(entry:ChatEntry)=>{
   if(!valid(value,token))return;
   const index=value.entries.findIndex(item=>item.id===entry.id);
   if(index<0)value.entries.push(entry);else value.entries[index]=entry;
   if(entry.interaction&&entry.interaction.state!=='open')value.interactionSubmissions?.delete(entry.id);
   for(const ref of entry.artifacts??[]){
    if(ref.update?.conversationId===value.id&&existing.has(ref.id)&&
     (ref.state==='ready'||ref.update.artifactState?.stream_status==='complete')){
     (value.artifactRevisions??=new Map()).set(ref.id,messageId+':'+ref.update.seq);
    }
    liveArtifact(value,ref);
    present(ref);
   }
   notify(value);
   if(!entry.background||!value.persisted||!repository.listBackground||queriedBackgroundCalls.has(entry.id))return;
   queriedBackgroundCalls.add(entry.id);
   const query=++backgroundQuery;
   void repository.listBackground(value.id,token.signal).then(tasks=>{
    if(backgroundQueriesOpen&&query===backgroundQuery&&valid(value,token)){
     value.backgroundTasks=tasks??undefined;
     notify();
    }
   }).catch(reason=>{if(valid(value,token))sessionChanged(reason);});
  };
  function acknowledge() {
    if (acknowledged || !value || !valid(value, token)) return;
    acknowledged=true;
    onAccepted?.();
  }
  function acknowledgeSnapshot(snapshot:ChatSnapshot){
   if(!dispatching&&!stoppingTurn||snapshot.entries.some(entry=>entry.id===messageId&&entry.kind==='user'))acknowledge();
  }
  try{const snapshot=await repository.send(value.id,text,{messageId,agentId:agent.id,create:!value.persisted,queued:dispatching,switchFromAgentId,regenerateAfter,signal:token.signal,onAccepted:acknowledge,settings,sessionContext:surface.sessionContext?.()},publishEntry,(control,summary)=>{
   if(token.signal.aborted)return;
   const stopControl=()=>{stoppingTurn=true;return control();};
   if(valid(value,token)){
    if(summary)adopt(value,summary);
    controls.set(value,stopControl);
    notify();
   }
   if(stops.has(value))void performStop(value,stopControl);
  },snapshot=>{if(valid(value,token)){acknowledgeSnapshot(snapshot);accept(value,snapshot);notify();}});
   if(valid(value,token)){
    acknowledgeSnapshot(snapshot);
    if(dispatching&&prepared&&stoppingTurn&&value.interrupting&&!acknowledged)restoreUnadmittedQueueItem(value,prepared,false);
    accept(value,snapshot,true);refreshArtifact(value);
    for(const entry of value.entries)for(const ref of entry.artifacts??[])present(ref);
    if(settings?.responseVariants&&acknowledged)void recommendComparison(value,messageId,agent.id,text);
   }
  }
  catch(reason){
   if(valid(value,token)&&!sessionChanged(reason)){
    if(previousEntries)value.entries=previousEntries;
    else value.entries=value.entries.filter(item=>!tentative.has(item.id));
    if(reason instanceof ChatTurnInFlightError&&prepared&&!acknowledged){
     inFlight=true;
     if(reason.conversation)adopt(value,reason.conversation);
     value.entries=value.entries.filter(item=>item.id!==messageId&&!responses.some(response=>response.id===item.id));
     if(dispatching){
      restoreUnadmittedQueueItem(value,prepared,!value.interrupting&&(stoppingTurn||Boolean(stops.get(value))));
     }else if(replacement){
      if(restoreDraft)restoreDraft();
      queueFeedback(value,'Another response is in progress. Your message is still in the composer.','critical',8000);
     }else if(!stoppingTurn&&!stops.has(value))enqueue(value,prepared,onAccepted);
    }else if(reason instanceof ChatSendRejectedError){
     if(dispatching&&prepared){
      pauseQueuedItem(value,prepared);
      queueFeedback(value,'Could not send the queued message. Use Replay to retry.','critical',8000);
     }
     setConversationError(value,dispatching?'':preserveDraft?'Couldn’t send this message.':reason.message);
     if(restoreDraft)restoreDraft();
     else if(!value.draft&&!preserveDraft)value.draft=text;
     value.entries=value.entries.filter(item=>item.id!==messageId&&!responses.some(response=>response.id===item.id));
    }else{
     value.uncertain=true;
     setConversationError(value,'The response outcome could not be confirmed. Check the saved response before sending again.');
     if(dispatching&&!acknowledged)value.entries=value.entries.filter(item=>item.id!==messageId&&!responses.some(response=>response.id===item.id));
     for(const item of value.entries)if(item.status==='pending'){
      item.status='failed';
      if(item.kind==='assistant'&&!item.text.trim()&&!item.artifacts?.length){
       item.error='Check the saved response before sending again.';
       item.canRetry=false;
      }
     }
    }
   }
  }
  finally{
   backgroundQueriesOpen=false;
   clearWorkTimers();token.signal.removeEventListener('abort',clearWorkTimers);requests.delete(token);sendRequests.delete(value);
   if(!controls.has(value)){const pending=stops.get(value);stops.delete(value);pending?.resolve();value.stopping=false;}
   controls.delete(value);
   turns.delete(value);
   if(valid(value,token)){
    value.busy=false;value.workStartedAt=undefined;notify();void followSaved(value);
    if(inFlight)checkQueueAfterConflict(value,messageId);
    else void drainQueue(value);
   }
   finishTurn();
  }
  return true;
 }
 async function recommendComparison(value: LiveChatConversation, messageId: string, agentId: string, text: string) {
  if(!repository.recommendComparison||!text.trim())return;
  const entries=value.entries.filter(entry=>entry.comparison&&entry.savedMessage?.requestUserId===messageId)
   .sort((a,b)=>a.comparison!.index-b.comparison!.index);
  if(entries.length<2||entries.some(entry=>entry.status!=='completed'||!entry.text.trim()))return;
  const token=new AbortController();
  requests.add(token);
  try {
   const index=await repository.recommendComparison(agentId,text,entries.map(entry=>entry.text),token.signal);
   const winner=entries[index];
   if(valid(value,token)&&winner?.comparison&&entries.every(entry=>value.entries.includes(entry))){
    winner.comparison.recommended=true;
    notify();
   }
  }catch(reason){
   if(valid(value,token))sessionChanged(reason);
  }finally{requests.delete(token);}
 }
 async function selectComparison(groupId: string, entryId: string) {
  const value=active();
  if(!value?.persisted||!repository.selectComparison||!canChangeChatHistory(value))return;
  const entries=value.entries.filter(entry=>entry.comparison?.groupId===groupId);
  const entry=entries.find(item=>(item.viewId??item.id)===entryId&&item.status==='completed');
  if(entries.length<2||entries.some(item=>item.status==='pending')||!entry?.callId)return;
  const token=new AbortController();
  requests.add(token);
  value.messageMutation='comparison';
  stopFollowing();
  setConversationError(value,'');
  notify();
  try {
   const saved=await repository.selectComparison(value.id,entry.callId,token.signal);
   if(valid(value,token)){
    accept(value,saved);
    return { conversation:value, model:entry.model?.id };
   }
  }catch(reason){
   if(valid(value,token)&&!sessionChanged(reason))setConversationError(value,'Couldn’t confirm the selected response. Check the saved conversation.');
  }finally{
   requests.delete(token);
   if(valid(value,token)){value.messageMutation=undefined;notify();void followSaved(value);}
  }
 }
 async function changeSavedMessage(messageId: string, change: { feedback: ChatMessageFeedback } | { delete: true }) {
  const value=active();
  if(!value?.persisted||!canChangeChatHistory(value))return;
  const entry=value.entries.find(item=>item.id===messageId);
  if(!entry?.savedMessage)return;
  const vote='feedback' in change;
  if(vote ? !repository.messageFeedback||entry.kind!=='assistant'||entry.status!=='completed'||entry.savedMessage.feedbackAvailable===false
    : !repository.deleteFromMessage||entry.kind!=='user')return;
  const token=new AbortController();
  requests.add(token);
  invalidatePrefetch(value.id);
  value.messageMutation=vote?'feedback':'delete';
  stopFollowing();
  setConversationError(value,'');
  notify();
  try {
   if(vote){
    await repository.messageFeedback!(value.id,entry.id,change.feedback,token.signal);
    if(valid(value,token)&&value.entries.includes(entry))entry.savedMessage.feedback=change.feedback;
   }else{
    const saved=await repository.deleteFromMessage!(value.id,entry.id,token.signal);
    if(valid(value,token))accept(value,saved);
   }
  }catch(reason){
   if(valid(value,token)&&!sessionChanged(reason))setConversationError(value,vote?'Couldn’t save feedback. Try again.':'Couldn’t confirm the deletion. Check the saved conversation.');
  }finally{
   requests.delete(token);
   if(valid(value,token)){
    value.messageMutation=undefined;
    notify();
    void followSaved(value);
   }
  }
 }
 const requiresLeave=()=>[...sessions.values()].some(value=>value.draft.trim()||hasStagedFiles?.(value));
 return{state,get active(){return active();},get conversations(){return sessions;},get requiresLeaveGuard(){return requiresLeave();},get contextBlocked(){return[...sessions.values()].some(value=>value.stopping||value.uncertain);},load,open,openConversation,prefetch,newConversation,send,submit,stop,stopBackground,respondToInteraction,changeSavedMessage,selectComparison,dismissAttention,checkAttention,readArtifact,
  async replayQueued(messageId:string){const value=active();if(value)await drainQueue(value,messageId);},
  conversationInfo:info.state,setConversationInfoEnabled:info.setEnabled,
  requestConversationInfo(action:Parameters<typeof info.request>[1]){const value=active();if(value)info.request(value,action);},
  get searchQuery(){return search.query;},get attentionFilter(){return search.attention;},get searching(){return searching();},
  get searchMore(){return searchCursor?(searchRequest?'pending' as const:'available' as const):undefined;},
  get searchStatus(){return search.status;},visibleConversations,searchConversations,loadSearch,
  async readReference(reference:ConversationReference,signal:AbortSignal){
   if(!repository.readReference)throw new Error('This reference is unavailable.');
   return readForSession(signal,()=>repository.readReference!(reference,signal));
  },
  async resolveMentions(references:readonly ConversationReference[],signal:AbortSignal){
   if(!repository.resolveMentions)return new Map<string,string>();
   return readForSession(signal,()=>repository.resolveMentions!(references,signal));
  },
  async openArtifact(ref:ChatArtifactRef){
   const value=active();
   if(value?.artifact?.ref===ref&&value.artifact.failure?.retryable){
    if(!value.artifact.failure.retrying)await loadArtifact(value,value.artifact);
    return;
   }
   const candidates=value?.entries.flatMap(entry=>entry.artifacts??[]);
   const canonical=candidates?.find(item=>item===ref)??candidates?.reverse().find(item=>item.id===ref.id&&item.type===ref.type);
   const attention=value?.attentionMarkers?.find(marker=>marker.artifact?.id===ref.id)?.artifact;
   if(value&&canonical)await openArtifact(value,canonical);
   else if(value&&attention)await openArtifact(value,{...attention,state:'ready'});
   else if(value){
    const matchesCheckpoint=({checkpoint}:ChatEntry)=>checkpoint?.type==='event'&&checkpoint.action?.kind==='artifact'
     &&checkpoint.action.id===ref.id&&checkpoint.action.artifactType===ref.type;
    if(value.entries.some(entry=>matchesCheckpoint(entry)||entry.timeline?.some(item=>item.kind==='checkpoint'&&matchesCheckpoint(item.entry)))){
     await openArtifact(value,{id:ref.id,type:ref.type,title:'Artifact',state:'ready'});
    }
   }
  },
  async openAttentionArtifact(markerId:string){
   const value=active(),target=value?.attentionMarkers?.find(marker=>marker.id===markerId)?.artifact;
   if(!value||!target)return;
   const ref=value.entries.flatMap(entry=>entry.artifacts??[]).find(item=>item.id===target.id);
   if(ref?.state==='error')return;
   if(value.artifact?.ref.id!==target.id||value.artifact.status==='error')await openArtifact(value,ref??{...target,state:'ready'});
   else notify();
  },
  closeArtifact(){const value=active();if(value){value.artifact?.release?.();value.artifact=null;notify();}},
  setDraft(text:string,viewId?:string){
    const value=viewId===undefined?active():[...sessions.values()].find(conversation=>conversation.viewId===viewId);
    if(value){value.draft=text;bumpConversation(value);}
  },
  conversationVersion(conversation:LiveChatConversation){return `${mutationEpoch}:${conversationVersions.get(conversation)??0}`;},
  returnToList(){select(null);notify();},
  get chatAgents(){return chatAgents;},
  selectAgent(id:string){
    const value=active(), agent=chatAgents.find(option=>option.id===id);
    if(!value||!agent||!canSelectChatAgent(value)||hasStagedFiles?.(value)||chatTurnAgent(value).id===id)return false;
    value.selectedAgent=agent.id===value.agentId?undefined:agent;
    notify();
    return true;
  },
  async recover(){const value=active();if(value&&!value.busy&&value.errorRetryable!==false)await read(value,loadedHistory.has(value));},
  async retry(){const value=active();if(!value||value.busy||value.errorRetryable===false)return;await read(value);if(active()!==value||value.uncertain||value.error)return;const recent=[...value.entries].reverse(),last=recent.find(entry=>!entry.checkpoint),user=recent.find(entry=>entry.kind==='user');if(last&&['failed','cancelled'].includes(last.status)&&user)await send(user.text,user.id);},
  requestWorkspaceLeave(action:()=>void){if(!requiresLeave()){action();return;}leaveAction=action;state.leaveOpen=true;notify();},
  keepEditing(){state.leaveOpen=false;leaveAction=undefined;notify();},
  async discardChanges(){for(const value of sessions.values())value.draft='';const action=leaveAction;leaveAction=undefined;state.leaveOpen=false;notify();await settled();if(alive)action?.();},
  dispose(){
   if(!alive)return;
   alive=false;
   clearPrefetches();
   queueLifetime.abort();
   for(const timer of queueFeedbackTimers.values())clearTimeout(timer);
   queueFeedbackTimers.clear();
   info.close();stopFollowing();stopReading();clearSearch();
   const stopping=new Set([...savedStopRequests,...Array.from(stops.keys(),value=>sendRequests.get(value))]);
   for(const request of requests)if(!stopping.has(request))request.abort();
   for(const value of sessions.values())value.artifact?.release?.();
  },
 };
}
export type LiveChat=ReturnType<typeof createLiveChat>;
