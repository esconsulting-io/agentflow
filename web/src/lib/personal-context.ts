import { retryRead } from './read-recovery.ts';

export const personalFields=['nickname','role','location','about_user'] as const;
export type PersonalField=typeof personalFields[number];
export type PersonalValues=Record<PersonalField,string>;
export interface PersonalRepository {
 readonly key:string;
 read(signal:AbortSignal):Promise<PersonalValues>;
 write(before:PersonalValues,after:PersonalValues,signal:AbortSignal):Promise<PersonalValues>;
 retire():void;
}
export class PersonalWriteError extends Error {
 readonly kind:'rejected'|'uncertain'|'conflict';
 readonly saved?:PersonalValues;
 constructor(kind:PersonalWriteError['kind'],saved?:PersonalValues){super('Personal context '+kind);this.kind=kind;this.saved=saved;}
}
export class PersonalSessionError extends PersonalWriteError {}
export function personalPatch(before:PersonalValues,after:PersonalValues):Partial<PersonalValues>{
 return Object.fromEntries(personalFields.filter(key=>before[key]!==after[key]).map(key=>[key,after[key]]));
}
const blank=():PersonalValues=>({nickname:'',role:'',location:'',about_user:''});
type PersonalPhase = 'loading' | 'ready' | 'saving' | 'error' | 'uncertain' | 'conflict' | 'retired';

export function createPersonalContext(repository: PersonalRepository, changed: () => void) {
 const state = {
  phase: 'loading' as PersonalPhase,
  draft: blank(),
  baseline: null as PersonalValues | null,
  message: '',
  reading: false,
 };
 const lifetime = new AbortController();
 let attempt: { before: PersonalValues; after: PersonalValues } | null = null;

 const current = () => !lifetime.signal.aborted && state.phase !== 'retired';
 const dirty = () => {
  const { baseline, draft } = state;
  return baseline !== null && personalFields.some(key => baseline[key] !== draft[key]);
 };
 const blocked = () => state.phase === 'saving' || state.phase === 'uncertain';

 function reset() {
  state.phase = 'retired';
  state.baseline = null;
  state.draft = blank();
  state.reading = false;
  attempt = null;
 }

 function setReady() {
  state.phase = 'ready';
  state.message = '';
  attempt = null;
 }

 function handleOwnershipFailure(error: unknown) {
  if (!(error instanceof PersonalSessionError)) return false;
  reset();
  state.message = 'Personal context is unavailable.';
  return true;
 }

 async function load() {
  if (!current() || state.reading || state.baseline) return;
  state.phase = 'loading';
  state.message = '';
  state.reading = true;
  changed();
  try {
   const value = await retryRead(signal => repository.read(signal), lifetime.signal);
   if (!current()) return;
   state.baseline = { ...value };
   state.draft = { ...value };
   setReady();
  } catch (error) {
   if (!current() || handleOwnershipFailure(error)) return;
   state.phase = 'error';
   state.message = 'Could not load your personal context.';
  } finally {
   if (!lifetime.signal.aborted) {
    state.reading = false;
    changed();
   }
  }
 }

 async function save() {
  if (!current() || blocked() || state.reading || !state.baseline || !dirty()) return;
  const before = { ...state.baseline };
  const after = { ...state.draft };
  attempt = { before, after };
  state.phase = 'saving';
  state.message = '';
  changed();
  try {
   const saved = await repository.write(before, after, lifetime.signal);
   if (!current()) return;
   for (const key of personalFields) {
    if (state.draft[key] === after[key]) state.draft[key] = saved[key];
   }
   state.baseline = { ...saved };
   setReady();
  } catch (error) {
   if (!current() || handleOwnershipFailure(error)) return;
   const writeError = error instanceof PersonalWriteError ? error : null;
   if (writeError?.saved) {
    const saved = writeError.saved;
    for (const key of personalFields) {
     if (before[key] === after[key] && state.draft[key] === after[key]) state.draft[key] = saved[key];
    }
    state.baseline = { ...saved };
   }
   if (writeError?.kind === 'rejected' || writeError?.kind === 'conflict') {
    if (!dirty()) {
     setReady();
     return;
    }
    attempt = null;
   }
   switch (writeError?.kind) {
    case 'rejected':
     state.phase = 'error';
     state.message = 'Your changes weren’t saved. Your edits are still here. Try saving again.';
     break;
    case 'conflict':
     state.phase = 'conflict';
     state.message = 'Saved values changed. Review them below. Save to keep your edits, or Clear to reload the saved values.';
     break;
    default:
     state.phase = 'uncertain';
     state.message = 'The save could not be confirmed. Check saved state before continuing.';
   }
  } finally {
   if (!lifetime.signal.aborted) changed();
  }
 }

 async function check() {
  if (!current() || state.phase !== 'uncertain' || state.reading || !attempt) return;
  const { before, after } = attempt;
  state.reading = true;
  state.message = 'Checking saved state…';
  changed();
  try {
   const saved = await repository.read(lifetime.signal);
   if (!current()) return;
   const patch = personalPatch(before, after);
   const confirmed = personalFields.every(key => !(key in patch) || saved[key] === after[key]);
   for (const key of personalFields) {
    if (!(key in patch) && state.draft[key] === after[key]) state.draft[key] = saved[key];
   }
   state.baseline = { ...saved };
   if (confirmed || !dirty()) {
    setReady();
   } else {
    state.phase = 'conflict';
    state.message = 'Saved values differ from your edits. Review them below before saving again.';
    attempt = null;
   }
  } catch (error) {
   if (!current() || handleOwnershipFailure(error)) return;
   state.message = 'Could not check saved state. Your edits are still here. Try checking again.';
  } finally {
   if (!lifetime.signal.aborted) {
    state.reading = false;
    changed();
   }
  }
 }

 async function clear() {
  if (!current() || blocked() || state.reading || !state.baseline) return;
  if (state.phase !== 'conflict') {
   state.draft = { ...state.baseline };
   setReady();
   changed();
   return;
  }

  const draft = { ...state.draft };
  state.reading = true;
  changed();
  try {
   const saved = await repository.read(lifetime.signal);
   if (!current()) return;
   state.baseline = { ...saved };
   for (const key of personalFields) {
    if (state.draft[key] === draft[key]) state.draft[key] = saved[key];
   }
   setReady();
  } catch (error) {
   if (!current() || handleOwnershipFailure(error)) return;
   if (dirty()) state.message = 'Could not reload saved values. Your edits are still here. Try clearing again.';
   else setReady();
  } finally {
   if (!lifetime.signal.aborted) {
    state.reading = false;
    changed();
   }
  }
 }

 return {
  state,
  get dirty() { return dirty(); },
  get blocked() { return blocked(); },
  load,
  save,
  check,
  clear,
  edit(field: PersonalField, value: string) {
   if (!current() || !state.baseline) return;
   state.draft = { ...state.draft, [field]: value };
   if (!state.reading && (state.phase === 'error' || state.phase === 'conflict') && !dirty()) setReady();
   changed();
  },
  retire() {
   lifetime.abort();
   reset();
   state.message = '';
  },
 };
}
export function createDemoPersonalRepository():PersonalRepository{
 let saved={nickname:'Alex',role:'Product designer',location:'Toronto',about_user:'Use concise explanations and practical examples.'},live=true;
 return {key:'personal-preview',async read(signal){signal.throwIfAborted();if(!live)throw Error('This session has ended.');return {...saved};},async write(_before,after,signal){signal.throwIfAborted();if(!live)throw Error('This session has ended.');saved={...after};return {...saved};},retire(){live=false;}};
}
