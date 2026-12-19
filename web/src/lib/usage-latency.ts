export const usageLatencyFields=['avg_request_duration_ms','p50_request_duration_ms','p95_request_duration_ms','p95_tool_duration_ms','avg_sub_agent_duration_ms','avg_sub_agent_reasoning_duration_ms','avg_sub_agent_response_duration_ms','avg_sub_agent_nested_tool_duration_ms','avg_tool_calls_per_sub_agent_call']as const;
export type UsageLatencyTotals=Record<typeof usageLatencyFields[number],number|null>;
export interface UsageLatencyDay{avg_request_duration_ms:number|null;p95_request_duration_ms:number|null}
function measurement(value:unknown):number|null{if(value===null||value===undefined)return null;if(typeof value!=='number'||!Number.isFinite(value)||value<0)throw new Error('Usage latency measurement is invalid.');return value;}
export function usageLatencyTotals(value:Record<string,unknown>):UsageLatencyTotals{return Object.fromEntries(usageLatencyFields.map(key=>[key,measurement(value[key])]))as UsageLatencyTotals;}
export function usageLatencyDay(value:Record<string,unknown>):UsageLatencyDay{return{avg_request_duration_ms:measurement(value.avg_request_duration_ms),p95_request_duration_ms:measurement(value.p95_request_duration_ms)};}
