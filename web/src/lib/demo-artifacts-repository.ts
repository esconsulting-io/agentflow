import { ArtifactDetailsConflict, artifactDetailsBaseline, artifactDetailsFields, artifactDetailsMatch, canEditArtifactDetails } from './artifact-details.ts';
import type { ArtifactDetailsFields } from './artifact-details.ts';
import {ArtifactWriteError,parseArtifactsHost,parseArtifactTypes} from './artifacts.ts';
import type {ArtifactsRepository} from './artifacts-repository';
import type {ArtifactAuthoringIntent,ArtifactAuthoringRequest} from './artifact-authoring';
import {createDemoArtifactsAuthoring} from './demo-artifacts-authoring.ts';
export function createDemoArtifactsRepository(fetcher:typeof fetch=fetch):ArtifactsRepository{
 let manualTypes:Record<string,unknown>[]|null=null;
 const created=new Map<string,Record<string,unknown>>(),drafts=new Map<string,{context:string;artifact:Record<string,unknown>;typeId:string|null}>(),assignments=new Set<string>();
 const detailChanges = new Map<string, Partial<ArtifactDetailsFields>>();
 const tenantChanges=new Map<string,boolean>(),scopeChanges=new Map<string,boolean>();
 const effective=(types:Record<string,unknown>[],context:string):Record<string,unknown>[]=>types.map(t=>({...t, ...detailChanges.get(String(t.id)), available:scopeChanges.get(context+':'+t.id)??tenantChanges.get(String(t.id))??t.available}));
 async function read(view:string,context:string,signal:AbortSignal,id?:string){
  const url=new URL('/demo/artifacts.json',location.origin);url.searchParams.set('view',view);url.searchParams.set('context',context);if(id)url.searchParams.set('id',id);
  const response=await fetcher(url,{signal,cache:'no-store'});if(!response.ok)throw Error('Artifact request failed.');const value=await response.json();signal.throwIfAborted();
  if(Object.hasOwn(value,'result'))return value.result;
  manualTypes=value.types;const types=effective([...value.types,...created.values()],context);return view==='type'?types.find(t=>t.id===id):view==='types'?types:value[view];
 }
 function manualAuthoring(view:string,body:Record<string,unknown>):unknown{
  const intent=body.intent as ArtifactAuthoringIntent;
  if(view==='authoring-send'){
   const conversationId=typeof body.conversationId==='string'?body.conversationId:'demo-artifact-chat-'+intent.id,id='demo-renderer-'+intent.id;
   if(!drafts.has(id))drafts.set(id,{context:intent.contextKey,typeId:null,artifact:{id,conversation_id:conversationId,artifact_type:'draft_artifact_renderer',content:{label:intent.seed.label,description:intent.seed.description,mdx:{catalog_id:'basic',source:'@surface example catalog=basic\n@root\n<Card id="summary" title="Artifact example"><Text id="title">{{ /title }}</Text><Text id="description">{{ /description }}</Text></Card>'},example_data:{'/title':intent.seed.label,'/description':intent.seed.description}},content_hash:'demo-'+id,resolved_review_marker_id:null,created_by_part_id:null,updated_by_part_id:null,state:{},preview:null,created_at:new Date().toISOString(),updated_at:new Date().toISOString()}});
   return{conversationId,text:'Here is a renderer draft using your name and description.',artifacts:[structuredClone(drafts.get(id)!.artifact)]};
  }
  if(view==='read-assignment')return assignments.has(intent.id+':'+(body.type as {id:string}).id);
  if(view==='assign-type'){assignments.add(intent.id+':'+(body.type as {id:string}).id);return true;}
  const entry=drafts.get(String(body.artifactId));if(!entry||entry.context!==intent.contextKey)throw new ArtifactWriteError(true);
  if(view==='draft')return structuredClone(entry.artifact);
  if(view==='discard-draft'){if(entry.typeId)throw new ArtifactWriteError(true);entry.artifact.state={discarded:true};return true;}
  if(view==='save-draft'){if(entry.typeId)throw new ArtifactWriteError(true);entry.artifact.content=structuredClone(body.content);entry.artifact.content_hash=crypto.randomUUID();entry.artifact.updated_at=new Date().toISOString();return structuredClone(entry.artifact);}
  if(view==='draft-type')return entry.typeId?structuredClone(created.get(entry.typeId)):null;
  if(view==='finalize-draft'){
   if(entry.typeId)return structuredClone(created.get(entry.typeId));
   const content=entry.artifact.content as Record<string,unknown>,mdx=content.mdx as Record<string,unknown>,id='demo-type-'+intent.id;
   const type={...manualTypes![0],id,name:'custom_artifact_'+(created.size+1),label:intent.seed.label,description:intent.seed.description,origin:'user',source:'custom',is_system:false,available:true,mdx_source:mdx.source,example_data:content.example_data,render_spec:null,example_content:null};
   created.set(id,type);entry.typeId=id;entry.artifact.state={saved:true,saved_artifact_id:id};return structuredClone(type);
  }
  throw Error('Unknown preview artifact operation.');
 }
 async function authoringCall(view:string,body:Record<string,unknown>,request:ArtifactAuthoringRequest){
  request.signal?.throwIfAborted();if(request.cancelled)throw Error('Artifact authoring was cancelled.');if(manualTypes)return manualAuthoring(view,body);
  const url=new URL('/demo/artifacts.json',location.origin);url.searchParams.set('view',view);
  const response=await fetcher(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:request.signal});
  if(!response.ok)throw new ArtifactWriteError(response.status>=400&&response.status<500&&response.status!==408);if(request.cancelled)throw Error('Artifact authoring was cancelled.');return(await response.json()).result;
 }
 return{
  mode:'demo',recovery:{current:null},authoring:createDemoArtifactsAuthoring(authoringCall),
  async host(context,signal){return parseArtifactsHost(await read('host',context,signal));},
  async listTypes(context,signal){return parseArtifactTypes(await read('types',context,signal));},
  async retrieveType(context,id,signal){return parseArtifactTypes([await read('type',context,signal,id)])[0];},
  async updateDetails(command, signal) {
   signal.throwIfAborted();
   if (manualTypes) {
    const record = parseArtifactTypes(effective([...manualTypes, ...created.values()], command.context)).find(type => type.id === command.id);
    if (!record || !canEditArtifactDetails(record)) throw new ArtifactWriteError(true);
    const current = artifactDetailsFields(record);
    const expected = artifactDetailsBaseline(command);
    if (!artifactDetailsMatch(current, expected)) {
     const error = new ArtifactWriteError(true);
     error.cause = new ArtifactDetailsConflict('Artifact details changed.');
     throw error;
    }
    detailChanges.set(command.id, { ...detailChanges.get(command.id), ...command.changes });
    return { ...record, ...command.changes };
   }
   const url = new URL('/demo/artifacts.json', location.origin);
   url.searchParams.set('view', 'details');
   const response = await fetcher(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(command), signal });
   if (!response.ok) throw new ArtifactWriteError(response.status >= 400 && response.status < 500 && response.status !== 408);
   return parseArtifactTypes([(await response.json()).result])[0]!;
  },
  async setAvailability(command,signal){
   signal.throwIfAborted();if(manualTypes){if(command.mode==='tenant')tenantChanges.set(command.id,command.available);else scopeChanges.set(command.context+':'+command.id,command.available);return parseArtifactTypes(effective([...manualTypes,...created.values()],command.context)).find(t=>t.id===command.id)!;}
   const url=new URL('/demo/artifacts.json',location.origin);url.searchParams.set('view','availability');const response=await fetcher(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(command),signal});if(!response.ok)throw new ArtifactWriteError([400,401,403,404,409,422].includes(response.status));return parseArtifactTypes([(await response.json()).result])[0];
  },
 };
}
