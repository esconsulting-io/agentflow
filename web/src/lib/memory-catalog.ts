import { legacyCopy } from "./standalone-access.ts";
export interface SavedMemory {id:string;kind:'core'|'archival';content:string;scope:'user'|'agent';agent_id:string|null;source_conversation_id:string|null;valid_until:string|null;created_at:string;updated_at:string}
export interface MemoryFilter {scope:'user'|'all';kind:'core'|'archival'|null}
export interface MemoryPage {memories:SavedMemory[];total:number;limit:number;nextCursor:string|null}
export interface MemoryCreationDraft {kind:'core'|'archival';content:string}
export interface MemoryCreationResult {receipt:SavedMemory;current:SavedMemory|null}
export type MemoryDeleteResult={state:'absent'}|{state:'changed'|'present';memory:SavedMemory};
export interface MemoryDeletionView {phase:'idle'|'confirming'|'deleting'|'uncertain'|'checking'|'rejected';message:string;canDelete:boolean;blocked:boolean;supported:boolean}
export class MemoryDeleteError extends Error {kind:'not-started'|'rejected'|'uncertain';constructor(kind:MemoryDeleteError['kind']){super(kind==='not-started'?'The deletion could not start. Reload the current memory before deciding again.':kind==='rejected'?'The deletion was rejected. Reload this memory before deciding again.':'The deletion outcome is unconfirmed. Check the current memory before deciding again.');this.kind=kind;}}
export interface MemoryCatalogRepository {key:string;list(filter:MemoryFilter,cursor:string|null,signal:AbortSignal):Promise<MemoryPage>;read(id:string,signal:AbortSignal):Promise<SavedMemory|null>;create?(draft:MemoryCreationDraft,signal:AbortSignal):Promise<MemoryCreationResult>;remove?(before:SavedMemory,signal:AbortSignal):Promise<MemoryDeleteResult>;retire():void}
export interface MemoryDetailView {id:string;record:SavedMemory|null;state:'loading'|'ready'|'missing'|'error';message:string}
export class MemoryCatalogSessionError extends Error {kind:'session'|'shared'|'scope-required';constructor(kind:MemoryCatalogSessionError['kind']='session',legacy=false){super(kind==='scope-required'?(legacy?legacyCopy.memory:'Choose a verified scope to open your saved memories.'):kind==='shared'?'This workspace uses shared settings. Personal memory controls are unavailable.':'Your session ended. Return to your workspace to load your saved memories.');this.kind=kind;}}
const record=(v:unknown):v is Record<string,unknown>=>Boolean(v)&&typeof v==='object'&&!Array.isArray(v);
function timestamp(value:unknown):value is string{
 if(typeof value!=='string'||!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)?$/.test(value)||!Number.isFinite(Date.parse(value))||Number(value.slice(0,4))<1)return false;
 const date=value.slice(0,10),[hour,minute,second]=value.slice(11,19).split(':').map(Number),calendar=new Date(date+'T00:00:00Z');
 return Number.isFinite(calendar.getTime())&&calendar.toISOString().slice(0,10)===date&&hour<24&&minute<60&&second<60;
}
const nullableText=(v:unknown):v is string|null=>v===null||typeof v==='string'&&Boolean(v.trim());
export function parseSavedMemory(value:unknown):SavedMemory{
 if(!record(value)||typeof value.id!=='string'||!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value.id)||value.kind!=='core'&&value.kind!=='archival'||typeof value.content!=='string'||value.scope!=='user'&&value.scope!=='agent'||!nullableText(value.agent_id)||value.scope==='user'&&value.agent_id!==null||value.scope==='agent'&&!value.agent_id||!nullableText(value.source_conversation_id)||!(value.valid_until===null||timestamp(value.valid_until)&&/(?:Z|[+-]\d\d:\d\d)$/.test(value.valid_until))||!timestamp(value.created_at)||!timestamp(value.updated_at))throw Error('The saved memory could not be verified.');
 return{id:value.id,kind:value.kind,content:value.content,scope:value.scope,agent_id:value.agent_id,source_conversation_id:value.source_conversation_id,valid_until:value.valid_until,created_at:value.created_at,updated_at:value.updated_at};
}
export function parseMemoryPage(value:unknown,filter:MemoryFilter,cursor:string|null,limit=25):MemoryPage{
 if(!record(value)||!Array.isArray(value.memories)||value.limit!==limit||typeof value.total!=='number'||!Number.isSafeInteger(value.total)||value.total<0||value.next_cursor!==null&&(typeof value.next_cursor!=='string'||!value.next_cursor||value.next_cursor===cursor))throw Error('The saved-memory page could not be verified.');
 const memories=value.memories.map(parseSavedMemory),next=value.next_cursor,complete=next===null?memories.length<=limit&&(cursor!==null||memories.length===value.total):memories.length===limit&&memories.length<value.total;
 if(!complete||memories.length>value.total||new Set(memories.map(m=>m.id)).size!==memories.length||memories.some(m=>filter.scope==='user'&&m.scope!=='user'||filter.kind!==null&&m.kind!==filter.kind))throw Error('The saved-memory page is incomplete or inconsistent.');
 return{memories,total:value.total,limit,nextCursor:next};
}
export function memoryDate(value:string){const time=new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(value)?value:value+'Z');return Number.isFinite(time.getTime())?new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short'}).format(time):value;}
