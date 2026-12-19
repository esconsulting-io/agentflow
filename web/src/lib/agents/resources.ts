// Agent repository domain: resource catalogs and assignments. Owner: P12 (see docs/workflows/scenes/README.md).
import {
  listCatalogToolsApiV1ToolsGet as listCatalogTools,
  listCatalogSkillsApiV1SkillsGet as listCatalogSkills,
  listArtifactTypesApiV1ArtifactTypesGet as listArtifactTypes,
  listGuardrailsApiV1GuardrailsGet as listGuardrails,
  listAgentToolsApiV1AgentsAgentIdToolsGet as listAgentTools,
  listKnowledgeBasesApiV1KnowledgeBasesGet as listKnowledgeBases,
  assignAgentToolsApiV1AgentsAgentIdToolsToolIdPut as assignTools,
  unassignAgentToolsApiV1AgentsAgentIdToolsToolIdDelete as unassignTools,
  assignAgentSkillsApiV1AgentsAgentIdSkillsSkillIdPut as assignSkills,
  unassignAgentSkillsApiV1AgentsAgentIdSkillsSkillIdDelete as unassignSkills,
  assignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdPut as assignArtifactTypes,
  unassignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdDelete as unassignArtifactTypes,
  assignAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesKnowledgeBaseIdPut as assignKnowledgeBases,
  unassignAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesKnowledgeBaseIdDelete as unassignKnowledgeBases,
  assignAgentGuardrailsApiV1AgentsAgentIdGuardrailsGuardrailIdPut as assignGuardrails,
  unassignAgentGuardrailsApiV1AgentsAgentIdGuardrailsGuardrailIdDelete as unassignGuardrails,
} from "@es-agentflow/sdk";
import { parseToolSummary, parseAgentToolSummary } from "../responses/tools.ts";
import { parseSkill } from "../responses/skills.ts";
import { parseArtifactTypeSummary } from "../responses/artifacts.ts";
import { parseGuardrailSummary } from "../responses/guardrails.ts";
import { parseKnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import type { KnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import type { AgentGuardrail } from "../responses/guardrails.ts";
import type { AgentResource, AgentResources, ResourceSection } from "../agents.ts";
import { operations } from "./errors.ts";
import {sdkRecordIcon} from '../record-icons.ts';
import { unavailableName } from "./resource-details.ts";
import type { Handle, SdkAgentsContext } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmRead, isDefiniteRejection } from "./write-outcome.ts";

/**
 * Why a resource can or cannot be newly assigned here.
 *   available    offered as a new assignment
 *   unavailable  in the catalog, but not available in the selected scope
 *   disabled     a tool that is turned off in the tool catalog
 *   missing      assigned by ID, but the catalog no longer lists it
 * An assigned resource is always listed, whatever its status.
 */
export type ResourceStatus = "available" | "unavailable" | "disabled" | "missing";
/** An `AgentResource` with what the assignment views need. `available` is true only for status "available". */
export interface AssignedResource extends AgentResource {
  status: ResourceStatus;
  /** Library category, where the catalog has one (tools, knowledge bases). */
  group?: string;
  /** Main agent tools only: whether this tool asks for approval on this agent. Absent when it does not apply. */
  approval?: boolean;
}
/**
 * What a resources read returns. One catalog that cannot be read does not fail the others:
 * its section is listed in `failed`, and its rows are only the assigned IDs (from the agent's
 * saved config), unnamed, so the assignment count stays right while the list cannot be shown.
 */
export type ReadResources = AgentResources & { failed?: ResourceSection[]; /** Set by a change that found nothing to do: the saved list already had the requested state, and nothing was sent. */ unchanged?: true };
export const failedSections = (resources: AgentResources | null | undefined): readonly ResourceSection[] => (resources as ReadResources | null | undefined)?.failed ?? [];
export const resourceNouns: Record<ResourceSection, { one: string; many: string }> = {
  skills: { one: "skill", many: "skills" },
  artifacts: { one: "artifact type", many: "artifact types" },
  tools: { one: "tool", many: "tools" },
  "knowledge-bases": { one: "knowledge base", many: "knowledge bases" },
  guardrails: { one: "guardrail", many: "guardrails" },
};

export interface ResourcesRepository {
  /**
   * The agent's saved assignments against the catalogs. With `only`, just those sections' catalogs are read again
   * (and the saved IDs); the others are taken from this agent's last read.
   */
  resources(id: string, signal: AbortSignal, options?: { only?: readonly ResourceSection[] }): Promise<AgentResources>;
  /** One PATCH with the complete ID list of one section, then a confirming read. */
  saveResources(id: string, section: ResourceSection, ids: string[]): Promise<AgentResources>;
  /**
   * The assignment change the views use: IDs to add and IDs to remove in one section. It is applied to the
   * saved list read at that moment, inside the agent's queue, so it never overwrites an assignment someone
   * else saved after the page loaded. An ID that already has the requested state sends nothing.
   * Skills, artifact types, knowledge bases and a specialist's tools: one PATCH of the resulting list.
   * The main agent's tools: one PATCH per changed tool. Guardrails: assign each, then detach each.
   */
  changeResources(id: string, section: ResourceSection, change: { add?: readonly string[]; remove?: readonly string[] }): Promise<AgentResources>;
  /**
   * Tool assignment (`changeResources` for tools). A specialist's tools are one PATCH with the complete list. The main agent's
   * tools are written one changed tool at a time, in order (adds, then removes), followed by one
   * read of its tools. Nothing is sent for a tool that already has the requested state. If one of those
   * writes fails after another was accepted it rejects with PartialToolChangeError and reads nothing.
   */
  changeTools(id: string, change: { add?: readonly string[]; remove?: readonly string[] }): Promise<AgentResources>;
  /** SDK: `agents.guardrails.assign` for each new ID, then `agents.guardrails.detach` for each removed one, then a read. */
  setGuardrails(id: string, ids: readonly string[]): Promise<AgentResources>;
  /** SDK: `agents.tools.set_approval` — per-tool approval on the main agent, confirmed by reading its tools. */
  setToolApproval(id: string, toolId: string, enabled: boolean): Promise<boolean>;
  /** SDK: `agents.guardrails.assign`. */
  assignGuardrail(id: string, guardrailId: AgentGuardrail["id"]): Promise<void>;
  /** SDK: `agents.guardrails.detach`. */
  detachGuardrail(id: string, guardrailId: AgentGuardrail["id"]): Promise<void>;
}
export const resourceFields = { skills: "skill_ids", artifacts: "artifact_type_ids", tools: "tool_ids", "knowledge-bases": "knowledge_base_ids", guardrails: "guardrail_ids" } as const;
export const assignedIds = (items: readonly AgentResource[]) => items.filter(item => item.assigned).map(item => item.id);
const sameSet = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every(id => b.includes(id));
const unconfirmedMessage = "Assignments could not be confirmed. Reload them before retrying.";
/**
 * A change to the main agent's tools stopped after one or more of its writes were accepted. The writes are not one
 * transaction, so what is saved is somewhere between the old list and the requested one. Nothing is read here
 * (registry row config.agents.resources.tool-main-partial): the previous display stays, and a reload reconciles it.
 */
export class PartialToolChangeError extends WriteUnconfirmedError {
  constructor(options?: ErrorOptions) { super("Some tool changes were saved before one failed. Reload the tools before retrying.", options);this.name = "PartialToolChangeError"; }
}

/** Every operation of ResourcesRepository. Keep it complete: the compiler rejects a missing name. */
export const resourcesOperations = operations<ResourcesRepository>()(["resources", "saveResources", "changeResources", "changeTools", "setGuardrails", "setToolApproval", "assignGuardrail", "detachGuardrail"]);
export function sdkResources(context: SdkAgentsContext): ResourcesRepository {
  type CatalogRow = Omit<AssignedResource, "assigned" | "available">;
  /**
   * Every knowledge base, including those unavailable in this scope. `knowledge_bases.list` is the one catalog
   * read the SDK pages (100 per request, available only, by default); the others return everything.
   */
  async function knowledgeBases(request: ReturnType<SdkAgentsContext["core"]>) {
    const all: KnowledgeBaseSummary[] = [], seen = new Set<string>();
    // Until a page is empty or brings nothing new: a server that caps `limit` or ignores `offset` still ends the loop.
    for (let page = 0; page < 500; page++) {
      const rows = (await listKnowledgeBases({ ...request(), query: { include_unavailable: false, ...context.listOptions(), management_view: false, limit: 100, offset: all.length } }).then(({ data }) => data.map(row => parseKnowledgeBaseSummary(row)))).filter(row => !seen.has(row.id));
      if (!rows.length) break;
      for (const row of rows) { seen.add(row.id);all.push(row); }
    }
    return all;
  }
  // P16: a section the workspace has turned off is not shown, so its catalog is not read (and is not a failed read).
  const sections = (Object.keys(resourceFields) as ResourceSection[]).filter(section => !context.options.withoutSections?.includes(section));
  const listed = (available: boolean | null | undefined): ResourceStatus => available === false ? "unavailable" : "available";
  /** One section's catalog rows; for the main agent's tools also each assigned tool's approval. */
  async function catalog(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, section: ResourceSection): Promise<{ rows: CatalogRow[]; approval?: Map<string, boolean> }> {
    if (section === "tools") {
      // The main agent's own tool list carries its per-tool approval. A specialist has none.
      const [tools, own] = await Promise.all([listCatalogTools({ ...request(), query: context.listOptions() }).then(({ data }) => data.map(row => parseToolSummary(row))), value.sub ? null : listAgentTools({ ...request(), query: context.listOptions(), path: { agent_id: value.id } }).then(({ data }) => data.map(row => parseAgentToolSummary(row)))]);
      return { rows: tools.map(item => ({ id: item.id, name: item.display_name || item.name, description: item.description ?? "", ...sdkRecordIcon(item), toolType: item.kind === "mcp_server" || item.mcp_server_id ? "MCP" as const : "Custom" as const, ...(item.group ? { group: item.group } : {}), status: item.available === false ? "unavailable" : "available" })), ...(own ? { approval: new Map(own.map(tool => [tool.id, (tool.assignment.approval_required ?? tool.approval_required) === true])) } : {}) };
    }
    if (section === "skills") return { rows: (await listCatalogSkills({ ...request(), query: context.listOptions() }).then(({ data }) => data.map(row => parseSkill(row)))).map(item => ({ id: item.id, name: item.name, description: item.description, status: listed(item.available) })) };
    if (section === "artifacts") return { rows: (await listArtifactTypes({ ...request(), query: context.listOptions() }).then(({ data }) => data.map(row => parseArtifactTypeSummary(row)))).map(item => ({ id: item.id, name: item.label || item.name, description: item.description ?? "", ...sdkRecordIcon(item), status: listed(item.available) })) };
    if (section === "knowledge-bases") return { rows: (await knowledgeBases(request)).map(item => ({ id: item.id, name: item.name, description: item.description ?? "", ...sdkRecordIcon(item), ...(item.group ? { group: item.group } : {}), status: listed(item.available !== false) })) };
    return { rows: (await listGuardrails({ ...request(), query: context.listOptions() }).then(({ data }) => data.map(row => parseGuardrailSummary(row)))).map(item => ({ id: item.id, name: item.name || "Unnamed guardrail", description: item.description, status: listed(item.available) })) };
  }
  // The catalogs last read for each agent, so a change re-reads only the section it concerns. An entry is never
  // changed in place: a read that started earlier may still be holding it. `stamps` say when each section was last
  // written (by a read or by an approval change), so an older read cannot replace something newer.
  interface Known { rows: Partial<Record<ResourceSection, CatalogRow[]>>; approval?: Map<string, boolean>; stamps: Partial<Record<ResourceSection, number>> }
  const known = new Map<string, Known>();
  const sharedCatalogs = new Map<ResourceSection, { rows: CatalogRow[]; at: number; stamp: number }>();
  const sharedCatalogTtlMs = 30_000;
  let clock = 0;
  async function readSectionCatalog(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, section: ResourceSection, allowShared: boolean): Promise<{ rows: CatalogRow[]; approval?: Map<string, boolean>; fromShared: boolean }> {
    const cached = allowShared ? sharedCatalogs.get(section) : undefined;
    if (cached && Date.now() - cached.at < sharedCatalogTtlMs) {
      if (section === "tools" && !value.sub) {
        const own = await listAgentTools({ ...request(), query: context.listOptions(), path: { agent_id: value.id } }).then(({ data }) => data.map(row => parseAgentToolSummary(row)));
        return { rows: cached.rows, approval: new Map(own.map(tool => [tool.id, (tool.assignment.approval_required ?? tool.approval_required) === true])), fromShared: true };
      }
      return { rows: cached.rows, fromShared: true };
    }
    const fresh = await catalog(request, value, section);
    return { ...fresh, fromShared: false };
  }
  /**
   * The saved config (the assigned IDs: without it nothing can be shown) and the catalogs. Each catalog settles on
   * its own. With `only`, just those sections' catalogs are fetched, plus any this agent has no rows for yet.
   */
  async function readResources(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, only?: readonly ResourceSection[], signal?: AbortSignal): Promise<ReadResources> {
    const started = ++clock, previous = known.get(value.id), wanted = sections.filter(section => !only || only.includes(section) || !previous?.rows[section]);
    const allowShared = !only && !previous;
    const [config, ...reads] = await Promise.all([context.getConfig(value,signal,previous&&only?only:undefined), ...wanted.map(section => readSectionCatalog(request, value, section, allowShared).catch(() => null))]);
    // What this read returns: what it fetched, over what was known when it started.
    const next = { rows: { ...previous?.rows }, approval: previous?.approval };
    // What is remembered: what it fetched, over what is known now, except sections something newer has written since it started.
    const now = known.get(value.id), kept: Known = { rows: { ...now?.rows }, approval: now?.approval, stamps: { ...now?.stamps } };
    wanted.forEach((section, index) => {
      const read = reads[index];
      if (read) {
        next.rows[section] = read.rows;
        if (section === "tools") next.approval = read.approval;
        if (!read.fromShared) {
          const currentShared = sharedCatalogs.get(section);
          if (!currentShared || currentShared.stamp <= started) {
            sharedCatalogs.set(section, { rows: read.rows, at: Date.now(), stamp: started });
          }
        }
      } else {
        delete next.rows[section];
        if (!allowShared) sharedCatalogs.delete(section);
      }
      if ((kept.stamps[section] ?? 0) > started) return;
      kept.stamps[section] = started;
      if (read) { kept.rows[section] = read.rows;if (section === "tools") kept.approval = read.approval; } else delete kept.rows[section];
    });
    known.set(value.id, kept);
    value.config = config;
    const assigned = (section: ResourceSection): AssignedResource[] => {
      const ids = [...new Set(config[resourceFields[section]] as string[])];
      const rows: AssignedResource[] = (next.rows[section] ?? []).map(item => ({ ...item, available: item.status === "available", assigned: ids.includes(item.id) }));
      // An assigned ID the catalog no longer lists stays assigned and visible. It is named by type, never by ID.
      const missing = ids.filter(id => !rows.some(row => row.id === id));
      missing.forEach((id, index) => rows.push({ id, name: `${unavailableName(section)}${missing.length > 1 ? ` ${index + 1}` : ""}`, description: "", status: "missing", available: false, assigned: true }));
      return rows;
    };
    const result: ReadResources = {
      tools: assigned("tools").map(item => next.approval && next.rows.tools && item.assigned && item.status !== "missing" ? { ...item, approval: next.approval.get(item.id) ?? false } : item),
      skills: assigned("skills"), artifacts: assigned("artifacts"), "knowledge-bases": assigned("knowledge-bases"), guardrails: assigned("guardrails"),
    };
    const failed = sections.filter(section => !next.rows[section]);
    if (failed.length) result.failed = failed;
    return result;
  }
  /** The read a write starts from. Nothing has been sent yet, so a failure here is a rejection. */
  async function before(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, section: ResourceSection) {
    const unread = "The current assignments couldn’t be read, so nothing was changed.";
    let current: ReadResources;
    try { current = await readResources(request, value, [section]); }
    catch (error) { throw new WriteRejectedError(unread, { cause: error }); }
    if (current.failed?.includes(section)) throw new WriteRejectedError(unread);
    return current;
  }
  function eligible(current: AgentResources, section: ResourceSection, ids: readonly string[]) {
    if (ids.length !== new Set(ids).size || ids.some(id => !current[section].some(item => item.id === id && (item.available || item.assigned)))) throw new WriteRejectedError("A selected resource is unavailable.");
  }
  async function confirm(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, section: ResourceSection, ids: readonly string[]) {
    const saved: ReadResources = await confirmRead(() => readResources(request, value, [section]), unconfirmedMessage);
    // The section's own catalog is part of the read that confirms it.
    if (saved.failed?.includes(section)) throw new WriteUnconfirmedError(unconfirmedMessage);
    if (!sameSet(assignedIds(saved[section]), ids)) throw new WriteUnconfirmedError(unconfirmedMessage, { observed: saved });
    return saved;
  }
  // One queue per agent: assignment writes for an agent never overlap, whatever started them.
  const queues = new Map<string, Promise<unknown>>();
  function queued<T>(id: string, task: () => Promise<T>): Promise<T> {
    const run = (queues.get(id) ?? Promise.resolve()).then(task, task);
    const settled = run.catch(() => {});
    queues.set(id, settled);
    void settled.then(() => { if (queues.get(id) === settled) queues.delete(id); });
    return run;
  }
  // A tool with a change waiting or in flight cannot be changed again until that change settles.
  const busyTools = new Map<string, Set<string>>();
  async function withTools<T>(id: string, tools: readonly string[], task: () => Promise<T>): Promise<T> {
    const busy = busyTools.get(id) ?? new Set<string>();
    if (tools.some(tool => busy.has(tool))) throw new WriteRejectedError("That tool is already being changed.");
    busyTools.set(id, busy);
    for (const tool of tools) busy.add(tool);
    try { return await queued(id, task); }
    finally { for (const tool of tools) busy.delete(tool); }
  }
  /** What is saved after a change that stopped part-way, or undefined when that cannot be read either. */
  async function observedAfter(request: ReturnType<SdkAgentsContext["core"]>, value: Handle, section: ResourceSection): Promise<ReadResources | undefined> {
    try { const observed = await readResources(request, value, [section]);return observed.failed?.includes(section) ? undefined : observed; }
    catch { return undefined; }
  }
  /** Assign each new guardrail, then detach each removed one. Not transactional: a failure after an accepted request leaves the earlier ones saved. */
  async function guardrailSteps(writer: ReturnType<SdkAgentsContext["writer"]>, value: Handle, adds: readonly string[], removes: readonly string[]) {
    const request = writer.request, steps = [...adds.map(item => () => assignGuardrails({ ...request(), path: { agent_id: value.id, guardrail_id: item } })), ...removes.map(item => () => unassignGuardrails({ ...request(), path: { agent_id: value.id, guardrail_id: item } }))];
    let accepted = 0;
    try { for (const step of steps) { await writer.send<unknown>(step);accepted++; } }
    catch (error) {
      if (!accepted && isDefiniteRejection(error)) throw error;
      throw new WriteUnconfirmedError(accepted ? "Some guardrail changes were saved before one failed." : unconfirmedMessage, { cause: error, observed: await observedAfter(request, value, "guardrails") });
    }
  }
  const repository: ResourcesRepository = {
    async resources(id, signal, options) { const result = await readResources(context.core(signal), context.handle(id), options?.only, signal);signal.throwIfAborted();return result; },
    saveResources(id, section, ids) {
      const value = context.handle(id, true);
      return queued(id, async () => {
        const writer = context.writer(), request = writer.request;
        const current = await before(request, value, section), requested = [...new Set(ids)];
        eligible(current, section, ids);
        await writer.send(() => context.update(writer, value, { [resourceFields[section]]: requested }));
        return confirm(request, value, section, requested);
      });
    },
    changeResources(id, section, change) {
      const value = context.handle(id, true), add = [...new Set(change.add ?? [])], remove = [...new Set(change.remove ?? [])];
      const run = async () => {
        const writer = context.writer(), request = writer.request;
        const current = await before(request, value, section);
        const ids = assignedIds(current[section]);
        const adds = add.filter(item => !ids.includes(item)), removes = remove.filter(item => ids.includes(item));
        eligible(current, section, [...ids, ...adds]);
        const target = [...ids, ...adds].filter(item => !removes.includes(item));
        if (!adds.length && !removes.length) return { ...current, unchanged: true as const };
        if (section === "guardrails") await guardrailSteps(writer, value, adds, removes);
        else {
          const operations={
            tools:[(item:string)=>assignTools({ ...request(), path: { agent_id: id, tool_id: item } }),(item:string)=>unassignTools({ ...request(), path: { agent_id: id, tool_id: item } })],
            skills:[(item:string)=>assignSkills({ ...request(), path: { agent_id: id, skill_id: item } }),(item:string)=>unassignSkills({ ...request(), path: { agent_id: id, skill_id: item } })],
            artifacts:[(item:string)=>assignArtifactTypes({ ...request(), path: { agent_id: id, artifact_type_id: item } }),(item:string)=>unassignArtifactTypes({ ...request(), path: { agent_id: id, artifact_type_id: item } })],
            "knowledge-bases":[(item:string)=>assignKnowledgeBases({ ...request(), path: { agent_id: id, knowledge_base_id: item } }),(item:string)=>unassignKnowledgeBases({ ...request(), path: { agent_id: id, knowledge_base_id: item } })],
          };
          const [attach,detach]=operations[section];let accepted=0;
          for(const operation of [...adds.map(item=>()=>attach!(item)),...removes.map(item=>()=>detach!(item))]){
            try{await writer.send<unknown>(operation);accepted++;}
            catch(error){
              if(!accepted&&isDefiniteRejection(error))throw error;
              if(section==="tools"&&!value.sub&&accepted)throw new PartialToolChangeError({cause:error});
              throw new WriteUnconfirmedError(unconfirmedMessage,{cause:error});
            }
          }
        }
        return confirm(request, value, section, target);
      };
      return section === "tools" ? withTools(id, [...add, ...remove], run) : queued(id, run);
    },
    changeTools(id, change) { return repository.changeResources(id, "tools", change); },
    setGuardrails(id, ids) {
      const value = context.handle(id, true), requested = [...new Set(ids)];
      return queued(id, async () => {
        const writer = context.writer(), request = writer.request;
        const current = await before(request, value, "guardrails"), have = assignedIds(current.guardrails);
        eligible(current, "guardrails", ids);
        const adds = requested.filter(item => !have.includes(item)), removes = have.filter(item => !requested.includes(item));
        if (!adds.length && !removes.length) return current;
        await guardrailSteps(writer, value, adds, removes);
        return confirm(request, value, "guardrails", requested);
      });
    },
    setToolApproval(id, toolId, enabled) {
      const value = context.handle(id, true);
      if (value.sub) return Promise.reject(new WriteRejectedError("Per-tool approval is set on the main agent only."));
      return queued(id, async () => {
        const writer = context.writer(), request = writer.request;
        // A read of another section reuses this agent's last tools read, approvals included. Until this write is
        // confirmed that copy cannot be trusted, so a new entry without it takes its place (the old object is left
        // alone for any read still holding it); the next read of any section then fetches tools again.
        const before = known.get(value.id), rows = before?.rows.tools;
        if (before) { const { tools: _dropped, ...others } = before.rows;known.set(value.id, { ...before, rows: others, stamps: { ...before.stamps, tools: ++clock } }); }
        await writer.send(() => assignTools({ ...request(), path: { agent_id: value.id, tool_id: toolId }, body: { approval_required: enabled } }));
        const tools = await confirmRead(() => listAgentTools({ ...request(), query: context.listOptions(), path: { agent_id: value.id } }).then(({ data }) => data.map(row => parseAgentToolSummary(row))), "The approval change could not be confirmed. Reload the tools before retrying.");
        const saved = tools.find(tool => tool.id === toolId)?.assignment.approval_required ?? tools.find(tool => tool.id === toolId)?.approval_required === true;
        // The read just made is the saved approval of every tool: it is remembered as the newest, whatever it shows.
        const now = known.get(value.id), catalogRows = now?.rows.tools ?? rows;
        if (now && catalogRows) known.set(value.id, { ...now, rows: { ...now.rows, tools: catalogRows }, approval: new Map(tools.map(tool => [tool.id, (tool.assignment.approval_required ?? tool.approval_required) === true])), stamps: { ...now.stamps, tools: ++clock } });
        if (saved !== enabled) throw new WriteUnconfirmedError("The approval change could not be confirmed. Reload the tools before retrying.", { observed: saved });
        return saved;
      });
    },
    async assignGuardrail(id, guardrailId) { const value = context.handle(id, true), writer = context.writer();await writer.send(() => assignGuardrails({ ...writer.request(), path: { agent_id: value.id, guardrail_id: guardrailId } }));value.config = undefined; },
    async detachGuardrail(id, guardrailId) { const value = context.handle(id, true), writer = context.writer();await writer.send(() => unassignGuardrails({ ...writer.request(), path: { agent_id: value.id, guardrail_id: guardrailId } }));value.config = undefined; },
  };
  return repository;
}
