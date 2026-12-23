import type { SkillsDetail, SkillsRecord } from './skills.ts';
import type { SkillsImportPreview } from './skills-import.ts';
import type { SkillsSavePayload } from './skills-save.ts';
import type {SkillsAvailabilityBinding} from './skills-availability.ts';
import type {SkillsAccess} from './skills-access.ts';

export interface SkillsRepository {
  readonly mode: 'demo' | 'sdk';
  readonly key: string;
  list(signal: AbortSignal): Promise<SkillsRecord[]>;
  retrieve(id: string, signal: AbortSignal): Promise<SkillsDetail>;
  content(id: string, path: string, signal: AbortSignal): Promise<string>;
  importPreview(files: Record<string, string>, signal: AbortSignal): Promise<SkillsImportPreview>;
  create(payload: SkillsSavePayload, signal: AbortSignal): Promise<SkillsDetail>;
  update(id: string, payload: SkillsSavePayload, signal: AbortSignal): Promise<SkillsDetail>;
  findByName(name: string, signal: AbortSignal): Promise<SkillsDetail>;
  setEnabled(id:string,enabled:boolean,signal:AbortSignal):Promise<void>;
  resetAvailability?(id:string,signal:AbortSignal):Promise<void>;
  upsertBinding(binding:SkillsAvailabilityBinding,signal:AbortSignal):Promise<void>;
  delete(id:string,signal:AbortSignal):Promise<void>;
  exists(id:string,signal:AbortSignal):Promise<boolean>;
  readAccess?(signal:AbortSignal):Promise<SkillsAccess>;
  openWorkspace?(signal:AbortSignal):Promise<{access:SkillsAccess;rows?:SkillsRecord[];listError?:unknown}>;
  warmUp?():void;
  cachedAccess?():SkillsAccess|null;
  cachedList?():SkillsRecord[]|null;
  consumeInitialList?():SkillsRecord[]|null;
  subscribeAccess?(listener:(access:SkillsAccess)=>void):()=>void;
  retire?():void;
}
