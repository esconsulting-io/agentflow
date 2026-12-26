import { z } from 'zod';
import { defaultKnowledgeBaseDraft, type KnowledgeBaseCreateDraft } from './knowledge-base-create.ts';

const text = z.string().trim().min(1);
const settings = z.strictObject({
  name:text, description:text, group:text, tags:z.array(text).min(1).max(5),
  icon:z.enum(['book','article','beaker','calculator','calendar','business_center']),
  icon_color:z.enum(['blue','green','purple','orange','gray']),
  chunking_strategy:z.enum(['recursive','markdown','html','code','json']),
  chunk_size:z.int().min(200).max(4000), overlap_percent:z.int().min(0).max(25),
});
export const settingsPreview = z.object({suggestions:z.object({settings})});
export type SuggestSettings = (source:{files:File[]}|{url:string}, signal:AbortSignal)=>Promise<z.infer<typeof settings>>;

export function applySuggestions(draft:KnowledgeBaseCreateDraft, suggestion:z.infer<typeof settings>){
  const next={...draft}, defaults=defaultKnowledgeBaseDraft();
  for(const key of ['name','description','group'] as const){
    if(!draft[key].trim())next[key]=suggestion[key];
  }
  if(!draft.tags.trim())next.tags=suggestion.tags.join(', ');
  if(draft.icon===defaults.icon)next.icon=suggestion.icon;
  if(draft.iconColor===defaults.iconColor)next.iconColor=suggestion.icon_color;
  if(!draft.chunkStrategy && draft.chunkSize===defaults.chunkSize && draft.chunkOverlap===defaults.chunkOverlap){
    next.chunkStrategy=suggestion.chunking_strategy;
    next.chunkSize=String(suggestion.chunk_size);
    next.chunkOverlap=String(Math.round(suggestion.chunk_size*suggestion.overlap_percent/100));
  }
  return next;
}
