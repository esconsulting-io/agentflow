import {
  createAgentApiV1AgentsPost, updateAgentApiV1AgentsAgentIdPatch,
  getAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksGet, putAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksPut,
  getNewAgentTemplateApiV1AgentsNewAgentTemplateGet, getNewAgentPromptBlockCatalogApiV1AgentsNewAgentTemplatePromptBlocksGet,
  previewProspectiveAgentPromptApiV1AgentsPreviewPost, previewAgentPromptApiV1AgentsAgentIdPromptBlocksPreviewPost,
} from "@es-agentflow/sdk";
import { parseAgentDetail, parseNewAgentTemplate, STYLES, VERBOSITIES, VOICES } from "../responses/agents.ts";
import { parseAgentPromptBlocks, parseAgentPromptFullPreview, parsePromptBlockCatalog, parsePromptChip } from "../responses/prompts.ts";
import { parseAgentLlmConfig, parseAgentLlmConfigUpdate, parseRetrievalMode } from "../responses/models.ts";
import { parseKBRetrievalOptions } from "../responses/knowledge-bases.ts";
import { type AgentCreateOptions, type AgentUpdateFields, type AgentPreviewOptions, type PromptConfigurationSaveOptions, type PromptFullPreviewOptions } from "../responses/resources/agents.ts";
import type { scopedCoreSession } from "../scoped-core-session.ts";

function checkSettings(body: AgentUpdateFields | AgentCreateOptions, create: boolean) {
  if (body.voice !== undefined && !VOICES.includes(body.voice)) throw new TypeError("Invalid response voice.");
  if (body.style !== undefined && !STYLES.includes(body.style)) throw new TypeError("Invalid response style.");
  if (body.retrieval_mode !== undefined) parseRetrievalMode(body.retrieval_mode);
  if (body.kb_retrieval_options !== undefined) parseKBRetrievalOptions(body.kb_retrieval_options);
  if (body.llm_config != null) (create ? parseAgentLlmConfig : parseAgentLlmConfigUpdate)(body.llm_config);
  if (body.verbosity !== undefined && !VERBOSITIES.includes(body.verbosity)) throw new TypeError("Invalid response verbosity.");
  const chips = body.prompt_chips;
  if (!chips) return;
  if (chips.length > 8) throw new TypeError("An agent can have up to 8 starting prompts.");
  chips.forEach(chip => parsePromptChip(chip));
}

export function definitionClient(request: ReturnType<ReturnType<typeof scopedCoreSession>>) {
  return {
    agents: {
      async create(body: AgentCreateOptions) {
        checkSettings(body, true);
        return parseAgentDetail((await createAgentApiV1AgentsPost({ ...request(), body: { ...body, llm_config: body.llm_config ? { ...body.llm_config } : body.llm_config } })).data);
      },
      async update(agent_id: string, body: AgentUpdateFields) {
        checkSettings(body, false);
        return parseAgentDetail((await updateAgentApiV1AgentsAgentIdPatch({ ...request(), path: { agent_id }, body })).data);
      },
      async new_agent_template() {
        return parseNewAgentTemplate((await getNewAgentTemplateApiV1AgentsNewAgentTemplateGet(request())).data);
      },
      async preview(body: AgentPreviewOptions) {
        return parseAgentPromptFullPreview((await previewProspectiveAgentPromptApiV1AgentsPreviewPost({ ...request(), body })).data);
      },
      prompts: {
        async get(agent_id: string) {
          return parseAgentPromptBlocks((await getAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksGet({ ...request(), path: { agent_id } })).data);
        },
        async update(agent_id: string, body: PromptConfigurationSaveOptions) {
          return parseAgentPromptBlocks((await putAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksPut({ ...request(), path: { agent_id }, body })).data);
        },
        async preview(agent_id: string, body: Pick<PromptFullPreviewOptions, "invocation_mode" | "prompt_config">) {
          return parseAgentPromptFullPreview((await previewAgentPromptApiV1AgentsAgentIdPromptBlocksPreviewPost({ ...request(), path: { agent_id }, body })).data);
        },
        async new_agent_catalog() {
          return parsePromptBlockCatalog((await getNewAgentPromptBlockCatalogApiV1AgentsNewAgentTemplatePromptBlocksGet(request())).data);
        },
      },
    },
  };
}
export type DefinitionClient = ReturnType<typeof definitionClient>;
