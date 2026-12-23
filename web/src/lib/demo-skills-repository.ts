import { availabilitySource } from './resource-availability.ts';
import { loadDemoResourceCatalog } from './resource-catalog.ts';
import { skillsContextKey } from './skills.ts';
import type { SkillsDetail, SkillsRecord } from './skills.ts';
import type { SkillsRepository } from './skills-repository.ts';
import type { WorkspaceContext } from './workspace-scope.ts';
import { parseSkillsDetail } from './skills-preview.ts';
import { demoSkillsImportPreview, parseSkillsImportPreview, SkillsImportError } from './skills-import.ts';
import { SkillsSaveError } from './skills-save.ts';
import type { SkillsSavePayload } from './skills-save.ts';
import {applySkillsAvailability,skillsAvailabilityPolicy,skillsAvailabilityTarget,SkillsAvailabilityError} from './skills-availability.ts';
import type {SkillsAvailabilityBinding} from './skills-availability.ts';
import type { ScopedResourceBinding } from "./responses/resources/admin_scopes.ts";
import {SkillsDeleteError,SkillsMissingError} from './skills-delete.ts';

const demoSaved = new Map<string, Map<string, SkillsDetail>>(), demoContents = new Map<string, Map<string, Record<string,string>>>();
const demoEnablement=new Map<string,Map<string,boolean>>(),demoBindings=new Map<string,ScopedResourceBinding[]>();
const demoRemoved=new Map<string,Set<string>>();

const sampleFiles: Record<string, string> = {
  'references/guide.md': '# Scheduling guide\n\nConfirm the customer, time zone, appointment duration and available time before preparing the booking.',
  'scripts/check.py': 'print("ready")\n',
};

