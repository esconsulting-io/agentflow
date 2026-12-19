import type { KnowledgeBaseContentPage } from "./responses/knowledge-bases.ts";
export interface KnowledgeBaseContentRow {id:string;source:string;chunk:number|null;content:string}
export type KnowledgeBaseContentSort={field:'source'|'chunk'|'content';direction:'asc'|'desc'}|null;
export function knowledgeBaseContentRows(page:KnowledgeBaseContentPage|null):{rows:KnowledgeBaseContentRow[];error:string|null}{
 if(!page)return{rows:[],error:null};
 return{rows:page.chunks.map((chunk,index)=>({id:JSON.stringify([chunk.id,index]),source:typeof chunk.metadata.title==='string'&&chunk.metadata.title.trim()?chunk.metadata.title:chunk.source_file,chunk:Number.isFinite(chunk.chunk_index)?chunk.chunk_index+1:null,content:chunk.content})),error:null};
}
export function sortKnowledgeBaseContent(rows:readonly KnowledgeBaseContentRow[],sort:KnowledgeBaseContentSort):KnowledgeBaseContentRow[]{
 if(!sort)return[...rows];return[...rows].sort((a,b)=>{const left=sort.field==='source'?a.source||'Document':a[sort.field],right=sort.field==='source'?b.source||'Document':b[sort.field];const order=typeof left==='number'&&typeof right==='number'?left-right:String(left??'').localeCompare(String(right??''),undefined,{numeric:true,sensitivity:'base'});return order*(sort.direction==='asc'?1:-1);});
}
export function knowledgeBaseContentExcerpt(content:string):string{return content.length<=320?content:content.slice(0,319).trimEnd()+'…';}
