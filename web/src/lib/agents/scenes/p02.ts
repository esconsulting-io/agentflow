// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// Saved agent: P02 hydrates independent Config slices and adds their changed fields to the one Config
// PATCH. The foundation's default Config owner sends that request through `saveConfig`
// (../config.ts), which completes the two things a field list cannot: it resolves Default to a
// concrete model and checks the model and effort against the runtime catalogue, and it sends the
// complete memory policy, because Core replaces that object as a whole.
// New agent: P02 adds reasoning effort, dispatch approval, voice, style, verbosity and the two
// recall flags to the create request. The model itself is P01's (`config.model`).
import type { AgentCreateOptions as SubAgentCreateOptions } from "../../responses/resources/agents.ts";
import { ConfigFieldError, creationStyleDefaults, modelMessages, prepareModelUpdate, resolveDefaultModel, samplingFields, samplingSlice, samplingSlices, samplingUpdate, samplingValues } from "../config.ts";
import type { ConfigRepository } from "../config.ts";
import type { AgentFields } from "../fields.ts";
import { defineAgentScene } from "./registry.ts";
import { reasoningChoice, reasoningFromChoice } from "../reasoning.ts";

export default defineAgentScene({
  id: "P02",
  sliceLabels: { "config.model": "Model and reasoning effort", ...Object.fromEntries(samplingFields.map(field => [samplingSlice(field.key), field.label])), "config.style": "Response settings", "config.memory": "Auto-recall settings", "config.identity": "Specialist name", "config.appearance": "Icon & color", "config.approval": "Requires approval" },
  previewSlices: ({ identity }) => ({ "config.appearance": { icon: identity?.icon ?? "", iconColor: identity?.iconColor ?? null } }),
  hydrate(config, agent) {
    const llm = config.llm_config, memory = config.memory_policy;
    return {
      "config.model": { model: typeof llm.model === "string" ? llm.model : "", reasoning: reasoningChoice(llm.reasoning) },
      ...samplingSlices(llm as Record<string, unknown>),
      "config.style": { voice: config.voice, style: config.style, replyMode: config.reply_mode },
      "config.memory": { savedMemories: memory.archival_auto_recall, pastConversations: memory.conversation_auto_recall },
      "config.appearance": { icon: config.icon ?? "", iconColor: config.icon_color ?? null },
      ...(agent.specialist ? { "config.identity": { name: config.name }, "config.approval": "require_approval" in config && config.require_approval === true } : {}),
    };
  },
  save: [
    { domain: "config", kind: "fields", slices: ["config.model", ...samplingFields.map(field => samplingSlice(field.key)), "config.style", "config.memory"],
      // Before any domain of the Save is sent (Fix A): a model that cannot run here, or an effort it lacks,
      // refuses the whole Save. Found only by `saveConfig`, it stopped Config after Prompt Builder and
      // Instructions had already been written. `saveConfig` still checks again right before its request.
      async check({ drafts, baselines, repository, signal }) {
        const model = drafts["config.model"]!, saved = baselines["config.model"]!, sampling = samplingValues(drafts), savedSampling = samplingValues(baselines);
        // A value that is not a number in range is refused before the catalogue is read.
        const changed = samplingUpdate(sampling, savedSampling);
        const modelChanged = model.model !== saved.model || model.reasoning !== saved.reasoning;
        // A sampling value is checked against the model it will run on; maximum output tokens suits every model.
        const needsModel = samplingFields.some(field => field.sampling && typeof changed[field.wire] === "number");
        if (!modelChanged && !needsModel) return;
        let models;
        try { models = await (repository as unknown as Pick<ConfigRepository, "configModels">).configModels(signal); } catch { throw new ConfigFieldError("model", modelMessages.modelsFailed); }
        // Throws a ConfigFieldError naming the control; the alert offers "Go to" it.
        if (modelChanged) prepareModelUpdate({ ...(model.model !== saved.model ? { model: model.model } : {}), ...(model.reasoning !== saved.reasoning ? { reasoning: reasoningFromChoice(model.reasoning) } : {}) }, { model: saved.model, reasoning: reasoningFromChoice(saved.reasoning) }, models);
        // Only a model known to run here can be judged; an unknown one is left to Core.
        const id = model.model || resolveDefaultModel(models), chosen = models.find(item => item.id === id);
        if (needsModel && chosen) samplingUpdate(sampling, savedSampling, chosen);
      },
      fields({ drafts, baselines }) {
      const fields: AgentFields = {}, model = drafts["config.model"]!, savedModel = baselines["config.model"]!, style = drafts["config.style"]!, savedStyle = baselines["config.style"]!, memory = drafts["config.memory"]!, savedMemory = baselines["config.memory"]!;
      const llm: Record<string, unknown> = {};
      // "" is Default: `saveConfig` resolves it to a concrete model before the request.
      if (model.model !== savedModel.model) llm.model = model.model;
      if (model.reasoning !== savedModel.reasoning) llm.reasoning = reasoningFromChoice(model.reasoning);
      Object.assign(llm, samplingUpdate(samplingValues(drafts), samplingValues(baselines)));
      if (Object.keys(llm).length) fields.llm_config = llm as AgentFields["llm_config"];
      if (style.replyMode !== savedStyle.replyMode) fields.reply_mode = style.replyMode;
      if (style.voice !== savedStyle.voice) fields.voice = style.voice as AgentFields["voice"];
      if (style.style !== savedStyle.style) fields.style = style.style as AgentFields["style"];
      // Both recall flags travel together; `saveConfig` adds the saved keys this form does not expose.
      if (memory.savedMemories !== savedMemory.savedMemories || memory.pastConversations !== savedMemory.pastConversations) fields.memory_policy = { archival_auto_recall: memory.savedMemories, conversation_auto_recall: memory.pastConversations };
      return fields;
    } },
    { domain: "config", kind: "fields", slices: ["config.appearance"],
      fields({ drafts, baselines }) {
        const next = drafts["config.appearance"]!, saved = baselines["config.appearance"]!;
        const fields: AgentFields = {};
        if (next.icon !== saved.icon) fields.icon = next.icon;
        if (next.iconColor && next.iconColor !== saved.iconColor) fields.icon_color = next.iconColor;
        return fields;
      },
    },
    { domain: "config", kind: "fields", slices: ["config.identity", "config.approval"],
      // A blank specialist name is refused before any domain is sent, like the model and effort above.
      check({ drafts }) { if (!drafts["config.identity"]!.name.trim()) throw new ConfigFieldError("specialistName", modelMessages.specialistName); },
      fields({ drafts, baselines }) {
      const fields: AgentFields = {}, identity = drafts["config.identity"]!, saved = baselines["config.identity"]!;
      if (identity.name.trim() !== saved.name) fields.name = identity.name.trim();
      if (drafts["config.approval"] !== baselines["config.approval"]) fields.require_approval = drafts["config.approval"] === true;
      return fields;
    } },
  ],
  createPayload(values) {
    const reasoning = reasoningFromChoice(values["config.reasoning"] ?? ""), style = values["config.style"] ?? creationStyleDefaults;
    const payload: Partial<SubAgentCreateOptions> = {
      // Default sends no effort. Creation offers only the chosen model's efforts and resets an unsupported one.
      ...(reasoning ? { llm_config: { reasoning } } : {}),
      require_approval: values["config.approval"] === true,
      voice: style.voice as SubAgentCreateOptions["voice"], style: style.style as SubAgentCreateOptions["style"], verbosity: style.verbosity as SubAgentCreateOptions["verbosity"],
      memory_policy: { archival_auto_recall: style.savedMemories, conversation_auto_recall: style.pastConversations },
    };
    return payload;
  },
});
