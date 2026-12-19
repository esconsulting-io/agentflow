import type { PromptBlockCreateMutation, PromptTemplateInput } from "@es-agentflow/sdk";
import type { PromptBlockCatalogItem } from "./responses/prompts.ts";
import type { AgentDetail } from "./agents.ts";
import { instructionsBlockId, instructionsCreateMutation, instructionsFromPrompt, instructionsSavePayload, instructionsSlots } from "./agents/instructions.ts";
import type { InstructionsRepository, InvocationMode } from "./agents/instructions.ts";
import { blockLabel, builderBlocks, compositionLimit, compositionReflects, compositionTextProblem, composeLanes, laneFor, promptBuilderMessages, PromptBuilderSaveError, promptBuilderTarget, savedComposition } from "./agents/prompt-builder.ts";
import type { PromptBuilderProblem, PromptBuilderRepository, PromptComposition, PromptCompositionSnapshot } from "./agents/prompt-builder.ts";

const inputs: PromptTemplateInput[] = [
  { name: "user_name", placeholder: "{{ user_name }}", description: "The name of the person using the agent.", availability: "contextual", sensitive: false },
];

function catalogBlock(agentId: string, mutation: PromptBlockCreateMutation): PromptBlockCatalogItem {
  const { block_id: id, block_type: type, body, description, message, mode, scope, tags } = mutation;
  const dynamic = type === "dynamic";
  const lane = laneFor({ type, message, tags });
  return {
    id, name: id, label: blockLabel(id), description, body, type, message, mode, scope, tags: [...tags],
    block_type: type, source_kind: dynamic ? "template" : "literal", ownership: "agent", category: "",
    lane, slot_id: `${lane}:0`, slot_index: 0, order: mutation.order ?? null, enabled: true,
    revision: 1, owner_agent_id: agentId, has_shared_baseline: false, used_inputs: [], available: true, can_manage: true, owner_scope: null,
    agents: [agentId], ttl: null, created_by: null, created_at: null, updated_at: null, is_dynamic: dynamic, is_static: !dynamic,
    capabilities: { can_edit: true, can_remove: true, can_reorder: true, can_duplicate: true, can_change_placement: false },
  };
}

function sampleBlocks(id: string, instructions: string) {
  return [
    catalogBlock(id, instructionsCreateMutation(instructions)),
    catalogBlock(id, { action: "create", block_id: "response_style", block_type: "static", description: "Guidance for clear replies.", body: "Use plain language and keep replies concise.", message: "system", mode: "cached", scope: "conversation", tags: ["style"] }),
    catalogBlock(id, { action: "create", block_id: "customer_context", block_type: "dynamic", description: "The customer’s name, when available.", body: "You are helping {{ user_name }}.", message: "system", mode: "cached", scope: "conversation", tags: ["context"] }),
  ];
}

function instructionsSnapshot(prompt: PromptCompositionSnapshot) {
  return {
    ...instructionsFromPrompt({
      config: { prompt_block_ids: prompt.blockIds, effective_prompt_block_ids: prompt.effectiveBlockIds, revision: prompt.revision, catalog_revision: prompt.catalogRevision },
      blocks: { blocks: prompt.blocks },
    }),
    conflict: false,
    conflictText: null,
  };
}

function renderBlocks(prompt: PromptCompositionSnapshot, draft: PromptComposition) {
  return composeLanes(builderBlocks(prompt, draft), draft, prompt.effectiveBlockIds).flatMap(lane => lane.blocks).flatMap(block => {
    const body = block.type === "dynamic" ? block.body?.replace(/{{\s*user_name\s*}}/g, "Sam Rivera") : block.body;
    return body?.trim() ? [{ block_id: block.id, body }] : [];
  });
}

type DemoAgentPrompts = PromptBuilderRepository & Pick<InstructionsRepository,
  "instructionsSnapshot" | "adoptInstructions" | "loadInstructions" | "publishedPrompt" | "saveInstructions">;