export function createDemoSkillsRepository(context: WorkspaceContext): SkillsRepository {
  const key = skillsContextKey(context), scoped = context.path !== null;
  const availabilityTarget=skillsAvailabilityTarget(context),tenantKey=context.provider.provider_id;
  const enablement=demoEnablement.get(tenantKey)??new Map<string,boolean>();demoEnablement.set(tenantKey,enablement);
  const bindings=demoBindings.get(key)??[];demoBindings.set(key,bindings);
  const target = { provider: context.provider.provider_id, scopeType: context.path?.scope.scope_type ?? 'tenant', scopeId: context.path?.scope.scope_id ?? '' };
  const saved = demoSaved.get(key) ?? new Map<string, SkillsDetail>(), contents = demoContents.get(key) ?? new Map<string,Record<string,string>>();
  demoSaved.set(key, saved);demoContents.set(key, contents);
  const removed=demoRemoved.get(key)??new Set<string>();demoRemoved.set(key,removed);
  const seedDetail = (record: SkillsRecord): SkillsDetail => parseSkillsDetail({ ...record, body: `# ${record.name}\n\n${record.description}`, revision: 1, required_tools: [], files: record.id === 'skill-scheduling' ? Object.entries(sampleFiles).map(([path,content]) => ({path,size:content.length})) : [] });
  async function applyPolicy<T extends Pick<SkillsRecord,'id'|'name'|'available'>>(rows:T[],signal:AbortSignal):Promise<T[]> {
    const raw=await read('effective','',signal);
    const base=rows.map(row=>({...row,available:enablement.get(row.id)??row.available}));
    const policy=Array.isArray(raw)?{provider_id:tenantKey,path:availabilityTarget.path,config:{},sources:[],tool_decisions:[],resource_bindings:bindings,resource_decisions:[]}:skillsAvailabilityPolicy(raw,availabilityTarget);
    return applySkillsAvailability(base,policy,availabilityTarget).map((row,i)=>({...row,
      availabilitySource:availabilitySource(context.path,policy,'skill',[row.id,row.name],base[i]!.available),
    }));
  }
  async function writeAvailability(view:'set-enabled'|'upsert-binding',body:{id:string;enabled:boolean}|SkillsAvailabilityBinding,signal:AbortSignal):Promise<void>{
    signal.throwIfAborted();let response:Response;
    try{response=await fetch('/demo/catalogs/skills.json?'+new URLSearchParams({...target,view}),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal});}
    catch{throw new SkillsAvailabilityError('Availability outcome is not confirmed.','unknown');}
    const demo=()=>{if('id'in body)enablement.set(body.id,body.enabled);else bindings.push({id:null,provider:body.provider,scope_type:body.scope_type,scope_id:body.scope_id,resource_type:'skill',resource_id:body.resource_id,binding_action:body.binding_action,binding_document:body.binding_document,inheritance_policy:'inherit',included_external_scope_ids:[],excluded_external_scope_ids:[],created_at:null,updated_at:null});};
    if([404,405].includes(response.status)){demo();return;}
    if(!response.ok)throw new SkillsAvailabilityError('Unable to change availability.',response.status>=500||response.status===408?'unknown':'rejected');
    try{const raw:unknown=await response.json();if(Array.isArray(raw)){demo();return;}if((raw as {accepted?:unknown})?.accepted!==true)throw new Error('Invalid acknowledgment.');}
    catch{throw new SkillsAvailabilityError('Availability response is not confirmed.','unknown');}
  }
  async function read(view: string, id: string, signal: AbortSignal, path?: string): Promise<unknown> {
    signal.throwIfAborted();
    const response = await fetch('/demo/catalogs/skills.json?' + new URLSearchParams({ ...target, view, id, include_unavailable: 'true', ...(path === undefined ? {} : { path }) }), { signal, cache: 'no-store' });
    if (response.status===404&&view==='detail')throw new SkillsMissingError('Skill absent.');
    if (!response.ok) throw new Error('Skill read unavailable.');
    const value: unknown = await response.json();signal.throwIfAborted();return value;
  }
  async function write(operation: 'create'|'update', payload: SkillsSavePayload, signal: AbortSignal, id?: string): Promise<SkillsDetail> {
    signal.throwIfAborted();
    let response: Response;
    try { response = await fetch('/demo/catalogs/skills.json?' + new URLSearchParams({ ...target, view: operation, ...(id ? {id} : {}) }), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal }); }
    catch { throw new SkillsSaveError('The save outcome is not confirmed.', null, 'unknown'); }
    if ([404,405].includes(response.status)) return demoWrite(operation,payload,signal,id);
    if (!response.ok) throw new SkillsSaveError(response.status === 409 ? 'The skill changed. Reload current values to replace your local edits.' : 'The save was rejected.', response.status, response.status >= 500 || response.status === 408 ? 'unknown' : 'rejected');
    try {
      const value: unknown = await response.json();
      if (Array.isArray(value)) return demoWrite(operation,payload,signal,id);
      const detail = parseSkillsDetail((value as {detail?:unknown})?.detail);
      if (operation === 'update' && detail.id !== id) throw new Error('Wrong save identity.');
      return detail;
    } catch (error) { if (error instanceof SkillsSaveError) throw error;throw new SkillsSaveError('The save response could not be confirmed.', null, 'unknown'); }
  }
  async function demoWrite(operation: 'create'|'update', payload: SkillsSavePayload, signal: AbortSignal, id?: string): Promise<SkillsDetail> {
    const seed = await loadDemoResourceCatalog('skills',signal);signal.throwIfAborted();
    const previous = id ? saved.get(id) ?? (seed.find(record => record.id === id) ? seedDetail(seed.find(record => record.id === id)!) : null) : null;
    if (operation === 'create' && [...saved.values(),...seed].some(record => record.name === payload.name)) throw new SkillsSaveError('A skill with this name already exists.',409);
    if (operation === 'update' && (!previous || previous.revision !== payload.expected_revision)) throw new SkillsSaveError('The skill changed. Reload current values to replace your local edits.',409);
    const identity = id ?? `demo-skill-${crypto.randomUUID()}`, files = { ...(contents.get(identity) ?? (identity === 'skill-scheduling' ? sampleFiles : {})) };
    for (const path of payload.delete_files ?? []) delete files[path];Object.assign(files,payload.files);
    const detail = parseSkillsDetail({ ...(previous ?? {id:identity,name:payload.name,source:'User',available:true,agents:[],scopeLabel:scoped?'Department override':undefined}), description:payload.description,body:payload.body,tags:payload.tags,required_tools:payload.required_tools,editable:true,revision:(previous?.revision??0)+1,files:Object.entries(files).map(([path,content])=>({path,size:content.length})) });
    contents.set(identity,structuredClone(files));saved.set(identity,structuredClone(detail));return structuredClone(detail);
  }
  return {
    mode: 'demo', key,
    async list(signal) {
      const rows = await loadDemoResourceCatalog('skills', signal);
      signal.throwIfAborted();
      const merged = new Map(rows.map(row => [row.id,row]));
      for (const detail of saved.values()) {
        const row: SkillsRecord = { id:detail.id,name:detail.name,description:detail.description,source:detail.source,available:detail.available,tags:detail.tags,agents:detail.agents,scopeLabel:detail.scopeLabel,files:detail.files.length };
        merged.set(detail.id,row);
      }
      const records=[...merged.values()].filter(row=>!removed.has(row.id)).map(row => {
        const skill = row as SkillsRecord;
        if (skill.agents !== undefined && (!Array.isArray(skill.agents) || skill.agents.some(agent => typeof agent !== 'string'))) throw new Error('Invalid skill agent references.');
        if (skill.scopeLabel !== undefined && typeof skill.scopeLabel !== 'string') throw new Error('Invalid skill scope label.');
        return { ...skill, tags: [...(skill.tags ?? [])], agents: [...(skill.agents ?? [])], scopeLabel: scoped ? skill.scopeLabel || 'Tenant default' : undefined };
      });
      return applyPolicy(records,signal);
    },
    async retrieve(id, signal) {
      const value = await read('detail', id, signal);
      let result: unknown;
      if (Array.isArray(value)) {
        if(removed.has(id))throw new SkillsMissingError('Skill absent.');
        const overlay = saved.get(id);if (overlay) return (await applyPolicy([structuredClone(overlay)],signal))[0]!;
        const record = value.find(row => row?.id === id);
        if (!record) throw new Error('Skill unavailable.');
        result = seedDetail(record);
      } else result = (value as { detail?: unknown })?.detail;
      const detail = parseSkillsDetail(result);
      if (detail.id !== id) throw new Error('Skill response identity does not match the requested record.');
      return (await applyPolicy([detail],signal))[0]!;
    },
    async content(id, path, signal) {
      const value = await read('file', id, signal, path);
      if (Array.isArray(value)) {
        if(removed.has(id))throw new Error('File unavailable.');
        const overlay = contents.get(id);if (overlay && Object.hasOwn(overlay,path)) return overlay[path]!;
        if (id !== 'skill-scheduling' || !Object.hasOwn(sampleFiles, path)) throw new Error('File unavailable.');
        return sampleFiles[path];
      }
      const content = (value as { content?: unknown })?.content;
      if (typeof content !== 'string') throw new Error('Invalid skill file response.');
      return content;
    },
    create: (payload,signal) => write('create',payload,signal),
    update: (id,payload,signal) => write('update',payload,signal,id),
    setEnabled:(id,enabled,signal)=>writeAvailability('set-enabled',{id,enabled},signal),
    async resetAvailability(id,signal){
      signal.throwIfAborted();
      for(let i=bindings.length-1;i>=0;i--)if(bindings[i]?.resource_id===id)bindings.splice(i,1);
    },
    upsertBinding:(binding,signal)=>writeAvailability('upsert-binding',binding,signal),
    async exists(id,signal){
      try{const raw=await read('detail',id,signal);if(Array.isArray(raw))return!removed.has(id)&&(saved.has(id)||raw.some(row=>row?.id===id));const detail=parseSkillsDetail((raw as {detail?:unknown})?.detail);if(detail.id!==id)throw new Error('Wrong skill identity.');return true;}
      catch(error){if(error instanceof SkillsMissingError)return false;throw error;}
    },
    async delete(id,signal){
      signal.throwIfAborted();let response:Response;
      try{response=await fetch('/demo/catalogs/skills.json?'+new URLSearchParams({...target,view:'delete'}),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id}),signal});}catch{throw new SkillsDeleteError('Delete outcome is not confirmed.','unknown');}
      const demo=()=>{removed.add(id);saved.delete(id);contents.delete(id);};
      if([404,405].includes(response.status)){demo();return;}
      if(!response.ok)throw new SkillsDeleteError('Unable to delete skill.',response.status>=500||response.status===408?'unknown':'rejected');
      try{const raw:unknown=await response.json();if(Array.isArray(raw)){demo();return;}if((raw as {accepted?:unknown})?.accepted!==true)throw new Error('Invalid delete response.');}catch{throw new SkillsDeleteError('Delete response is not confirmed.','unknown');}
    },
    async findByName(name, signal) {
      const response = await fetch('/demo/catalogs/skills.json?' + new URLSearchParams({...target,view:'lookup',name,include_unavailable:'true'}),{signal,cache:'no-store'});
      if (!response.ok) throw new Error('Could not confirm saved state.');
      const value: unknown = await response.json();signal.throwIfAborted();
      const raw = Array.isArray(value) ? [...saved.values(),...value].find(record => record?.name === name&&!removed.has(record.id)) : (value as {detail?:unknown})?.detail;
      const detail = Array.isArray(value) && raw && !('body' in raw) ? seedDetail(raw) : parseSkillsDetail(raw);
      if (detail.name !== name) throw new Error('Wrong canonical name.');return structuredClone(detail);
    },
    async importPreview(files, signal) {
      signal.throwIfAborted();
      const response = await fetch('/demo/catalogs/skills.json?' + new URLSearchParams({ ...target, view: 'import-preview' }), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ files }), signal });
      signal.throwIfAborted();
      if ([404, 405].includes(response.status)) return demoSkillsImportPreview(files);
      if (!response.ok) throw new SkillsImportError('Could not preview the selected files. Try again.');
      const value: unknown = await response.json();signal.throwIfAborted();
      if (Array.isArray(value)) return demoSkillsImportPreview(files);
      return parseSkillsImportPreview((value as { preview?: unknown })?.preview);
    },
  };
}
