import { type KBRetrievalOptions } from "../knowledge-bases.ts";
import { type RetrievalMode, type AgentLlmConfig, type AgentLlmConfigUpdate } from "../models.ts";
import { type AgentGuardrail } from "../guardrails.ts";
import { type MemoryPolicySettings, type Style, type Verbosity, type Voice } from "../agents.ts";
import { type PromptChip } from "../prompts.ts";

export interface AgentCreateOptions {
  name: string;
  description: string;
  label?: string | null;
  llm_config?: AgentLlmConfig | null;
  memory_policy?: Partial<MemoryPolicySettings>;
  retrieval_mode?: RetrievalMode;
  icon?: string;
  icon_color?: string | null;
  animation_type?: string | null;
  kb_retrieval_options?: KBRetrievalOptions;
  require_approval?: boolean;
  voice?: Voice;
  style?: Style;
  verbosity?: Verbosity;
  prompt_chips?: PromptChip[] | null;
  tool_ids?: string[];
  skill_ids?: string[];
  artifact_type_ids?: string[];
  knowledge_base_ids?: string[];
  guardrail_ids?: AgentGuardrail["id"][];
  prompt_block_ids?: string[];
  mention_type_ids?: string[];

  parent_ids?: string[];
  tool_approval_overrides?: Record<string, boolean>;

  block_mutations?: PromptBlockCreateMutation[];
}

export interface AgentPreviewOptions {
  agent_type?: "agent" | "sub_agent";
  name: string;
  description: string;
  voice: Voice;
  style: Style;
  verbosity: Verbosity;
  invocation_mode: "direct" | "delegated";
  prompt_config: {
    prompt_block_ids: string[];
    block_mutations?: PromptBlockCreateMutation[];
  };
  message?: string | null;
  client_timezone?: string | null;
  retrieval_mode?: RetrievalMode;
  memory_policy?: Partial<MemoryPolicySettings>;
  kb_retrieval_options?: KBRetrievalOptions;
  tool_ids?: string[];
  knowledge_base_ids?: string[];
  skill_ids?: string[];
  artifact_type_ids?: string[];
}

export type PromptBlockCreateMutation = import("@es-agentflow/sdk").PromptBlockCreateMutation;

export type PromptBlockUpdateMutation = import("@es-agentflow/sdk").PromptBlockUpdateMutation;

export type PromptBlockResetMutation = import("@es-agentflow/sdk").PromptBlockResetMutation;

export type PromptBlockMutation =
  | PromptBlockCreateMutation
  | PromptBlockUpdateMutation
  | PromptBlockResetMutation;

export type PromptConfigurationDraft = import("@es-agentflow/sdk").PromptConfigurationDraft;

export interface PromptConfigurationSaveOptions extends PromptConfigurationDraft {
  expected_revision: number;
  expected_catalog_revision: string;
}

export interface PromptPreviewMemoryPolicy {
  archival_auto_recall?: boolean;
  conversation_auto_recall?: boolean;
  min_score?: number;
  archival_limit?: number;
  conversation_limit?: number;
  conversation_max_chars?: number;
  include_user_core?: boolean;
  include_agent_core?: boolean;
}

export type InlinePromptBlock = import("@es-agentflow/sdk").InlinePromptBlock;

export interface PromptFullPreviewOptions {
  message?: string | null;
  attachment_ids?: string[] | null;
  knowledge_bases?: string[] | null;
  skills?: string[] | null;
  artifacts?: string[] | null;
  context_refs?: Record<string, unknown>[] | null;
  model?: string | null;
  image_detail?: "low" | "high" | "auto";
  client_timezone?: string | null;
  session_context?: Record<string, unknown> | null;
  memory_policy?: PromptPreviewMemoryPolicy | null;
  prompt_blocks?: InlinePromptBlock[] | null;
  prompt_config?: PromptConfigurationDraft | null;
  agent_draft?: AgentPromptPreviewDefinition | null;
  invocation_mode?: "direct" | "delegated";
}

export interface AgentPromptPreviewDefinition {
  name: string;
  description: string;
  voice: Voice;
  style: Style;
  verbosity: Verbosity;
  agent_type?: "agent" | "sub_agent";
  retrieval_mode?: RetrievalMode;
  kb_retrieval_options?: KBRetrievalOptions;
  memory_policy?: PromptPreviewMemoryPolicy;
  tool_ids?: string[];
  knowledge_base_ids?: string[];
  skill_ids?: string[];
  artifact_type_ids?: string[];
}

export interface AgentUpdateOptions {
  available?: boolean;
  name?: string;
  label?: string;
  description?: string;
  llm_config?: AgentLlmConfigUpdate;
  memory_policy?: Partial<MemoryPolicySettings>;
  retrieval_mode?: RetrievalMode;
  icon?: string;
  icon_color?: string;
  animation_type?: string;
  kb_retrieval_options?: KBRetrievalOptions;
  additional_context?: Record<string, unknown>;
  max_turns?: number;
  require_approval?: boolean;
  voice?: Voice;
  style?: Style;
  verbosity?: Verbosity;

  prompt_chips?: PromptChip[] | null;

  display_name_override?: string | null;
}

export type AgentUpdateFields = AgentUpdateOptions;
