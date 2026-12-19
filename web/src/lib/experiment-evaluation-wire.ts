import { parseAgentLabSession } from "./responses/evaluations.ts";
import type { AgentLabSession as SdkSession, AgentLabMessage, AgentLabMessageResponse, AgentLabSessionListResponse as SdkSessionList } from "./responses/evaluations.ts";
import { readEvaluationReference, validExperimentId } from "./experiments.ts";
import type { ExperimentEvaluation, ExperimentValidationDraft } from "./experiments.ts";
const asRecord = (value: unknown) => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
const invalid = () => new Error("The saved experiment response could not be verified.");
export interface WireExperimentSession extends SdkSession {
  responseWire: true;
  lanes: {candidate_id:string;conversation_id:string}[];
  messages: (AgentLabMessage & {lanes:(AgentLabMessageResponse & {conversation_id:string})[]})[];
}
export function parseExperimentSession(raw: unknown): WireExperimentSession {
  const session = parseAgentLabSession(raw);
  const lanes = session.candidates.map(candidate => ({candidate_id:candidate.id,conversation_id:candidate.conversation_id}));
  const conversations = new Map(lanes.map(lane => [lane.candidate_id,lane.conversation_id]));
  if (new Set(lanes.map(lane=>lane.candidate_id)).size!==lanes.length) throw invalid();
  return {...session,responseWire:true,lanes,messages:session.messages.map(message=>({...message,lanes:message.responses.map(response=>{
    const conversation_id=conversations.get(response.candidate_id);if(!conversation_id)throw invalid();
    return {...response,conversation_id};
  })}))};
}
export function parseExperimentSessions(raw: unknown): Pick<SdkSessionList,"total"|"limit"|"offset"> & {sessions:WireExperimentSession[]} {
  const value=asRecord(raw);if(!value||!Array.isArray(value.sessions)||typeof value.total!=="number"||typeof value.limit!=="number"||typeof value.offset!=="number")throw invalid();
  return {total:value.total,limit:value.limit,offset:value.offset,sessions:value.sessions.map(parseExperimentSession)};
}
export function validationCandidateIds(session: WireExperimentSession) {
  const source = session.source_seed?.source_agent_id;
  const baseline = session.messages[0];
  if (!readEvaluationReference(session.evaluation_source) || !validExperimentId(source) || !baseline?.lanes.some(lane => lane.observed)) return [];
  return session.candidates.filter(candidate => candidate.is_available && candidate.agent_id === source && baseline.lanes.some(lane => lane.candidate_id === candidate.id && !lane.observed)).map(candidate => candidate.id);
}

export function validEvaluationCap(input: string) {
  return /^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$/.test(input) && Number(input) > 0;
}

export function validateExperimentEvaluation(
  input: ExperimentValidationDraft, sessionId: string, source: ExperimentEvaluation, raw: unknown,
): ExperimentEvaluation {
  const result = asRecord(raw), provenance = asRecord(result?.source_evaluation);
  const ids = provenance?.candidate_ids;
  if (!result || !validExperimentId(result.id) || !provenance || provenance.session_id !== sessionId ||
      provenance.run_id !== source.run || provenance.attempt_id !== source.attempt ||
      provenance.scope !== input.scope || !Array.isArray(ids) || ids.length !== input.candidateIds.length ||
      !input.candidateIds.every((id, index) => ids[index] === id)) throw invalid();
  return { run: result.id, candidateIds: [...input.candidateIds] };
}