export function createDemoAgentPrompts(details: ReadonlyMap<string, AgentDetail>, checkEditable: (id: string) => void): DemoAgentPrompts {
  const prompts = new Map<string, PromptCompositionSnapshot>();
  const baselines = new Map<string, PromptCompositionSnapshot>();

  function promptFor(id: string) {
    const existing = prompts.get(id);
    if (existing) return existing;
    const detail = details.get(id);
    if (!detail) throw new Error("Load this agent before opening its prompt.");
    const blockIds = detail.instructions.trim() ? [instructionsBlockId, "response_style"] : ["response_style"];
    const prompt: PromptCompositionSnapshot = {
      revision: 1, catalogRevision: "1", blockIds, effectiveBlockIds: blockIds,
      blocks: sampleBlocks(id, detail.instructions), conflict: false, availableInputs: inputs,
    };
    prompts.set(id, prompt);
    return prompt;
  }

  function snapshot(id: string) {
    const baseline = baselines.get(id);
    return baseline ? structuredClone(baseline) : null;
  }

  function readInstructions(id: string) {
    return details.has(id) ? instructionsSnapshot(promptFor(id)) : null;
  }

  function compositionProblem(id: string, draft: PromptComposition): PromptBuilderProblem | null {
    const baseline = baselines.get(id);
    if (!baseline) return { kind: "unloaded", reason: promptBuilderMessages.unloaded, target: promptBuilderTarget };
    if (baseline.conflict || baseline.revision !== promptFor(id).revision) {
      baselines.set(id, { ...baseline, conflict: true });
      return { kind: "conflict", reason: promptBuilderMessages.conflict, target: promptBuilderTarget };
    }
    const text = compositionTextProblem(draft, builderBlocks(promptFor(id), draft), inputs);
    return compositionLimit(draft) ?? (text ? { kind: "refused", reason: text.save, target: promptBuilderTarget } : null);
  }

  function save(id: string, draft: PromptComposition) {
    const current = promptFor(id);
    const updates = new Map(draft.mutations.map(mutation => [mutation.block_id, mutation]));
    const byId = new Map(current.blocks.map(block => [block.id, block]));
    const blocks = builderBlocks(current, draft).map(block => {
      const mutation = updates.get(block.id);
      if (mutation?.action === "create") return catalogBlock(id, mutation);
      const saved = byId.get(block.id);
      if (!saved) throw new Error(`Prompt block ${block.id} is unavailable.`);
      return mutation?.action === "update" ? { ...saved, body: block.body, revision: (saved.revision ?? 0) + 1 } : saved;
    });
    const blockIds = [...draft.blockIds];
    const revision = current.revision + 1;
    const next = { ...current, revision, catalogRevision: updates.size ? String(revision) : current.catalogRevision, blocks, blockIds, effectiveBlockIds: blockIds };
    prompts.set(id, next);
    return next;
  }

  return {
    instructionsSnapshot: readInstructions,
    adoptInstructions: readInstructions,
    async loadInstructions(id, signal) {
      signal.throwIfAborted();
      return instructionsSnapshot(promptFor(id));
    },
    async saveInstructions(id, text) {
      checkEditable(id);
      const prompt = promptFor(id);
      const payload = instructionsSavePayload(instructionsSnapshot(prompt), text, instructionsSlots({ blocks: prompt.blocks }));
      const next = payload ? save(id, { blockIds: payload.prompt_block_ids, mutations: payload.block_mutations ?? [] }) : prompt;
      const detail = details.get(id)!;
      detail.instructions = instructionsSnapshot(next).text;
      return structuredClone(detail);
    },
    async publishedPrompt(id, mode, signal) {
      signal.throwIfAborted();
      const prompt = promptFor(id);
      const blocks = renderBlocks(prompt, savedComposition(prompt));
      const invocation: Record<InvocationMode, string> = {
        direct: "Respond directly to the person asking for help.",
        delegated: "Complete the assigned task and report the outcome to the delegating agent.",
      };
      return {
        system_prompt: [invocation[mode], ...blocks.map(block => block.body)].join("\n\n"),
        messages: [], tokens_estimated: 0, assigned_blocks: prompt.blockIds.map(block_id => ({ block_id, label: blockLabel(block_id) })),
        rendered_blocks: blocks, invocation_mode: mode, unavailable_sections: [],
      };
    },
    async loadPromptComposition(id, signal) {
      signal.throwIfAborted();
      const prompt = promptFor(id);
      baselines.set(id, prompt);
      return structuredClone(prompt);
    },
    promptCompositionSnapshot: snapshot,
    adoptPromptComposition(id) {
      if (baselines.has(id)) baselines.set(id, promptFor(id));
      return snapshot(id);
    },
    settlePromptComposition(id, draft) {
      if (!baselines.has(id)) return null;
      const latest = promptFor(id);
      const applied = compositionReflects(draft, latest);
      if (applied) baselines.set(id, latest);
      else compositionProblem(id, draft);
      return { applied, snapshot: snapshot(id)! };
    },
    forgetPromptComposition(id) { baselines.delete(id); },
    async checkPromptComposition(id, draft, signal) {
      signal.throwIfAborted();
      checkEditable(id);
      return compositionProblem(id, draft);
    },
    async savePromptComposition(id, draft) {
      checkEditable(id);
      const problem = compositionProblem(id, draft);
      if (problem) throw new PromptBuilderSaveError(problem);
      const saved = save(id, draft);
      baselines.set(id, saved);
      return structuredClone(saved);
    },
    async previewPromptDraft(id, draft, signal) {
      signal.throwIfAborted();
      return renderBlocks(promptFor(id), { blockIds: draft.prompt_block_ids, mutations: draft.block_mutations ?? [] }).map(block => block.body).join("\n\n");
    },
  };
}
