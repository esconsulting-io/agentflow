import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {parseGuardrails,parseGuardrailsHost} from '../src/lib/guardrails.ts';
import {guardrailsSeed} from './fixtures/guardrails-api.ts';
test('guardrail reads distinguish valid empty data from malformed records and duplicate identity',()=>{
 assert.deepEqual(parseGuardrails({guardrails:[]}),[]);
 for(const value of [{},{guardrails:[{id:'x',label:'Incomplete'}]},{guardrails:[guardrailsSeed().guardrails[0],guardrailsSeed().guardrails[0]]}])assert.throws(()=>parseGuardrails(value));
 const saved=guardrailsSeed();const parsed=parseGuardrails(saved);parsed[0].config.extra='local';assert.equal(saved.guardrails[0].config.extra,undefined);
});
test('preview capability never derives management permission from rows or the operation URL',()=>{
 const host=guardrailsSeed().host;assert.equal(parseGuardrailsHost({...host,canManageTenant:null}).canManageTenant,null);
 assert.equal(parseGuardrailsHost({...host,canManageTenant:false}).canManageTenant,false);
 assert.throws(()=>parseGuardrailsHost({...host,operationsUrl:'https://example.invalid/write'}));
});

test('the shipped demo guardrail catalog satisfies the live drawer data contract', () => {
 const data = JSON.parse(readFileSync(new URL('../public/demo/guardrails.json', import.meta.url), 'utf8'));
 const records = parseGuardrails(data);
 assert.equal(records.find(record => record.id === 'pii_detection')?.available, false);
});

import {guardrailDraft} from '../src/lib/guardrail-drafts.ts';
import {guardrailFormDraft,guardrailValidation,showsGuardrailFailure} from '../src/lib/guardrail-validation.ts';
test('schema adapter preserves text and peer values while clearing optional keys and converting integers',()=>{
 const record=guardrailsSeed().guardrails[2];record.config_schema={type:'object',properties:{max_characters:{type:'integer',title:'Maximum characters',minimum:1},note:{type:'string',title:'Note'}},required:['max_characters']};record.config.note='Saved';const saved=guardrailDraft(record);const next=guardrailFormDraft(record,saved,{cadence:'every_turn','config:max_characters':'2500','config:note':''});
 assert.deepEqual(next.config,{max_characters:2500});assert.equal(record.config.note,'Saved');assert.deepEqual(guardrailValidation(record,next),{});
 for(const [value,message] of [[0,'Maximum characters must be at least 1.'],[1.5,'Maximum characters must be an integer.']] as const)assert.equal(guardrailValidation(record,{...next,config:{max_characters:value}})['config:max_characters'],message);
});
test('failure text validation follows prompt or blocking, with response background excluded',()=>{
 for(const stage of ['prompt','response'] as const)for(const mode of ['blocking','background'] as const){const record={...guardrailsSeed().guardrails[0],stage,execution_mode:mode},draft={...guardrailDraft(record),replacement_message:''};assert.equal(Boolean(guardrailValidation(record,draft).replacement_message),showsGuardrailFailure(record));}
 const deterministic=guardrailsSeed().guardrails[2];assert.deepEqual(guardrailValidation(deterministic,guardrailDraft(deterministic)),{});
});

import {parseGuardrailEffective,guardrailScopeOverlay} from '../src/lib/guardrail-scope.ts';
import type {WorkspaceContext} from '../src/lib/workspace-scope.ts';
test('effective decisions replace raw bindings and explicit enabled precedes the binding document/action',()=>{
 const context={provider:{provider_id:'demo'},path:{scope:{scope_type:'department',scope_id:'customer-success'}}} as WorkspaceContext;
 const effective=parseGuardrailEffective({resource_bindings:[{resource_type:'guardrail',resource_id:'pii_detection',scope_type:'product',scope_id:'atlas',binding_action:'add',binding_document:{enabled:true}}],resource_decisions:[{resource_type:'guardrail',resource_id:'pii_detection',scope_type:'department',scope_id:'customer-success',binding_action:'add',binding_document:{enabled:true},enabled:false}]});
 const result=guardrailScopeOverlay(guardrailsSeed().guardrails,effective,context);assert.equal(result.records[0].available,false);assert.equal(result.records[0].enabled,true);assert.equal(result.statuses.pii_detection.local,true);assert.equal(result.statuses.adherence_detection.label,'Tenant default');
 const inherited=guardrailScopeOverlay(guardrailsSeed().guardrails,parseGuardrailEffective({resource_bindings:[{resource_type:'guardrail',resource_id:'pii_detection',scope_type:'product',scope_id:'atlas',binding_action:'remove',binding_document:{enabled:true}}]}),context);assert.equal(inherited.records[0].available,true);assert.equal(inherited.statuses.pii_detection.local,false);
});

import {guardrailSchemaUnsupported} from '../src/lib/guardrail-validation.ts';
import type {JsonValue} from '../src/lib/json-values.ts';
test('unrepresented constraints and values never reach a lossy scalar editor',()=>{
 const supported=guardrailsSeed().guardrails[2];assert.equal(guardrailSchemaUnsupported(supported),false);
 for(const config_schema of [{type:'object',properties:{flag:{type:'boolean'}},required:['flag']},{type:'object',properties:{max_characters:{type:'integer',maximum:100}},required:[]},{type:'object',properties:{},required:['missing']}] as Record<string,JsonValue>[])assert.equal(guardrailSchemaUnsupported({...supported,config_schema}),true);
 assert.equal(guardrailSchemaUnsupported({...supported,config:{max_characters:2000,hidden:'preserve me'}}),true);
});
