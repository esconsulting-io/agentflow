import type { Artifact } from "./responses/artifacts.ts";
import type {ArtifactDraftOccurrence,ArtifactRendererLiteral} from './artifact-authoring';
export const artifactObject=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim());
const ordered=(value:unknown):unknown=>value instanceof Date?value.toISOString():Array.isArray(value)?value.map(ordered):artifactObject(value)?Object.fromEntries(Object.keys(value).sort().map(key=>[key,ordered(value[key])])):value;
export function artifactRevision(artifact:Artifact){return JSON.stringify(ordered({id:artifact.id,conversation:artifact.conversation_id,content:artifact.content,state:artifact.state,hash:artifact.content_hash,updated:artifact.updated_at}));}
export function artifactDraftMatches(actual:ArtifactRendererLiteral|null,expected:ArtifactRendererLiteral):boolean{if(!actual||actual.definition!==expected.definition)return false;try{return JSON.stringify(ordered(JSON.parse(actual.example)))===JSON.stringify(ordered(JSON.parse(expected.example)));}catch{return false;}}
function savedState(artifact:Artifact):Record<string,unknown>{
 const state=artifactObject(artifact.state)?artifact.state:{};
 if(state.discarded===true||typeof state.saved==='boolean'||text(state.saved_artifact_id))return state;
 const content=artifactObject(artifact.content)?artifact.content:{};
 return artifactObject(content.metadata)?content.metadata:{};
}
export function artifactSavedId(artifact:Artifact):string|null{
 const metadata=savedState(artifact);
 return text(metadata.saved_artifact_id)?metadata.saved_artifact_id:null;
}
export function readArtifactDraft(artifact:Artifact,identity:Pick<ArtifactDraftOccurrence,'artifactId'|'conversationId'|'attemptId'|'occurrenceId'>,capabilities:{edit:boolean;save:boolean},savedType:ArtifactDraftOccurrence['savedType']=null):ArtifactDraftOccurrence{
 if(artifact.id!==identity.artifactId||artifact.conversation_id!==identity.conversationId||artifact.artifact_type!=='draft_artifact_renderer'||!artifactObject(artifact.content))throw Error('Generated artifact instance identity could not be verified.');
 const content=structuredClone(artifact.content),mdx=content.mdx,metadata=savedState(artifact);
 const finalized=metadata.discarded===true||metadata.saved===true||text(metadata.saved_artifact_id)||savedType!==null;
 const draft:ArtifactRendererLiteral|null=artifactObject(mdx)&&typeof mdx.source==='string'&&artifactObject(content.example_data)?{kind:'a2mdx',definition:mdx.source,example:JSON.stringify(content.example_data,null,2)}:null;
 return{...identity,updatedAt:artifact.updated_at,revision:artifactRevision(artifact),draft,content,savedType,discarded:metadata.discarded===true,finalized:Boolean(finalized),canEdit:capabilities.edit&&!finalized,canSave:capabilities.save&&!finalized};
}
export function artifactDraftContent(content:Readonly<Record<string,unknown>>,draft:ArtifactRendererLiteral):Record<string,unknown>{
 if(draft.kind!=='a2mdx'||!draft.definition.trim())throw Error('Enter A2MDX source before saving.');
 let example:unknown;try{example=JSON.parse(draft.example);}catch{throw Error('Example data must be valid JSON.');}if(!artifactObject(example))throw Error('Example data must be a JSON object.');
 const finite=(value:unknown):void=>{if(typeof value==='number'&&!Number.isFinite(value))throw Error('Example data must contain finite numbers.');if(value&&typeof value==='object')for(const item of Object.values(value))finite(item);};finite(example);
 if(!artifactObject(content.mdx)||content.mdx.catalog_id!=='basic')throw Error('Only the basic A2MDX catalog is supported.');
 return{...structuredClone(content),mdx:{...structuredClone(content.mdx),catalog_id:'basic',source:draft.definition},example_data:example};
}
