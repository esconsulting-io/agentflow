import type { DocumentContent } from "./responses/knowledge-bases.ts";
import type {KnowledgeBaseFileRow} from './knowledge-base-files.ts';
export type KnowledgeBaseDocumentKind='markdown'|'code'|'table'|'text'|'docx'|'pdf'|'image'|'audio'|'unsupported';
export interface KnowledgeBaseDocumentPreview {title:string;source:string;type:string;size:number;text:string;kind:KnowledgeBaseDocumentKind;language:string;fallback:string|null}
export type KnowledgeBaseDocumentPreviewState={status:'loading'|'error';row:KnowledgeBaseFileRow;key:string}|{status:'ready';row:KnowledgeBaseFileRow;key:string;document:KnowledgeBaseDocumentPreview};
export function knowledgeBaseDocumentKind(raw:string):KnowledgeBaseDocumentKind{
 const value=raw.trim().toLowerCase().replace(/^\./,''),type=value.includes('/')?value:value.match(/\.([a-z0-9]+)$/)?.[1]??value;
 if(['csv','xls','xlsx','text/csv','application/vnd.ms-excel','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'].includes(type))return'table';
 if(['md','markdown','text/markdown','text/x-markdown'].includes(type))return'markdown';
 if(['css','html','js','jsx','json','py','ts','tsx','vue','application/json','application/ld+json','text/html','text/css','text/javascript','application/javascript'].includes(type))return'code';
 if(['pdf','application/pdf'].includes(type))return'pdf';
 if(['docx','application/vnd.openxmlformats-officedocument.wordprocessingml.document'].includes(type))return'docx';
 if(type.startsWith('image/')||['gif','jpeg','jpg','png','svg','webp'].includes(type))return'image';
 if(type.startsWith('audio/')||['aac','m4a','mp3','ogg','wav','webm'].includes(type))return'audio';
 if(!type||['txt','text/plain'].includes(type)||type.startsWith('text/'))return'text';
 return'unsupported';
}
export function mapKnowledgeBaseDocument(row:KnowledgeBaseFileRow,response:DocumentContent):KnowledgeBaseDocumentPreview{
 const full=response.full_content,type=response.media_type??row.contentType??row.type,text=typeof full==='string'?full:response.content,kind=knowledgeBaseDocumentKind(type||row.name);
 const languages:Record<string,string>={json:'json','application/json':'json','application/ld+json':'json',html:'html','text/html':'html',css:'css','text/css':'css',js:'javascript',jsx:'javascript','text/javascript':'javascript','application/javascript':'javascript',py:'python',ts:'typescript',tsx:'typescript',vue:'vue'};
 const normalized=type.toLowerCase().replace(/^\./,''),language=languages[normalized]??languages[row.name.split('.').at(-1)?.toLowerCase()??'']??'plaintext';
 const fallback=kind==='pdf'?'PDF preview requires a host-supplied URL or blob.':kind==='image'?'Image preview requires a host-supplied URL or blob.':kind==='audio'?'Audio preview requires a host-supplied URL or blob.':kind==='unsupported'?'Preview unavailable for this file type.':!text.trim()?'No preview content available.':null;
 return{title:row.name,source:row.knowledgeBase,type,size:response.size,text,kind,language,fallback};
}
export function knowledgeBaseDocumentSize(size:number):string{return size<1024?`${size} B`:size<1024*1024?`${Math.round(size/102.4)/10} KB`:`${Math.round(size/104857.6)/10} MB`;}
