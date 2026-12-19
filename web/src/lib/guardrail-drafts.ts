import type {GuardrailRecord} from './guardrails';
import type {JsonValue} from './json-values.ts';
export interface GuardrailDraft {cadence:'every_turn'|'first_message';config:Record<string,JsonValue>;model:string;policy:string;replacement_message:string}
export function guardrailDraft(record:GuardrailRecord):GuardrailDraft{return {cadence:record.cadence,config:structuredClone(record.config),model:record.model??'',policy:record.policy??'',replacement_message:record.replacement_message};}
export function guardrailDraftDirty(draft:GuardrailDraft,record:GuardrailRecord){return draft.cadence!==record.cadence||JSON.stringify(draft.config)!==JSON.stringify(record.config)||draft.model!==(record.model??'')||draft.policy.trim()!==(record.policy??'').trim()||draft.replacement_message.trim()!==record.replacement_message.trim();}
