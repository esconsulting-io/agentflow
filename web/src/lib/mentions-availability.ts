import { computed, onScopeDispose, shallowRef } from 'vue';
import { MentionAvailabilityRejected, type MentionsHost, type MentionsRepository, type MentionTypeDetail, type MentionTypeSummary } from './mentions-repository.ts';
export interface MentionAvailabilityEntry {
  owner: MentionsRepository; contextKey: string; id: string; key: string; operationId: string;
  baseline: boolean; desired: boolean; phase: 'pending'|'checking'|'error'|'unconfirmed'; message: string;
}
export interface MentionAvailability {
  readonly locked: boolean;
  entry(row: MentionTypeSummary): MentionAvailabilityEntry | undefined;
  displayed(row: MentionTypeSummary): boolean;
  reason(row: MentionTypeSummary): string;
  lockedId(id: string): boolean;
  set(row: MentionTypeSummary, enabled: boolean): Promise<void>;
  retry(row: MentionTypeSummary): Promise<void>;
  check(row: MentionTypeSummary): Promise<void>;
}
export function useMentionAvailability(repository:()=>MentionsRepository, access:()=>MentionsHost|null,
  metadataOwner:()=>{id:string;locked:boolean}|null, accept:(record:MentionTypeDetail,owner:MentionsRepository)=>void):MentionAvailability {
  const entries=shallowRef<MentionAvailabilityEntry[]>([]);let disposed=false;
  const entry=(row:MentionTypeSummary)=>entries.value.find(e=>e.owner===repository()&&e.contextKey===repository().contextKey&&e.id===row.id&&e.key===row.key);
  const active=(e:MentionAvailabilityEntry)=>e.phase!=='error';
  const lockedId=(id:string)=>entries.value.some(e=>e.owner===repository()&&e.id===id&&active(e));
  const locked=computed(()=>entries.value.some(e=>e.owner===repository()&&active(e)));
  function replace(e:MentionAvailabilityEntry,next:Partial<MentionAvailabilityEntry>){entries.value=entries.value.map(item=>item.operationId===e.operationId?{...item,...next}:item);}
  function remove(e:MentionAvailabilityEntry){entries.value=entries.value.filter(item=>item.operationId!==e.operationId);}
  function current(e:MentionAvailabilityEntry){return !disposed&&repository()===e.owner&&repository().contextKey===e.contextKey&&entries.value.some(item=>item.operationId===e.operationId);}
  function reason(row:MentionTypeSummary){
    const host=access();
    if(host?.canManageTenant===null||!host)return 'Checking management permission.';
    if(host.canManageTenant!==true)return 'Management permission is required to change availability.';
    if(host.state!=='ready'||host.canSetEnabled!==true||!repository().setEnabled)return repository().mode==='preview'?'Changing availability is unavailable in this workspace.':'Changing availability is currently unavailable.';
    if(lockedId(row.id))return 'Check the saved state before another availability change.';
    const metadata=metadataOwner();if(metadata?.id===row.id&&metadata.locked)return 'Finish the definition save before changing availability.';
    return '';
  }
  async function read(e:MentionAvailabilityEntry){
    if(!current(e))return;replace(e,{phase:'checking',message:'Checking saved availability…'});
    try{
      const saved=await e.owner.retrieve(e.id,{includeSourceConfig:false},new AbortController().signal);
      if(!current(e))return;
      if(saved.id!==e.id||saved.key!==e.key)throw new Error('The saved availability identity differs.');
      accept(structuredClone(saved),e.owner);remove(e);
    }catch{if(current(e))replace(e,{phase:'unconfirmed',message:'Couldn’t check saved availability. The outcome is still unconfirmed.'});}
  }
  onScopeDispose(()=>{disposed=true;});
  const controller:MentionAvailability={
    get locked(){return locked.value;},entry,lockedId,reason,
    displayed(row){const e=entry(row);return e&&e.phase!=='error'?e.desired:row.enabled;},
    async set(row,enabled){
      if(disposed||reason(row))return;
      const owner=repository();const e:MentionAvailabilityEntry={owner,contextKey:owner.contextKey,id:row.id,key:row.key,operationId:crypto.randomUUID(),baseline:row.enabled,desired:enabled,phase:'pending',message:'Updating availability…'};
      entries.value=[...entries.value.filter(item=>!(item.owner===owner&&item.id===row.id)),e];
      try{
        await owner.setEnabled!({id:e.id,key:e.key,operationId:e.operationId},enabled,new AbortController().signal);
        if(!current(e)){replace(e,{phase:'unconfirmed',message:'The previous availability change needs a saved-state check.'});return;}
        await read(e);
      }catch(error){
        if(disposed)return;
        replace(e,error instanceof MentionAvailabilityRejected?{phase:'error',message:error.message}:{phase:'unconfirmed',message:'The availability outcome is unconfirmed. Check saved state before trying again.'});
      }
    },
    async retry(row){const e=entry(row);if(e?.phase==='error')await controller.set(row,e.desired);},
    async check(row){const e=entry(row);if(e?.phase==='unconfirmed')await read(e);},
  };return controller;
}
