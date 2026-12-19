import assert from'node:assert/strict';
import test from'node:test';
import{usageLatencyDay,usageLatencyTotals}from'../src/lib/usage-latency.ts';
test('Usage latency preserves measured zero, nullable timing and fractional tool-call averages',()=>{assert.deepEqual(usageLatencyDay({avg_request_duration_ms:null,p95_request_duration_ms:0}),{avg_request_duration_ms:null,p95_request_duration_ms:0});assert.equal(usageLatencyTotals({avg_tool_calls_per_sub_agent_call:2.5}).avg_tool_calls_per_sub_agent_call,2.5);assert.equal(usageLatencyTotals({}).avg_request_duration_ms,null);assert.throws(()=>usageLatencyDay({avg_request_duration_ms:Infinity}),/invalid/);});
