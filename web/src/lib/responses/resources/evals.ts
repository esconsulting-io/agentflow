import { type ReasoningConfig } from "../models.ts";

export interface EvaluationRunInput {

  name?: string | null;

  source_run_id?: string;
  use_current_question_sets?: boolean;
  question_set_ids: string[];
  agent_id: string;
  candidates: {
    model_id: string;
    reasoning: ReasoningConfig;
    source_candidate_position?: number;
  }[];

  judge?: {
    model_id: string;
    reasoning: ReasoningConfig;
  };

  max_cost_usd?: string | null;
}
