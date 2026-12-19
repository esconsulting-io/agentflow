import assert from 'node:assert/strict';
import test from 'node:test';
import {parseUsageMetrics} from '../src/lib/usage.ts';
import {createUsageRead} from '../src/lib/usage-read.ts';

const snapshot=()=>({range:'30d',since:'2026-10-19T17:00:00Z',totals:{requests:1200,active_users:12,conversations:80,total_tokens:10000,success_rate:null,p95_request_duration_ms:0},by_model:[],by_tool:[],by_user:[],by_agent:[],by_day:[{date:'2026-11-17',requests:720}]});
test('Usage accepts measured zero and unknown separately, rejects mismatched ranges and malformed counts',()=>{
 const value=parseUsageMetrics(snapshot(),'30d');assert.equal(value.totals.p95_request_duration_ms,0);assert.equal(value.totals.success_rate,null);
 assert.throws(()=>parseUsageMetrics(snapshot(),'7d'),/selected range/);
 assert.throws(()=>parseUsageMetrics({...snapshot(),totals:{...snapshot().totals,requests:Infinity}},'30d'),/measurement/);
});
test('Usage preserves daily call counts separately from unavailable measurements', () => {
 const base = snapshot();
 const first = base.by_day[0];
 const sample = { ...base, by_day: [{ ...first, tool_calls: 0, sub_agent_calls: 12 }, first] };
 const parsed = parseUsageMetrics(sample, '30d');
 assert.deepEqual(parsed.by_day.map(day => [day.tool_calls, day.sub_agent_calls]), [[0, 12], [null, null]]);
 assert.throws(() => parseUsageMetrics({ ...base, by_day: [{ ...first, tool_calls: -1 }] }, '30d'), /measurement/);
});
test('Usage associates sparse daily entity history with its own row and accepts earlier payloads', () => {
 const model = { provider: 'anthropic', model: 'claude-sonnet', requests: 3, total_tokens: 30 };
 const by_model = [{ ...model, daily_counts: { '2026-11-17': 3 } }, { ...model, provider: 'bedrock' }];
 const parsed = parseUsageMetrics({ ...snapshot(), by_model }, '30d');
 assert.deepEqual([...parsed.dailyEntityCounts.get(parsed.by_model[0].key)!], [['2026-11-17', 3]]);
 assert.equal(parsed.dailyEntityCounts.has(parsed.by_model[1].key), false);
 assert.throws(() => parseUsageMetrics({ ...snapshot(), by_model: [{ ...model, daily_counts: { '2026-02-31': 3 } }] }, '30d'), /daily date/);
 assert.throws(() => parseUsageMetrics({ ...snapshot(), by_model: [{ ...model, daily_counts: { '2026-11-17': 1.5 } }] }, '30d'), /entity count/);
});
test('Usage read owner ignores late completion from a superseded request and clears prior errors on retry',async()=>{
 const state=createUsageRead<number>();let complete!:(value:number)=>void;
 const old=state.load(()=>new Promise(resolve=>{complete=resolve;}));await state.load(async()=>77);complete(1200);await old;assert.equal(state.data.value,77);assert.equal(state.status.value,'ready');
 const refreshing=state.load(()=>new Promise(resolve=>{complete=resolve;}),{retainData:true});assert.equal(state.data.value,77);assert.equal(state.status.value,'loading');complete(99);await refreshing;assert.equal(state.data.value,99);
 await state.load(async()=>{throw new Error('Temporary failure');});assert.equal(state.status.value,'error');assert.equal(state.data.value,null);
 await state.load(async()=>19);assert.equal(state.data.value,19);assert.equal(state.error.value,null);
});
