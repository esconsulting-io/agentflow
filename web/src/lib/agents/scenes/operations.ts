// Where the scene registry meets the sessions and the repository. Foundation-owned and
// framework-free. scene-context.ts calls these from the real read, Save and Create paths, so a
// scene registers its part in ./pNN.ts and never writes this composition itself.
import type { ScopePath } from "../../responses/resources/admin_scopes.ts";
import type { AgentCreateOptions as SubAgentCreateOptions } from "../../responses/resources/agents.ts";
import type { CreationSession } from "../creation-session.ts";
import type { CreationDrafts, EditDrafts } from "../drafts.ts";
import type { EditSession, ReadTicket } from "../edit-session.ts";
import type { FieldsRepository, SdkAgentConfig } from "../fields.ts";
import type { WriteOutcome } from "../write-outcome.ts";
import { checkSave, composeCreatePayload, composeCreateSetup, composeSaveSteps, hydrateSlices, resolveCreationValues, saveCheckInput } from "./registry.ts";
import { WriteRejectedError, rejected } from "../write-outcome.ts";
import type { AgentSceneDefinition, HydrateProblem } from "./registry.ts";

/** Step order for an aggregate Save (prototype map P15.B). Clean domains are skipped. */
export const aggregateSaveOrder = ["builder", "instructions", "config"] as const;

/** After a detail read: every scene's slices from the saved config go into the edit session. */
export function hydrateEditSession(session: EditSession<EditDrafts>, scenes: readonly AgentSceneDefinition[], config: SdkAgentConfig, agent: { id: string; specialist: boolean }, ticket: ReadTicket, problem?: HydrateProblem): void {
  for (const [slice, value] of Object.entries(hydrateSlices(scenes, config, agent, problem))) session.hydrate(slice as never, value as never, ticket);
}
/**
 * Save: every dirty domain, through the scenes' registered contributions. `only` limits the
 * save to some domains (the standalone active-section Save); other dirty domains stay dirty and
 * are not reported as failures.
 */
export async function saveEditSession(session: EditSession<EditDrafts>, scenes: readonly AgentSceneDefinition[], input: { specialist: boolean; repository: FieldsRepository; only?: readonly string[]; /** For tests: how long a scene's pre-save check may take. */ checkTimeoutMs?: number }): Promise<WriteOutcome<string[]>> {
  const before = session.snapshot(), dirty = before.dirtyDomains;
  // Registered order first, then any other dirty domain so that it is reported rather than skipped.
  const order = [...aggregateSaveOrder, ...dirty.filter(domain => !(aggregateSaveOrder as readonly string[]).includes(domain))].filter(domain => !input.only || input.only.includes(domain));
  const steps = composeSaveSteps(scenes, { agentId: session.agentId, specialist: input.specialist, repository: input.repository }, order);
  // A Save already running (its pre-save check included) answers a second Save itself: no second check, nothing sent.
  if (before.busy) return rejected(new WriteRejectedError("A save is already in progress."));
  // Every scene's pre-save check runs first, for the domains about to be saved. A refusal stops the
  // whole Save before any domain is sent: with Instructions and Config both unsaved, a Config problem
  // must not be found after Instructions was written.
  // The check runs inside the session's save, at the start of the first step that would send
  // something. So the session is busy from the moment Save is pressed: no draft can change after it
  // was checked, Edit cannot be left, and a change of agent drops the Save as it drops any other.
  const due = order.filter(domain => dirty.includes(domain)), token = session.token();
  const first = steps.find(step => dirty.includes(step.domain) && step.blocked === undefined);
  const checked = steps.map(step => step !== first ? step : { ...step, run: async (drafts: Parameters<typeof step.run>[0], baselines: Parameters<typeof step.run>[1]) => {
    const refusal = await checkSave(scenes, { agentId: before.agentId, repository: input.repository, ...saveCheckInput(before.slices as never) }, due, { timeoutMs: input.checkTimeoutMs });
    // The agent changed while the check was running: nothing of this Save is sent, to either agent.
    if (!session.isCurrent(before.agentId, token)) return rejected(new WriteRejectedError("The agent changed before the save started."));
    // The refusal is this step's rejection, so it is the session's last outcome like any other. No later step runs.
    return refusal ? rejected(refusal) : step.run(drafts, baselines);
  } });
  // With `only`, the other dirty domains are deliberately left dirty rather than reported as unsaved.
  return session.save(checked, { leave: input.only ? dirty.filter(domain => !input.only!.includes(domain)) : [] });
}
/** Create: one request merged from every scene, then every scene's setup steps. */
export function submitCreation(session: CreationSession<CreationDrafts>, scenes: readonly AgentSceneDefinition[], input: { scope: ScopePath | null; repository: { createSpecialist(payload: SubAgentCreateOptions): Promise<{ id: string }> } }): Promise<WriteOutcome<string>> {
  const values = session.snapshot().values;
  return session.submit({
    // Composition runs before any request: a missing or doubly-owned field is a retryable rejection.
    // A scene's `createResolve` (a read that settles a value) runs first; like composition, its failure sends nothing.
    create: async draft => (await input.repository.createSpecialist(composeCreatePayload(scenes, await resolveCreationValues(scenes, draft, input.repository)))).id,
    setup: createdId => composeCreateSetup(scenes, createdId, { values, scope: input.scope }),
  });
}
