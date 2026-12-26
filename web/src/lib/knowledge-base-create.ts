import type { FileUploadItem } from '@es-agentflow/acorn-ui-vue';
export interface KnowledgeBaseCreateDraft {
  embeddingModel:string;
  imageTextModel:string;
  source:'files'|'website';name:string;description:string;group:string;tags:string;visibility:string;icon:string;iconColor:string;
  websiteUrl:string;maxDepth:string;maxPages:string;crawlDelay:string;includePatterns:string;excludePatterns:string;
  chunkSize:string;chunkOverlap:string;chunkStrategy:string;vectorDatabase:string;autoLabels:boolean;enrichmentSchema:string;metadata:string;
  multiVector:boolean;multiVectorFields:string[];fieldAlphas:Record<string,string>;
}
export function defaultKnowledgeBaseDraft():KnowledgeBaseCreateDraft {
  return {source:'files',embeddingModel:'',imageTextModel:'native-only',name:'',description:'',group:'',tags:'',visibility:'private',icon:'book',iconColor:'blue',websiteUrl:'',maxDepth:'3',maxPages:'20',crawlDelay:'1',includePatterns:'',excludePatterns:'',chunkSize:'1200',chunkOverlap:'180',chunkStrategy:'',vectorDatabase:'pgvector',autoLabels:false,enrichmentSchema:'',metadata:'',multiVector:false,multiVectorFields:[],fieldAlphas:{}};
}
export const mayContainPdf=(file:File)=>/\.(pdf|zip)$/i.test(file.name);
export const knowledgeBaseFileAccept='.pdf,.txt,.md,.docx,.html,.json,.csv,.zip';
export function validateKnowledgeBaseFiles(files:readonly File[]):string|null {
  const extensions=new Set(knowledgeBaseFileAccept.split(','));
  return files.some(file=>!extensions.has('.'+file.name.split('.').at(-1)?.toLowerCase())) ? 'Unsupported file type. Choose PDF, TXT, MD, DOCX, HTML, JSON, CSV or ZIP.' : null;
}
export function validateKnowledgeBaseCommon(draft:KnowledgeBaseCreateDraft,items:readonly FileUploadItem[]):Record<string,string> {
  const errors:Record<string,string>={};
  if(!draft.name.trim())errors.name='Name is required';
  if(draft.source==='files'&&!items.length)errors.files='At least one file is required';
  if(draft.source==='website')Object.assign(errors,validateKnowledgeBaseWebsite(draft));
  return errors;
}
export function normalizeKnowledgeBaseWebsiteUrl(value:string):string {
  const raw=value.trim();
  if(!raw||raw.startsWith('//')||/^https?:/i.test(raw)||/^(data|file|ftp|ftps|javascript|mailto|ssh|tel|urn|ws|wss):/i.test(raw))return raw;
  const authority=raw.split(/[/?#]/,1)[0]!;
  if(authority.includes('@'))return raw;
  const port=/:\d+$/.test(authority),host=authority.replace(/:\d+$/,'');
  const label=/^[\p{L}\p{N}](?:[\p{L}\p{N}-]*[\p{L}\p{N}])?$/u;
  const labels=host.split('.');
  const recognized=/^\[[0-9a-f:.]+\](?::\d+)?$/i.test(authority)||host.toLowerCase()==='localhost'||/^(?:\d{1,3}\.){3}\d{1,3}$/.test(host)||(labels.length>1&&labels.every(part=>label.test(part)))||(port&&label.test(host));
  return recognized?`https://${raw}`:raw;
}
export function splitKnowledgeBasePatterns(raw:string):string[]{return raw.split(/[,\n]/).map(value=>value.trim()).filter(Boolean);}
export function validateKnowledgeBaseWebsite(draft:KnowledgeBaseCreateDraft):Record<string,string>{
  const errors:Record<string,string>={};
  if(!draft.websiteUrl.trim())errors.websiteUrl='Website URL is required';
  else {try{const url=new URL(normalizeKnowledgeBaseWebsiteUrl(draft.websiteUrl));if(!['http:','https:'].includes(url.protocol))throw new Error('Unsupported scheme');}catch{errors.websiteUrl='Enter a valid HTTP or HTTPS URL';}}
  for(const[key,max,label]of[['maxDepth',10,'Maximum depth'],['maxPages',100,'Maximum pages']]as const){const raw=draft[key].trim(),value=Number(raw);if(raw&&(!Number.isFinite(value)||!Number.isInteger(value)||value<1||value>max))errors[key]=`${label} must be an integer between 1 and ${max}`;}
  const delay=Number(draft.crawlDelay);if(draft.crawlDelay.trim()&&(!Number.isFinite(delay)||delay<0.5||delay>10||Math.abs(delay*2-Math.round(delay*2))>1e-8))errors.crawlDelay='Delay must be between 0.5 and 10 seconds in steps of 0.5';
  return errors;
}
export const knowledgeBaseVectorFields=['title','section_title','summary','description'] as const;
export function effectiveKnowledgeBaseOverlap(draft:KnowledgeBaseCreateDraft):{percentage:number;characters:number;changed:boolean}|null{
 if(!draft.chunkSize.trim()||!draft.chunkOverlap.trim())return null;
 const size=Number(draft.chunkSize),overlap=Number(draft.chunkOverlap);
 if(!Number.isInteger(size)||size<200||size>4000||!Number.isInteger(overlap)||overlap<0||overlap>Math.floor(size/2))return null;
 const percentage=Math.round(Math.min(.25,Math.max(.05,overlap/size))*10000)/10000;
 return{percentage,characters:Math.round(size*percentage),changed:Math.abs(percentage-overlap/size)>1e-8};
}
export function parseKnowledgeBaseJson(raw:string):Record<string,unknown>|undefined{
 if(!raw.trim())return undefined;const value:unknown=JSON.parse(raw);
 if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('A JSON object is required');return value as Record<string,unknown>;
}
export function validateKnowledgeBaseAdvanced(draft:KnowledgeBaseCreateDraft):Record<string,string>{
 const errors:Record<string,string>={},size=Number(draft.chunkSize),overlap=Number(draft.chunkOverlap);
 if(draft.chunkSize.trim()&&(!Number.isInteger(size)||size<200||size>4000))errors.chunkSize='Enter a whole number between 200 and 4000 for chunk size.';
 if(draft.chunkOverlap.trim()&&(!Number.isInteger(overlap)||overlap<0||draft.chunkSize.trim()&&Number.isInteger(size)&&overlap>Math.floor(size/2)))errors.chunkOverlap='Enter a whole number between 0 and half the chunk size for overlap.';
 for(const[key,label]of[['enrichmentSchema','Enrichment schema JSON'],['metadata','Knowledge base metadata JSON']]as const){
  const raw=draft[key];if(!raw.trim())continue;let value:unknown;try{value=JSON.parse(raw);}catch{errors[key]=`${label} must be valid JSON`;continue;}
  if(!value||typeof value!=='object'||Array.isArray(value))errors[key]=`${label} must be a JSON object`;
 }
 if(draft.multiVector){
  if(!draft.multiVectorFields.length)errors.multiVectorFields='Select at least one multi-vector field';
  for(const field of knowledgeBaseVectorFields){const raw=draft.fieldAlphas[field];if(raw===undefined||!raw.trim())continue;const value=Number(raw);if(!Number.isFinite(value)||value<0||value>1)errors[`alpha:${field}`]=`${field} alpha must be between 0 and 1`;}
 }
 return errors;
}
