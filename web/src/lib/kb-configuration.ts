import type {UpdateKnowledgeBaseRequest} from '@es-agentflow/sdk';
import {kbAvailabilityRecord as record,type KbAvailabilitySnapshot} from './kb-availability.ts';
import {kbConfigurationIcons,kbConfigurationAnimations} from './kb-configuration-options.ts';
export const kbConfigurationKeys=['description','tags','group','icon','icon_color','animation_type','chunk_size','overlap_percentage','website_url','max_crawl_depth','max_crawl_pages','crawl_delay','include_patterns','exclude_patterns'] as const;
export type KbConfigurationKey=typeof kbConfigurationKeys[number];
export type KbConfigurationValues=Record<KbConfigurationKey,string|string[]|number|null>;
export type KbConfigurationDraft=Record<KbConfigurationKey,string>;
export type KbConfigurationPatch=Partial<KbConfigurationValues>;
export interface KbConfigurationSnapshot{detail:KbAvailabilitySnapshot;sourceType:string;values:KbConfigurationValues;requiresReindex:boolean;requiresRefresh:boolean;canSave:boolean}
export interface KbConfigurationResult{ack:KbConfigurationSnapshot;current:KbConfigurationSnapshot|null;readbackError:string|null}
export interface KbConfigurationRepository{readonly key:string;read(id:string,signal:AbortSignal):Promise<KbConfigurationSnapshot>;save(before:KbConfigurationSnapshot,draft:KbConfigurationDraft,signal:AbortSignal):Promise<KbConfigurationResult>;detach():void;retire():void}
export class KbConfigurationWriteError extends Error{readonly kind:'rejected'|'forbidden'|'conflict'|'uncertain';readonly current:KbConfigurationSnapshot|null;constructor(kind:KbConfigurationWriteError['kind'],current:KbConfigurationSnapshot|null=null){super(kind);this.kind=kind;this.current=current;}}
const websiteKeys=new Set<KbConfigurationKey>(['website_url','max_crawl_depth','max_crawl_pages','crawl_delay','include_patterns','exclude_patterns']);
const listKeys=new Set<KbConfigurationKey>(['tags','include_patterns','exclude_patterns']);
const bounds:Partial<Record<KbConfigurationKey,[number,number]>>={chunk_size:[100,10000],overlap_percentage:[0,1],max_crawl_depth:[0,10],max_crawl_pages:[1,100],crawl_delay:[0,10]};
export function parseKbConfiguration(raw:unknown,detail:KbAvailabilitySnapshot,own:boolean):KbConfigurationSnapshot{
 if(!record(raw)||typeof raw.source_type!=='string'||typeof raw.requires_reindex!=='boolean'||typeof raw.requires_refresh!=='boolean'||raw.source_config!==null&&!record(raw.source_config)||raw.source_paths!==null&&(!Array.isArray(raw.source_paths)||raw.source_paths.some(item=>typeof item!=='string')))throw Error('Unverified knowledge base configuration.');
 const config=record(raw.source_config)?raw.source_config:{},website=config.website===undefined?{}:config.website;if(!record(website))throw Error('Unverified website configuration.');
 const values={} as KbConfigurationValues;
 for(const key of kbConfigurationKeys){let value:unknown=websiteKeys.has(key)?key==='website_url'?Array.isArray(raw.source_paths)?raw.source_paths[0]??null:null:website[key]??null:raw[key];
  if(listKeys.has(key)){if(value===null&&websiteKeys.has(key))value=[];if(!Array.isArray(value)||value.some(item=>typeof item!=='string'))throw Error('Unverified configuration list.');values[key]=[...value];}
  else if(bounds[key]){if(value!==null&&(typeof value!=='number'||!Number.isFinite(value)))throw Error('Unverified numeric configuration.');values[key]=value;}
  else{if(value!==null&&typeof value!=='string')throw Error('Unverified configuration text.');values[key]=value;}
 }
 return{detail,sourceType:raw.source_type,values,requiresReindex:raw.requires_reindex,requiresRefresh:raw.requires_refresh,canSave:detail.editable&&own};
}
export function kbConfigurationDraft(before:KbConfigurationSnapshot):KbConfigurationDraft{return Object.fromEntries(kbConfigurationKeys.map(key=>{const value=before.values[key];return[key,Array.isArray(value)?value.join('\n'):value===null?'':String(value)];})) as KbConfigurationDraft;}
export function kbConfigurationChanges(before:KbConfigurationSnapshot,draft:KbConfigurationDraft){
 const original=kbConfigurationDraft(before),patch:KbConfigurationPatch={},errors:Partial<Record<KbConfigurationKey,string>>={};
 for(const key of kbConfigurationKeys){if(draft[key]===original[key])continue;const raw=draft[key];if(typeof raw!=='string'){errors[key]='Enter a supported value.';continue;}if(websiteKeys.has(key)&&before.sourceType!=='website'){errors[key]='Crawl settings require an existing website knowledge base.';continue;}
  let value:string|string[]|number|null=raw;
  if(listKeys.has(key))value=raw.split(/\r?\n/).map(item=>item.trim()).filter(Boolean);
  else if(bounds[key]){const [min,max]=bounds[key]!;value=raw.trim()===''?null:Number(raw);if(value===null?key!=='chunk_size':!Number.isFinite(value)||value<min||value>max||key==='overlap_percentage'&&value===max||['chunk_size','max_crawl_depth','max_crawl_pages'].includes(key)&&!Number.isInteger(value)){errors[key]=key==='chunk_size'?'Use auto sizing or a whole number from 100 to 10,000.':key==='overlap_percentage'?'Enter a fraction from 0 up to, but not including, 1.':`Enter ${key==='crawl_delay'?'a number':'a whole number'} from ${min} to ${max}.`;continue;}}
  else if(key==='website_url'){value=raw.trim();try{const url=new URL(value);if(!['https:','http:'].includes(url.protocol)||url.username||url.password)throw Error();}catch{errors[key]='Enter an HTTP or HTTPS website URL without credentials.';continue;}}
  else if(key==='icon'&&!kbConfigurationIcons.includes(raw)){errors[key]='Choose a supported icon.';continue;}
  else if(key==='animation_type'&&!kbConfigurationAnimations.includes(raw)){errors[key]='Choose a supported animation.';continue;}
  if(JSON.stringify(value)!==JSON.stringify(before.values[key]))patch[key]=value;
 }
 return{patch:patch as Pick<UpdateKnowledgeBaseRequest,KbConfigurationKey>,errors};
}
export function kbConfigurationMatches(snapshot:KbConfigurationSnapshot,patch:KbConfigurationPatch){return Object.entries(patch).every(([key,value])=>JSON.stringify(snapshot.values[key as KbConfigurationKey])===JSON.stringify(value));}
